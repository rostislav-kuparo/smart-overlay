"""Какие модели доступны по ключу пользователя и какие из них новее выбранных.

Список берётся у самого сервиса (бесплатный запрос) и хранится в ai_models.json — так новые модели появляются в
настройках без обновления программы. Устаревшая модель меняется на новейшую того же семейства (Opus → Opus,
Flash → Flash), и только если новая ответила на пробный запрос: иначе ответы остались бы без модели.
"""

import json
import logging
import re
import threading
import time
from pathlib import Path

from .config import APP_DIR
from .i18n import T, tr
from .llm import PROVIDER_NAMES, ping, resolve_api_key

log = logging.getLogger(__name__)

MODELS_PATH = APP_DIR / "ai_models.json"
FRESH_S = 3600  # список, полученный недавнее, окно настроек заново не запрашивает
FIELDS = ("answer_model", "check_model")
# Быстрый режим есть не у всех новых моделей: кто его включил, того не переводим на модель без него
FAST_MODELS = {"claude-opus-5-5", "claude-fable-5-2"}

# Пока ключа нет или сервис недоступен
BUILTIN = {
    "claude": ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2"),
    "gemini": ("gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-pro"),
}
NOTES = {
    "opus": T("умная, для сложных вопросов", "розумна, для складних питань", "smart, for hard questions"),
    "sonnet": T("быстрее и вдвое дешевле Opus", "швидша і вдвічі дешевша за Opus", "faster, half the price of Opus"),
    "haiku": T("самая быстрая и дешёвая", "найшвидша і найдешевша", "the fastest and cheapest"),
    "fable": T("самая сильная, вдвое дороже Opus", "найсильніша, вдвічі дорожча за Opus",
               "the most capable, twice the price of Opus"),
    "flash": T("быстрая, для ответов", "швидка, для відповідей", "fast, for answers"),
    "flash-lite": T("самая быстрая, для проверки", "найшвидша, для перевірки", "the fastest, for checks"),
    "pro": T("вдумчивая, медленнее", "вдумлива, повільніша", "thorough but slower"),
}
CLAUDE_ORDER = ("opus", "sonnet", "haiku", "fable")
CLAUDE_ID = re.compile(r"claude-(opus|sonnet|haiku|fable)-(\d{1,2})(?:-(\d{1,2}))?(?:-(\d{8}))?")
CLAUDE_OLD_ID = re.compile(r"claude-(\d)(?:-(\d))?-(opus|sonnet|haiku)-(?:\d{8}|latest)")
GEMINI_ID = re.compile(r"gemini-(\d+(?:\.\d+)?)-([a-z]+(?:-[a-z]+)*?)(-preview)?")
NOT_CHAT = re.compile(r"image|banana|omni|embedding|tts|audio|live|robotics|computer")


def parse(model: str) -> tuple[str, tuple[int, int], bool] | None:
    """(семейство, версия, готовая ли — не preview) или None, если название незнакомое."""
    if m := CLAUDE_ID.fullmatch(model):
        return m[1], (int(m[2]), int(m[3] or 0)), True
    if m := CLAUDE_OLD_ID.fullmatch(model):
        return m[3], (int(m[1]), int(m[2] or 0)), True
    if (m := GEMINI_ID.fullmatch(model)) and not NOT_CHAT.search(model):
        major, _, minor = m[1].partition(".")
        return m[2], (int(major), int(minor or 0)), not m[3]
    return None


def newest(model: str, available: list[str]) -> str:
    """Новейшая доступная модель того же семейства; сама model, если новее нет."""
    current = parse(model)
    if current is None:
        return model
    best, best_key = model, current[1:]
    for other in available:
        info = parse(other)
        if info is None or info[0] != current[0] or info[1] <= current[1] or (current[2] and not info[2]):
            continue
        if info[1:] > best_key:
            best, best_key = other, info[1:]
    return best


def title(model: str) -> str:
    if (m := CLAUDE_ID.fullmatch(model)) is not None:
        return f"Claude {m[1].title()} {m[2]}" + (f".{m[3]}" if m[3] else "")
    if parse(model) is not None and model.startswith("gemini-"):
        return " ".join(part.capitalize() for part in model.split("-"))
    return model


def fetch(name: str, api_key: str) -> list[dict]:
    """[{"id", "name"}] — модели, которые сервис отдаёт этому ключу."""
    if name == "claude":
        import anthropic

        with anthropic.Anthropic(api_key=api_key, timeout=15.0, max_retries=1) as client:
            return [{"id": m.id, "name": m.display_name or title(m.id)} for m in client.models.list(limit=100)
                    if m.id.startswith("claude-")]
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=15000))
    try:
        found = [(m.name.removeprefix("models/"), m.display_name) for m in client.models.list()
                 if "generateContent" in (m.supported_actions or ())]
    finally:
        client.close()
    return [{"id": model, "name": label or title(model)} for model, label in found
            if model.startswith("gemini-") and not NOT_CHAT.search(model)]


