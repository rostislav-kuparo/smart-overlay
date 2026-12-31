"""Файлы моделей распознавания: сколько весят, скачаны ли, скачать и показать, сколько уже скачалось."""

import logging
import threading
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

TURBO, SMALL, TINY = "large-v3-turbo", "small", "tinyasr"
# TinyASR: версия закреплена — движок (assets/tinyasr.dll) читает файлы только своего формата
TINY_REVISION = "0b8ad96c026b90e3d47e20fa2b3d7b0c87a68239"
TINY_LANGUAGES = ("uk", "ru", "en", "auto")  # «определять самой» — среди этих трёх
# Где модель лежит на Hugging Face (как в faster_whisper.utils._MODELS) и сколько МБ скачивается
MODELS = {
    TURBO: ("mobiuslabsgmbh/faster-whisper-large-v3-turbo", 1621),
    "large-v3": ("Systran/faster-whisper-large-v3", 3090),
    "medium": ("Systran/faster-whisper-medium", 1531),
    SMALL: ("Systran/faster-whisper-small", 486),
    "base": ("Systran/faster-whisper-base", 148),
    TINY: ("TelegramMessenger/TinyASR", 39),
}


def size_mb(model: str) -> int:
    return MODELS[model][1] if model in MODELS else 0


def _repo_dir(model: str) -> Path:
    from .hardware import models_dir

    return models_dir() / ("models--" + MODELS[model][0].replace("/", "--"))


def cached_path(model: str) -> Path | None:
    """Папка уже скачанной модели (целиком) или None."""
    if model not in MODELS:
        return None
    if model == TINY:
        from .tinyasr import FILES

        folder = _repo_dir(model) / "snapshots" / TINY_REVISION / "models"
        return folder if all((folder / name).is_file() for name in FILES) else None
    try:
        root = _repo_dir(model)
        revision = (root / "refs" / "main").read_text(encoding="utf-8").strip()
        folder = root / "snapshots" / revision
        complete = (all((folder / name).is_file() for name in ("model.bin", "config.json", "tokenizer.json"))
                    and any(folder.glob("vocabulary.*")))
        return folder if complete else None
    except OSError:
        return None


def to_download_mb(model: str) -> int:
    return 0 if cached_path(model) else size_mb(model)


def downloaded_mb(model: str) -> float:
    """Сколько уже на диске, вместе с недокачанным. Файлы бывают и в blobs, и прямо в snapshots (Windows без симлинков)."""
    total = 0
    for path in _repo_dir(model).rglob("*"):
        try:
            total += path.lstat().st_size  # сама ссылка, а не то, на что она указывает: иначе посчитали бы дважды
        except OSError:
            continue
    return total / 2**20


def ensure(model: str) -> str:
    """Путь к модели; если её нет — скачивает. Имя, которого нет в списке, возвращается как есть."""
    if model not in MODELS:
        return model
    if (folder := cached_path(model)) is None:
        log.info("Скачиваю модель %s (%d МБ)…", model, size_mb(model))
        folder = _download_tiny() if model == TINY else _download_whisper(model)
    return str(folder)


def _download_whisper(model: str) -> str:
    from faster_whisper import download_model

    return download_model(MODELS[model][0])


def _download_tiny() -> Path:
    from faster_whisper.utils import disabled_tqdm  # полосу загрузки рисовать негде: консоли у программы нет
    from huggingface_hub import snapshot_download

    from .tinyasr import FILES

    return Path(snapshot_download(MODELS[TINY][0], revision=TINY_REVISION, tqdm_class=disabled_tqdm,
                                  allow_patterns=[f"models/{name}" for name in FILES])) / "models"


def ensure_in_background(model: str, progress: Callable[[float, float], None], cancelled: Callable[[], bool],
                         poll_s: float = 0.5) -> bool:
    """То же, но с ходом загрузки progress(скачано, всего МБ). False — отменили: сама загрузка при этом доходит до
    конца в фоне, и тот, кому модель понадобится следующим, её дождётся."""
    if cached_path(model) is not None:
        return True
    error: list[BaseException] = []

    def run() -> None:
        try:
            ensure(model)
        except BaseException as e:  # noqa: BLE001 — пробросим тому, кто ждёт
            error.append(e)

    thread = threading.Thread(target=run, name="model-download", daemon=True)
    thread.start()
    while thread.is_alive():
        if cancelled():
            return False
        progress(min(downloaded_mb(model), size_mb(model)), size_mb(model))
        thread.join(poll_s)
    if error:
        raise error[0]
    return True
