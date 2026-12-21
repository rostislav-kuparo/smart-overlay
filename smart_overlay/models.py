"""Файлы моделей Whisper: сколько весят, скачаны ли, скачать и показать, сколько уже скачалось."""

import logging
import threading
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

TURBO, SMALL = "large-v3-turbo", "small"
# Где модель лежит на Hugging Face (как в faster_whisper.utils._MODELS) и сколько МБ скачивается
MODELS = {
    TURBO: ("mobiuslabsgmbh/faster-whisper-large-v3-turbo", 1621),
    "large-v3": ("Systran/faster-whisper-large-v3", 3090),
    "medium": ("Systran/faster-whisper-medium", 1531),
    SMALL: ("Systran/faster-whisper-small", 486),
    "base": ("Systran/faster-whisper-base", 148),
}
# Те же модели для видеокарты Apple — в своём формате (Rung.files добавляет к названию «mlx:»)
MLX = "mlx:"
MODELS.update({MLX + name: value for name, value in {
    TURBO: ("mlx-community/whisper-large-v3-turbo", 1614),
    "large-v3": ("mlx-community/whisper-large-v3-mlx", 3084),
    "medium": ("mlx-community/whisper-medium-mlx", 1525),
    SMALL: ("mlx-community/whisper-small-mlx", 481),
    "base": ("mlx-community/whisper-base-mlx", 144),
}.items()})


def size_mb(model: str) -> int:
    return MODELS[model][1] if model in MODELS else 0


def _repo_dir(model: str) -> Path:
    from .hardware import models_dir

    return models_dir() / ("models--" + MODELS[model][0].replace("/", "--"))


def cached_path(model: str) -> Path | None:
    """Папка уже скачанной модели (целиком) или None."""
    if model not in MODELS:
        return None
    try:
        root = _repo_dir(model)
        revision = (root / "refs" / "main").read_text(encoding="utf-8").strip()
        folder = root / "snapshots" / revision
        if model.startswith(MLX):
            complete = (folder / "config.json").is_file() and any(folder.glob("weights.*"))
            return folder if complete else None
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
            if path.is_symlink() or not path.is_dir():  # у папок на Mac тоже есть размер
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
        if model.startswith(MLX):
            from huggingface_hub import snapshot_download

            folder = snapshot_download(MODELS[model][0])
        else:
            from faster_whisper import download_model

            folder = download_model(MODELS[model][0])
    return str(folder)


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
