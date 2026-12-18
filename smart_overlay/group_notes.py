"""Конспекты группы: то, что опубликовали однокурсники, — в контекст быстрых ответов по этому предмету.

Сервер бота отдаёт список и тексты (docs/bot-contract.md, «Конспекты группы»), здесь их копия на этом ПК. В настройки и в
файлы предметов они не попадают: исчез конспект на сервере — исчезает и здесь, отвязали ПК — стираются все.
"""

import json
import logging
import os
import re
import threading
from collections.abc import Collection
from pathlib import Path

from .bot_client import BotClient, BotError
from .config import LOCAL_DIR
from .context_files import TEXT, ContextFile, estimate_tokens
from .i18n import msg

log = logging.getLogger(__name__)

NOTES_DIR = LOCAL_DIR / "group_notes"
INDEX = "index.json"
BATCH = 20  # столько текстов за один раз: поток один с отправкой лекций, надолго его не занимаем
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class GroupNotes:
    def __init__(self, folder: Path | None = None):
        self._folder = folder or NOTES_DIR
        self._lock = threading.Lock()
        self._revision, self._source = "", ""
        self._items: dict[str, dict] = {}
        try:
            data = json.loads((self._folder / INDEX).read_text(encoding="utf-8"))
            self._items = {i["id"]: i for i in map(_clean, data["items"]) if i is not None and self._path(i["id"]).is_file()}
            self._source = str(data["source"])
            if len(self._items) == len(data["items"]):  # чего-то не хватает — спросим список заново
                self._revision = str(data["revision"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.warning("Не удалось прочитать конспекты группы — заберу их заново")
            self._items = {}

    def _path(self, note_id: str) -> Path:
        return self._folder / f"{note_id}.txt"

    def sync(self, client: BotClient, source: str, wanted: Collection[str], first: str = "") -> tuple[set[str], bool]:
        """Забрать новое. source — какая группа; wanted — предметы, которые есть у человека, first — нужный раньше
        других. Возвращает (предметы, где что-то изменилось; всё ли забрали)."""
        if source != self._source:
            self.clear()
            self._source = source
        known = self._revision.partition("|")
        mine = ",".join(sorted(wanted))  # появился новый предмет — прежнего отпечатка уже мало
        reply = client.notes(known[0] if known[2] == mine else "")
        if reply.get("same") is True:
            return set(), True
        listed = {i["id"]: i for i in map(_clean, reply["notes"] if isinstance(reply.get("notes"), list) else [])
                  if i is not None and i["subject_id"] in wanted}
        changed: set[str] = set()
        for note_id, old in list(self._items.items()):
            if note_id not in listed:
                changed.add(old["subject_id"])
                self._drop(note_id)
        missing = [i for i in listed.values()
                   if i["id"] not in self._items or self._items[i["id"]]["version"] != i["version"]]
        missing.sort(key=lambda i: i["started"], reverse=True)
        missing.sort(key=lambda i: i["subject_id"] != first)
        done = False
        try:
            complete = len(missing) <= BATCH
            for item in missing[:BATCH]:
                try:
                    text = client.note(item["id"]).get("text")
                except BotError as e:
                    if e.status != 404:
                        raise
                    complete = False  # пока читали список, лекцию переделали или удалили
                    continue
                if isinstance(text, str):
                    if (old := self._items.get(item["id"])) is not None:
                        changed.add(old["subject_id"])
                    self._store(item, text)
                    changed.add(item["subject_id"])
            for note_id, item in listed.items():  # могли сменить предмет, не меняя текста
                old = self._items.get(note_id)
                if old is not None and old["version"] == item["version"] and {**item, "tokens": old["tokens"]} != old:
                    changed |= {old["subject_id"], item["subject_id"]}
                    self._items = {**self._items, note_id: {**item, "tokens": old["tokens"]}}
            done = complete
        finally:
            # Отпечаток запоминаем, только когда забрали всё: иначе в следующий раз сервер ответит «новостей нет»
            self._revision = f"{reply.get('revision') or ''}|{mine}" if done else ""
            self._save()
        return changed, done

    def _store(self, item: dict, text: str) -> None:
        self._folder.mkdir(parents=True, exist_ok=True)
        path = self._path(item["id"])
        tmp = path.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
        self._items = {**self._items, item["id"]: {**item, "tokens": estimate_tokens(text)}}

    def _drop(self, note_id: str) -> None:
        self._items = {k: v for k, v in self._items.items() if k != note_id}
        self._path(note_id).unlink(missing_ok=True)

    def _save(self) -> None:
        with self._lock:
            self._folder.mkdir(parents=True, exist_ok=True)
            tmp = self._folder / (INDEX + ".tmp")
            tmp.write_text(json.dumps({"revision": self._revision, "source": self._source,
                                       "items": list(self._items.values())}, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self._folder / INDEX)

    def clear(self) -> set[str]:
        """Забыть всё (ПК отвязали или подключили к другой группе). Возвращает предметы, у которых конспекты были."""
        subjects = {i["subject_id"] for i in self._items.values()}
        for note_id in list(self._items):
            self._drop(note_id)
        self._revision = self._source = ""
        (self._folder / INDEX).unlink(missing_ok=True)
        return subjects

    def listing(self, subject_id: str) -> list[dict]:
        """Конспекты предмета, новые первыми: [{id, started, about, recordings, tokens}]."""
        return sorted((i for i in self._items.values() if i["subject_id"] == subject_id),
                      key=lambda i: i["started"], reverse=True)

    def files(self, subject_id: str) -> list[ContextFile]:
        found = []
        for item in self.listing(subject_id):
            try:
                name = msg("notes.file_name", date=item["started"][:16].replace("T", " "))
                found.append(ContextFile(name, TEXT, self._path(item["id"]).read_bytes()))
            except OSError:
                log.warning("Конспект группы не читается: %s", item["id"])
        return found


def _clean(raw) -> dict | None:
    """Запись списка с сервера; None — непонятная. id становится именем файла, поэтому проверяется строго."""
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not _ID.fullmatch(raw["id"]) \
            or not isinstance(raw.get("subject_id"), str) or not isinstance(raw.get("version"), int) \
            or not isinstance(raw.get("started"), str):
        return None
    recordings = raw.get("recordings")
    return {"id": raw["id"], "version": raw["version"], "subject_id": raw["subject_id"], "started": raw["started"][:25],
            "about": " ".join(str(raw.get("about") or "").split())[:200],
            "recordings": [r for r in recordings if isinstance(r, str)] if isinstance(recordings, list) else [],
            "tokens": raw["tokens"] if isinstance(raw.get("tokens"), int) else 0}


_shared: GroupNotes | None = None


def shared() -> GroupNotes:
    """Общий для программы: пишет поток отправки, читают клиенты ИИ и страница настроек."""
    global _shared
    if _shared is None:
        _shared = GroupNotes()
    return _shared
