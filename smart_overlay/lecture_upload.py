"""Очередь отправки лекций на сервер бота.

Очередь — файл на диске, поэтому она переживает выход, сбой и отсутствие сети. Запись попадает в неё в начале урока;
пока урок идёт, раз в минуту уходит сигнал «пишу», а журнал и слайды — когда журнал закрыт (событие stop может
прийти через минуты после «Стоп», а после сбоя его допишет восстановление при следующем запуске).

В группу уходят только слайды share_*: происхождение каждого файла перечитывается из журнала прямо перед отправкой, а из
самого журнала уходят только события и поля, перечисленные в договоре.

Законченная запись не уходит, пока человек не ответил, делиться ли ею (share = "ask"): её могли начать случайно.
Промежуточный конспект (draft) — те же слайды и журнал, но посреди урока и только по просьбе: файл из них бот присылает
автору в личку.
"""

import hashlib
import io
import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from . import lecture
from .bot_client import BotClient, BotError
from .config import APP_DIR

log = logging.getLogger(__name__)

QUEUE_PATH = APP_DIR / "telegram_queue.json"
BEAT_S = 60
FILE_MAX = 2 * 2**20
KEEP_DONE = 20  # сколько закончившихся записей показывать в настройках
RETRY_S = (30, 60, 120, 300, 600, 1800)  # паузы между попытками, дальше — каждые полчаса
LONG_RETRY_S = 3600  # место или дневной лимит на сервере: чаще спрашивать незачем
WATCH_S = (30, 60, 120, 300, 600, 1800)  # как часто узнавать, опубликован ли конспект
WATCH_DAYS = 14
NO_JOURNAL_DAYS = 2  # журнал так и не закрылся — дальше не ждём

# Состояния записи в очереди:
#   recording — урок идёт или журнал ещё не закрыт;  queued — ждёт отправки;  sending — отправляется;
#   watching — принята, ждём публикации;  declining — решили не делиться, стираем с сервера, что успело уйти;
#   published | failed | error | declined — закончено
OPEN_STATES = ("recording", "queued", "sending", "watching", "declining")
ASK_S = 3600  # запись ждёт ответа человека: сервер о ней спрашивать незачем

# Что из журнала уходит на сервер. Остальное (снимки отметок, чужие события) остаётся на ПК.
EVENT_FIELDS = {
    "start": ("t", "title", "wall", "schema", "recording_id", "started_utc", "tz_offset_min", "meeting_name", "trigger",
              "language", "asr_model", "asr_device", "app_version"),
    "subject": ("t", "preset_id", "subject_id", "name", "source"),
    "phrase": ("t", "end", "text", "key", "speaker", "lp", "nsp"),
    "slide": ("t", "file", "origin"),
    "slide_update": ("t", "file", "origin"),
    "mark": ("t",),
    "meeting": ("t", "name"),
    "stop": ("t", "reason"),
}


def clean_event(event: dict) -> dict:
    return {"type": event["type"], **{k: event[k] for k in EVENT_FIELDS[event["type"]] if k in event}}


def clean_journal(events: list[dict], files: list[str]) -> bytes:
    """Журнал для сервера: без слайдов, которые не уходят, и без снимков отметок."""
    lines = [json.dumps(clean_event(e), ensure_ascii=False) for e in events if e["type"] in EVENT_FIELDS
             and (e["type"] not in ("slide", "slide_update") or e.get("file") in files)]
    return ("\n".join(lines) + "\n").encode()


def fit_jpeg(data: bytes) -> bytes | None:
    """Слайд не больше предела сервера; None — это не картинка."""
    try:
        if len(data) <= FILE_MAX and data[:2] == b"\xff\xd8":
            return data
        with Image.open(io.BytesIO(data)) as image:
            image = image.convert("RGB")
            for quality, side in ((75, 1920), (60, 1920), (60, 1280)):
                image.thumbnail((side, side), Image.Resampling.LANCZOS)
                out = io.BytesIO()
                image.save(out, format="JPEG", quality=quality)
                if out.tell() <= FILE_MAX:
                    return out.getvalue()
    except OSError:
        pass
    return None


class Paused(Exception):
    """Очередь остановлена целиком (выход, отвязка, отправку выключили)."""