class ModelCatalog:
    def __init__(self, path: Path | None = MODELS_PATH):
        """path=None — хранить только в памяти (для тестов)."""
        self._path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        if path is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                self._data = {name: entry for name, entry in data.items() if entry["models"][0]["id"]}
            except (OSError, ValueError, LookupError, TypeError, AttributeError):
                pass

    def ids(self, name: str) -> list[str]:
        """Только подтверждённые сервисом модели: на догадках обновлять нельзя."""
        return [m["id"] for m in self._data.get(name, {}).get("models", [])]

    def refresh(self, name: str, api_key: str, max_age: float = 0.0) -> bool:
        entry = self._data.get(name)
        if entry and max_age and 0 <= time.time() - entry.get("time", 0) < max_age:
            return True
        try:
            found = fetch(name, api_key)
        except Exception as e:  # noqa: BLE001 — без списка всё работает, просто новых моделей не видно
            log.info("Список моделей %s не получен: %s", PROVIDER_NAMES[name], type(e).__name__)
            return False
        if not found:
            return False
        with self._lock:
            self._data = {**self._data, name: {"time": time.time(), "models": found}}
            if self._path is not None:
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    self._path.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
                except OSError:
                    log.exception("Не удалось сохранить список моделей")
        return True

    def options(self, name: str) -> list[dict]:
        """Для окна настроек: main — новейшие в своём семействе, остальные — под «Все модели»."""
        models = self._data.get(name, {}).get("models") or [{"id": m, "name": title(m)} for m in BUILTIN[name]]
        ids = [m["id"] for m in models]
        result = []
        for m in models:
            info = parse(m["id"])
            result.append({**m, "note": tr(NOTES[info[0]]) if info and info[0] in NOTES else "",
                           "main": info is not None and newest(m["id"], ids) == m["id"]})

        def order(m: dict) -> tuple:
            info = parse(m["id"])
            if info is None:
                return 2, 0, 0
            family = CLAUDE_ORDER.index(info[0]) if info[0] in CLAUDE_ORDER else 0 if m["note"] else 1
            return (0, family, -info[1][0], -info[1][1]) if m["main"] else (1, -info[1][0], -info[1][1])

        return sorted(result, key=order)


def find_upgrades(cfg: dict, catalog: ModelCatalog) -> list[tuple[str, str, str, str]]:
    """[(сервис, поле, старая модель, новая)] — что пора обновить."""
    found = []
    for name in PROVIDER_NAMES:
        for field in FIELDS:
            old = cfg[name][field]
            new = newest(old, catalog.ids(name))
            if new == old or (name == "claude" and field == "answer_model" and cfg[name]["fast_mode"]
                              and old in FAST_MODELS and new not in FAST_MODELS):
                continue
            found.append((name, field, old, new))
    return found


def works(cfg: dict, name: str, field: str, model: str) -> bool:
    """Отвечает ли модель с теми же настройками размышлений, с какими её будет вызывать программа."""
    level = cfg[name][field.replace("_model", "_effort" if name == "claude" else "_thinking")]
    try:
        ping(name, resolve_api_key(cfg, name), model, level)
        return True
    except Exception as e:  # noqa: BLE001
        log.info("Модель %s пока не подходит (%s) — остаётся прежняя", model, type(e).__name__)
        return False


def check_upgrades(cfg: dict, catalog: ModelCatalog) -> list[tuple[str, str, str, str]]:
    """Обновляет списки моделей и возвращает проверенные замены. Ходит в сеть — вызывать в фоне."""
    for name in PROVIDER_NAMES:
        if key := resolve_api_key(cfg, name):
            catalog.refresh(name, key)
    if not cfg["ai"]["auto_update_models"]:
        return []
    return [u for u in find_upgrades(cfg, catalog) if resolve_api_key(cfg, u[0]) and works(cfg, u[0], u[1], u[3])]


def apply_upgrades(cfg: dict, upgrades: list[tuple[str, str, str, str]]) -> list[tuple[str, str]]:
    """Меняет модели в cfg; что пользователь успел поменять сам — не трогает. Возвращает [(старая, новая)]."""
    done = []
    for name, field, old, new in upgrades:
        if cfg["ai"]["auto_update_models"] and cfg[name][field] == old:
            cfg[name][field] = new
            done.append((old, new))
    return done
