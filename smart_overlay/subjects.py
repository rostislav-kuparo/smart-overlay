"""Какой предмет записывают: подсказка для окна выбора и память «встреча Teams → пресет». Без Qt и Windows."""

import json
import logging
import threading
from dataclasses import dataclass
from pathlib import Path

from .config import APP_DIR, find_preset

log = logging.getLogger(__name__)

MEMORY_PATH = APP_DIR / "meetings.json"
MEMORY_LIMIT = 200  # встреч; самые давние забываются


@dataclass(frozen=True)
class Suggestion:
    preset: dict | None  # None — подсказать нечего
    source: str  # schedule | remembered | default — он и пишется в журнал, если с подсказкой согласились


class MeetingMemory:
    """Для какой встречи Teams какой предмет выбирали в прошлый раз: {название встречи: id пресета}."""

    def __init__(self, path: Path = MEMORY_PATH):
        self._path = path
        self._lock = threading.Lock()
        self._known: dict[str, str] = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            self._known = {str(k): str(v) for k, v in data.items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError):
            log.exception("Не удалось прочитать запомненные встречи")

    @staticmethod
    def _key(meeting: str) -> str:
        return " ".join(meeting.casefold().split())

    def get(self, meeting: str) -> str:
        return self._known.get(self._key(meeting), "")

    def remember(self, meeting: str, preset_id: str) -> None:
        """preset_id "" — встречу записывали без предмета: прежний выбор забываем."""
        key = self._key(meeting)
        if not key or self._known.get(key, "") == preset_id:
            return
        with self._lock:
            known = {k: v for k, v in self._known.items() if k != key}
            if preset_id:
                known[key] = preset_id
            self._known = dict(list(known.items())[-MEMORY_LIMIT:])
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self._known, ensure_ascii=False, indent=1), encoding="utf-8")
                tmp.replace(self._path)
            except OSError:
                log.exception("Не удалось запомнить предмет встречи")


def suggest(cfg: dict, memory: MeetingMemory, lesson_preset: str = "", meeting: str = "") -> Suggestion:
    """Урок расписания → запомненное название встречи → активный пресет. Удалённые пресеты пропускаются."""
    for preset_id, source in ((lesson_preset, "schedule"), (memory.get(meeting), "remembered"),
                              (cfg["presets"]["active"], "default")):
        if (preset := find_preset(cfg, preset_id)) is not None:
            return Suggestion(preset, source)
    return Suggestion(None, "default")