class UploadQueue:
    """Очередь и её поток. client() отдаёт клиента с токеном или None, если ПК не подключён; enabled() — включена ли
    отправка; on_problem(code) — сервер отказал всей очереди (доступ отозван, нужна новая версия): после этого client()
    должен отдавать None, пока человек это не исправит."""

    def __init__(self, client: Callable[[], BotClient | None], enabled: Callable[[], bool], target: Callable[[], str],
                 on_problem: Callable[[str], None] = lambda code: None, on_tick: Callable[[], None] = lambda: None,
                 path: Path = QUEUE_PATH, clock: Callable[[], float] = time.time,
                 on_draft: Callable[[str], None] = lambda code: None,
                 on_decided: Callable[[str], None] = lambda recording_id: None):
        self._client, self._enabled, self._on_problem, self._on_tick = client, enabled, on_problem, on_tick
        self._target = target  # группа, к которой подключён ПК: запись, сделанная для одной, в другую не уйдёт
        self._path, self._clock = path, clock
        self._on_draft = on_draft  # промежуточный конспект, о котором просили в программе: ушёл ("") или код ошибки
        self._drafts: set[str] = set()
        self._on_decided = on_decided  # спрашивать об этой записи больше не надо: ответили в настройках или убрали
        self._lock = threading.RLock()
        self._live: dict[str, lecture.LectureRecorder] = {}
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._items: list[dict] = []
        try:
            items = json.loads(path.read_text(encoding="utf-8"))["items"]
            self._items = [i for i in items if isinstance(i, dict) and i.get("id") and i.get("folder")]
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            log.exception("Не удалось прочитать очередь отправки")
            try:
                os.replace(path, path.with_suffix(".broken"))
            except OSError:
                pass
        for item in self._items:
            if item["state"] == "sending":
                item["state"] = "queued"

    # ---------- извне (любой поток) ----------

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="telegram-upload", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """Сеть не ждём: недосланное уйдёт при следующем запуске."""
        self._stopping.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(timeout=1)

    def begin(self, recorder: lecture.LectureRecorder, ask: bool = False) -> None:
        """Урок начался, отправка включена: с этого момента запись в очереди. ask — после конца не отправлять, пока
        человек не решит (share)."""
        with self._lock:
            self._live[recorder.recording_id] = recorder
            self._items.append({
                "id": recorder.recording_id, "folder": str(recorder.folder), "title": recorder.title, "state": "recording",
                "target": self._target(), "added": self._clock(), "since": self._clock(), "next": 0, "attempts": 0, "error": "", "created": False, "sent": {}, "skipped": [],
                "share": "ask" if ask else "yes", "post_url": "", "server_state": ""})
            self._save()
        self._wake.set()

    def finished(self, recording_id: str) -> None:
        """Журнал закрыт. Если этого вызова не было (сбой), закрытый журнал найдётся на диске."""
        with self._lock:
            self._live.pop(recording_id, None)
            self._drafts.discard(recording_id)
            for item in self._items:
                if item["id"] == recording_id:
                    item["next"] = 0
        self._wake.set()

    def hold(self, recording_id: str, ask: bool = True) -> bool:
        """Спрашивать ли перед отправкой. False — такой записи в очереди нет или её уже отменили."""
        with self._lock:
            item = self._find(recording_id)
            if item is None or item["state"] != "recording":
                return False
            self._set(item, share="ask" if ask else "yes")
            return True

    def share(self, recording_id: str, yes: bool) -> None:
        """Ответ человека. «Нет» стирает с сервера и то, что ушло туда по ходу урока; запись на диске остаётся."""
        with self._lock:
            item = self._find(recording_id)
            if item is None or item["state"] != "recording" or item.get("share") != "ask":
                return
            if yes:
                self._set(item, share="yes", since=self._clock(), next=0)
            else:
                self._live.pop(recording_id, None)
                self._drafts.discard(recording_id)
                self._set(item, state="declining", error="", attempts=0, next=0)
        self._on_decided(recording_id)
        self._wake.set()

    def waiting(self) -> list[dict]:
        """Законченные записи, о которых человек ещё не решил, старые первыми."""
        with self._lock:
            return [{"id": i["id"], "title": i["title"], "added": i["added"]} for i in self._items
                    if self._asks(i) and i["id"] not in self._live]

    def draft(self, recording_id: str) -> bool:
        """Передать то, что уже записано, не останавливая урок. False — этой записи в очереди нет."""
        with self._lock:
            if recording_id not in self._live or self._find(recording_id) is None:
                return False
            self._drafts.add(recording_id)
        self._wake.set()
        return True

    def is_live(self, recording_id: str) -> bool:
        with self._lock:
            return recording_id in self._live

    def _find(self, recording_id: str) -> dict | None:
        return next((i for i in self._items if i["id"] == recording_id), None)

    @staticmethod
    def _asks(item: dict) -> bool:
        return item["state"] == "recording" and item.get("share") == "ask"

    def wake(self) -> None:
        self._wake.set()

    def retry(self, recording_id: str = "") -> None:
        """Попробовать сейчас: одну запись (в том числе закончившуюся ошибкой) или все ждущие."""
        with self._lock:
            for item in self._items:
                if recording_id and item["id"] == recording_id and item["state"] == "declined":  # передумали
                    item.update(state="queued", share="yes", attempts=0, created=False, sent={}, skipped=[],
                                since=self._clock())
                if recording_id and item["id"] == recording_id and item["state"] in ("error", "failed"):
                    item.update(state="watching" if item["state"] == "failed" else
                                "recording" if item.get("share") == "ask" else "queued", attempts=0, error="",
                                since=self._clock())
                if item["state"] in OPEN_STATES and recording_id in ("", item["id"]):
                    item["next"] = 0
            self._save()
        self._wake.set()

    def cancel(self) -> None:
        """Отправку выключили: неотправленное само уже не уйдёт — только по кнопке «Повторить». Иначе лекция, ради
        которой отправку выключили, ушла бы в группу, когда её включат снова. Записи, о которых ещё спросим, остаются:
        без ответа они и так не уйдут, а «не делиться» должно стереть переданное."""
        with self._lock:
            asks = {i["id"] for i in self._items if self._asks(i)}
            self._live = {k: v for k, v in self._live.items() if k in asks}
            for item in self._items:
                if item["id"] not in asks and item["state"] in ("recording", "queued", "sending"):
                    item.update(state="error", error="turned_off")
            self._save()

    def remove(self, recording_id: str) -> None:
        """Не отправлять. То, что уже принял сервер, этим не отзывается."""
        with self._lock:
            self._live.pop(recording_id, None)
            self._items = [i for i in self._items if i["id"] != recording_id]
            self._save()
        self._on_decided(recording_id)

    def snapshot(self) -> list[dict]:
        """Очередь для страницы настроек, новые сверху. Путей к файлам здесь нет."""
        with self._lock:
            return [{k: i[k] for k in ("id", "title", "state", "added", "error", "post_url", "server_state")}
                    | ({"state": "ask"} if self._asks(i) and i["id"] not in self._live else {})
                    | {"slides": len(i["sent"]), "subject": i.get("subject", ""), "next": i["next"]}
                    for i in reversed(self._items)]

    # ---------- файл очереди ----------

    def _save(self) -> None:
        with self._lock:
            done = [i for i in self._items if i["state"] not in OPEN_STATES]
            drop = {id(i) for i in done[:-KEEP_DONE]}
            self._items = [i for i in self._items if id(i) not in drop]
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps({"items": self._items}, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, self._path)
            except OSError:
                log.exception("Не удалось сохранить очередь отправки")

    def _set(self, item: dict, **fields) -> None:
        with self._lock:
            item.update(fields)
            self._save()

    def _known(self, item: dict) -> bool:
        with self._lock:
            return any(i is item for i in self._items)

    # ---------- поток ----------

    def _run(self) -> None:
        while not self._stopping.is_set():
            self._wake.clear()
            active = False
            try:
                active = self.step()
            except Exception:
                log.exception("Ошибка очереди отправки")
            self._wake.wait(self._pause() if active else BEAT_S)

    def _pause(self) -> float:
        with self._lock:
            times = [i["next"] for i in self._items if i["state"] in OPEN_STATES]
        return min(max(min(times, default=float("inf")) - self._clock(), 1), BEAT_S)

    def step(self) -> bool:
        """Один обход: сигналы идущих уроков, потом всё, чему пришло время. False — отправлять сейчас нельзя."""
        self._on_tick()
        client = self._client() if self._enabled() else None
        if client is None:
            return False
        try:
            with self._lock:
                items = list(self._items)
            for item in items:
                self._beat(client)
                if item["state"] in OPEN_STATES and item["next"] <= self._clock() and self._known(item):
                    self._advance(client, item)
            return True
        except Paused:
            return False
        finally:
            client.close()

    def _check(self) -> None:
        if self._stopping.is_set() or not self._enabled():
            raise Paused

    def _advance(self, client: BotClient, item: dict) -> None:
        try:
            if item["state"] == "declining":
                self._withdraw(client, item)
            elif item["target"] != self._target():
                self._set(item, state="error", error="other_group")
            elif item["state"] == "watching":
                self._watch(client, item)
            elif item["id"] in self._live:
                return  # о ней заботится _beat
            elif self._asks(item):
                if (Path(item["folder"]) / lecture.JOURNAL).is_file():
                    item["next"] = self._clock() + ASK_S
                else:
                    self._set(item, state="error", error="no_folder")
            elif self._closed(item):
                self._upload(client, item)
        except Paused:
            self._set(item, state="queued" if item["state"] == "sending" else item["state"])
            raise
        except BotError as e:
            self._failed(item, e)
        except Exception:
            log.exception("Отправка лекции: непредвиденная ошибка")
            self._failed(item, BotError("local"))

    def _failed(self, item: dict, e: BotError) -> None:
        log.warning("Отправка лекции: %s", e.code)
        if item["state"] not in OPEN_STATES:  # тем временем отменили
            return
        state = item["state"] if item["state"] in ("watching", "declining") else "queued"
        attempts = item["attempts"] + 1
        pause = RETRY_S[min(attempts, len(RETRY_S)) - 1]
        if e.code in ("unauthorized", "upgrade_required"):
            # дело не в этой записи: вся очередь ждёт, пока человек подключит ПК или обновит программу
            self._set(item, state=state, error=e.code, next=0)
            self._on_problem(e.code)
            raise Paused
        if e.status in (429, 507):
            pause = max(LONG_RETRY_S, e.retry_after)
        elif e.status in (400, 404, 409, 413, 415) and e.code != "no_journal" \
                and (state != "declining" or e.code == "recording_closed"):
            self._set(item, state="error", error=e.code, attempts=attempts)  # повтор ничего не изменит
            return
        self._set(item, state=state, error=e.code, attempts=attempts, next=self._clock() + pause)

    # ---------- урок идёт ----------

    def _beat(self, client: BotClient) -> None:
        """Сигналы «пишу» идущих уроков. Неудача ничего не портит: запись всё равно уйдёт целиком потом."""
        self._check()
        for recording_id, recorder in list(self._live.items()):
            with self._lock:
                item = next((i for i in self._items if i["id"] == recording_id), None)
            if item is None or item["target"] != self._target() \
                    or item["next"] > self._clock() and recording_id not in self._drafts:
                continue
            item["next"] = self._clock() + BEAT_S
            subject = recorder.subject_name
            try:
                if not item["created"]:
                    self._create(client, item, lecture.read_events(recorder.folder))
                wanted = client.heartbeat(recording_id, recorder.elapsed,
                                          recorder.subject_id if recorder.confirmed else None)
                self._set(item, error="", subject=subject)
                if wanted or recording_id in self._drafts:
                    self._send_draft(client, item, Path(recorder.folder))
            except BotError as e:
                if e.status == 404:
                    item["created"] = False
                self._set(item, error=e.code, subject=subject)
                self._draft_done(recording_id, e.code)
                if e.code in ("unauthorized", "upgrade_required"):
                    self._on_problem(e.code)
                    raise Paused from None
            except OSError:
                log.exception("Отправка лекции: журнал не читается")
                self._draft_done(recording_id, "local")

    def _send_draft(self, client: BotClient, item: dict, folder: Path) -> None:
        """Слайды и журнал на эту минуту; бот соберёт из них файл и пришлёт автору. Запись остаётся открытой: после
        «Стоп» журнал уйдёт заново целиком, а дополненные слайды заменятся."""
        events = lecture.read_events(folder)
        files = lecture.shareable_files(folder)
        for name in files:
            self._check()
            if item["id"] not in self._live:  # пока отправляли, урок закончили и решили не делиться
                return
            self._send_file(client, item, folder, name)
        self._set(item, skipped=[])  # неудачный слайд до конца урока ещё может замениться
        client.put_journal(item["id"], clean_journal(events, [n for n in files if n in item["sent"]]))
        client.draft(item["id"])
        log.info("Промежуточный конспект передан: %d слайдов", len(item["sent"]))
        self._draft_done(item["id"], "")

    def _draft_done(self, recording_id: str, code: str) -> None:
        if recording_id in self._drafts:  # о просьбе из бота ответит сам бот
            self._drafts.discard(recording_id)
            self._on_draft(code)

    def _withdraw(self, client: BotClient, item: dict) -> None:
        try:
            client.withdraw(item["id"])
        except BotError as e:
            if e.code != "not_found":  # просто 404 отвечает и прокси, пока сервер перезапускается
                raise
        with self._lock:
            if item["state"] == "declining":
                self._set(item, state="declined", error="", created=False, sent={}, skipped=[])

    def _create(self, client: BotClient, item: dict, events: list[dict]) -> str:
        start = next((e for e in events if e["type"] == "start"), None)
        if start is None or start.get("recording_id") != item["id"]:
            raise BotError("bad_journal", 400)
        subject = next((e for e in reversed(events) if e["type"] == "subject"), None)
        status = client.create(clean_event(start), clean_event(subject) if subject else None)
        self._set(item, created=True, subject=(subject or {}).get("name", ""))
        return status

    # ---------- урок закончился ----------

    def _closed(self, item: dict) -> bool:
        """Дописан ли журнал: есть событие stop и никто его не держит."""
        folder = Path(item["folder"])
        if not (folder / lecture.JOURNAL).is_file():
            self._set(item, state="error", error="no_folder")
            return False
        if lecture.is_closed(folder):
            return True
        if self._clock() - item["since"] > NO_JOURNAL_DAYS * 86400:
            self._set(item, state="error", error="not_closed")
        else:
            self._set(item, next=self._clock() + 5)
        return False

    def _upload(self, client: BotClient, item: dict) -> None:
        folder = Path(item["folder"])
        self._set(item, state="sending", error="")
        events = lecture.read_events(folder)
        status = self._create(client, item, events)
        if status not in ("", "uploading"):  # ответ на прошлый complete потерялся
            self._accepted(item, status)
            return
        files = lecture.shareable_files(folder)
        try:
            for _ in range(3):
                for name in files:
                    self._check()
                    self._beat(client)
                    self._send_file(client, item, folder, name)
                sent = [n for n in files if n in item["sent"]]
                self._check()
                client.put_journal(item["id"], clean_journal(events, sent))
                reply = client.complete(item["id"], sent)
                missing = [str(n) for n in reply.get("missing") or []]
                if not missing:
                    self._accepted(item, str(reply.get("status") or "processing"))
                    return
                self._set(item, sent={k: v for k, v in item["sent"].items() if k not in missing})
        except BotError as e:
            if e.code != "recording_closed":
                raise
            self._accepted(item, str(client.state(item["id"]).get("status") or "processing"))
            return
        raise BotError("incomplete")

    def _send_file(self, client: BotClient, item: dict, folder: Path, name: str) -> None:
        if name in item["skipped"]:
            return
        if not lecture.can_share(folder, name):  # происхождение — ещё раз, по журналу на диске
            log.warning("Слайд %s не отправлен: это не снимок демонстрации", name)
            return
        data = fit_jpeg((folder / name).read_bytes())
        if data is not None and item["sent"].get(name) == hashlib.sha256(data).hexdigest():
            return  # слайд уже там и с тех пор не дополнился
        try:
            if data is None:
                raise BotError("not_jpeg", 415)
            client.put_file(item["id"], name, data)
        except BotError as e:
            if e.code not in ("not_jpeg", "too_large", "too_many_files", "bad_name"):
                raise
            log.warning("Слайд %s не отправлен: %s", name, e.code)  # остальное из-за него не задерживаем
            self._set(item, skipped=[*item["skipped"], name])
            return
        self._set(item, sent={**item["sent"], name: hashlib.sha256(data).hexdigest()})

    def _accepted(self, item: dict, status: str) -> None:
        log.info("Лекция отправлена на сервер: %d слайдов", len(item["sent"]))
        self._set(item, state="watching", server_state=status, attempts=0, error="", next=self._clock() + WATCH_S[0])

    def _watch(self, client: BotClient, item: dict) -> None:
        reply = client.state(item["id"])
        status, url = str(reply.get("status") or ""), str(reply.get("post_url") or "")
        if status in ("published", "failed"):
            self._set(item, state=status, server_state=status, error="",
                      post_url=url if url.startswith("https://t.me/") else "")
        elif status == "uploading":  # сервер восстановили из копии: отправляем заново
            self._set(item, state="queued", sent={}, next=0)
        elif self._clock() - item["since"] > WATCH_DAYS * 86400:
            self._set(item, state="error", error="too_long")
        else:
            attempts = item["attempts"] + 1
            self._set(item, server_state=status, attempts=attempts, error="",
                      next=self._clock() + WATCH_S[min(attempts, len(WATCH_S)) - 1])
