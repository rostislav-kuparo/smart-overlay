"""Группа в Telegram: подключение этого ПК, предметы и отправка лекций — всё, чем управляет раздел настроек.

С Telegram программа сама не общается, только с сервером бота (bot_client.py). Предметы → пресеты — subject_sync.py,
очередь — lecture_upload.py.
"""

import copy
import logging
import platform
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import subject_sync
from .bot_client import ACCOUNT_PATH, Account, BotClient, BotError, normalize_server
from .config import BOT_SERVER, ConfigStore
from .i18n import MESSAGES, msg
from .lecture_upload import QUEUE_PATH, UploadQueue

log = logging.getLogger(__name__)

SYNC_S = 3600
SYNC_RETRY_S = 300


def error_text(code: str) -> str:
    """Ошибка сервера или очереди понятными словами."""
    if not code:
        return ""
    key = f"tg.err.{code}"
    return msg(key) if key in MESSAGES else msg("tg.err.server")


class TelegramLink:
    def __init__(self, store: ConfigStore, on_changed: Callable[[dict, dict], None], account_path: Path = ACCOUNT_PATH,
                 queue_path: Path = QUEUE_PATH, transport=None, on_notice: Callable[[str], None] = lambda text: None):
        self._store, self._on_changed, self._transport = store, on_changed, transport
        self._on_notice = on_notice  # то, что человеку надо узнать, даже если окно настроек закрыто
        self.account = Account(account_path)
        self.queue = UploadQueue(self._client, lambda: self.sending, lambda: self.target, self._refused, self._tick,
                                 queue_path)
        self.problem = ""  # unauthorized | upgrade_required: дальше без человека нельзя
        self._subjects: list[dict] = []
        self._sync_error = ""
        self._sync_at = 0.0  # time.monotonic() следующей сверки предметов
        self._lock = threading.Lock()  # подключение, отвязка и сверка — по одному

    # ---------- для программы ----------

    @property
    def sending(self) -> bool:
        return self.account.linked and self._store.get()["telegram"]["send"]

    @property
    def target(self) -> str:
        return self._target(self.account.get())

    @staticmethod
    def _target(account: dict) -> str:
        return f"{account['server']}#{account['group']['id']}" if account else ""

    def start(self) -> None:
        self.queue.start()

    def stop(self) -> None:
        self.queue.stop()

    def begin(self, recorder) -> None:
        """Урок начался. В очередь он попадает, только если отправка уже включена."""
        if self.sending:
            self.queue.begin(recorder)

    def finished(self, recording_id: str) -> None:
        self.queue.finished(recording_id)

    # ---------- сервер ----------

    def _client(self) -> BotClient | None:
        account = self.account.get()
        if not account or self.problem:
            return None
        return BotClient(account["server"], account["device_token"], self._transport)

    def _refused(self, code: str) -> None:
        if self.problem != code:
            self.problem = code
            self._on_notice(error_text(code))

    def _tick(self) -> None:
        """Из потока очереди: время от времени сверять предметы."""
        if self.account.linked and not self.problem and time.monotonic() >= self._sync_at:
            self.sync()

    def sync(self) -> str:
        """Забрать предметы группы и привести к ним пресеты. Возвращает код ошибки или пусто."""
        with self._lock:
            client = self._client()
            if client is None:
                return self.problem or "not_linked"
            self._sync_at = time.monotonic() + SYNC_RETRY_S
            try:
                raw = client.subjects().get("subjects")
            except BotError as e:
                self._sync_error = e.code
                if e.code in ("unauthorized", "upgrade_required"):
                    self._refused(e.code)
                return e.code
            finally:
                client.close()
            self._subjects = [
                {"id": s["id"], "name": " ".join(s["name"].split())[:120] or "?", "archived": bool(s.get("archived"))}
                for s in raw if isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"]
                and isinstance(s.get("name"), str)] if isinstance(raw, list) else []
            self._sync_at, self._sync_error = time.monotonic() + SYNC_S, ""
            self._update(lambda cfg: subject_sync.apply(cfg, self._subjects, self._group))
            return ""

    @property
    def _group(self) -> str:
        return self.account.get().get("group", {}).get("title", "")

    def _update(self, change: Callable[[dict], bool]) -> bool:
        """Изменить настройки, только если есть что менять: change возвращает, изменилось ли что-нибудь."""
        if not change(copy.deepcopy(self._store.get())):
            return False

        def apply(cfg: dict) -> None:
            change(cfg)

        self._on_changed(*self._store.update(apply))
        return True

    # ---------- действия со страницы ----------

    def action(self, name: str, body: dict) -> str | None:
        """Выполнить действие страницы. Возвращает текст ошибки, пустую строку — получилось, None — такого нет."""
        handler = {
            "pair": self._pair, "unpair": self._unpair, "send": self._set_send, "sync": self._sync_now,
            "link": self._link_subject, "retry": self._retry, "remove": self._remove,
        }.get(name)
        if handler is None:
            return None
        try:
            return handler(body) or ""
        except BotError as e:
            return error_text(e.code)

    def _pair(self, body: dict) -> str:
        server = normalize_server(str(body.get("server") or ""))
        code = "".join(c for c in str(body.get("code") or "") if c.isalnum())[:32]
        if not code:
            raise BotError("bad_code")
        with self._lock:
            client = BotClient(server, transport=self._transport)
            try:
                reply = client.pair(code, platform.node()[:64] or "Windows")
            finally:
                client.close()
            group, user = reply.get("group"), reply.get("user")
            if not isinstance(reply.get("device_token"), str) or not isinstance(group, dict) or not group.get("id"):
                raise BotError("server")
            before = self.target
            self.account.save({
                "server": server, "device_token": reply["device_token"], "device_id": str(reply.get("device_id") or ""),
                "group": {"id": str(group["id"]), "title": str(group.get("title") or "")[:128]},
                "user": str(user.get("name") or "")[:128] if isinstance(user, dict) else ""})
            self.problem, self._subjects = "", []
        log.info("ПК подключён к группе")

        def remember(cfg: dict) -> bool:
            section = cfg["telegram"]
            old = dict(section)
            section["server"] = server
            if before != self.target:  # новая группа — новое согласие
                section["send"] = False
            return section != old

        self._update(remember)
        self.sync()
        self.queue.wake()
        return ""

    def _unpair(self, body: dict) -> str:
        with self._lock:
            account = self.account.get()
            if not account:
                return ""
            client, told = BotClient(account["server"], account["device_token"], self._transport), True
            try:
                client.forget_device()
            except BotError as e:
                told = e.code == "unauthorized"
            finally:
                client.close()
            self.account.clear()
            self.problem, self._subjects, self._sync_error = "", [], ""
        self._update(self._send_is(False))
        self.queue.cancel()
        log.info("ПК отвязан от группы")
        return "" if told else msg("tg.unpaired_offline")

    @staticmethod
    def _send_is(value: bool) -> Callable[[dict], bool]:
        def change(cfg: dict) -> bool:
            changed = cfg["telegram"]["send"] != value
            cfg["telegram"]["send"] = value
            return changed

        return change

    def _set_send(self, body: dict) -> str:
        value = bool(body.get("value"))
        if value and not self.account.linked:
            raise BotError("not_linked")
        self._update(self._send_is(value))
        if not value:
            self.queue.cancel()
        self.queue.wake()
        return ""

    def _sync_now(self, body: dict) -> str:
        self._clear_upgrade()
        return error_text(self.sync())

    def _clear_upgrade(self) -> None:
        # «Нужна новая версия» — не приговор: на сервере могли снизить требование
        if self.problem == "upgrade_required":
            self.problem = ""

    def _link_subject(self, body: dict) -> str:
        subject = next((s for s in self._subjects if s["id"] == body.get("subject_id")), None)
        preset_id = str(body.get("preset_id") or "")
        if subject is None or not self._update(
                lambda cfg: subject_sync.link(cfg, subject, preset_id, self._group)):
            return msg("error.invalid")
        return ""

    def _retry(self, body: dict) -> str:
        if not self.sending:
            raise BotError("turned_off" if self.account.linked else "not_linked")
        self._clear_upgrade()
        self.queue.retry(str(body.get("id") or ""))
        return ""

    def _remove(self, body: dict) -> str:
        self.queue.remove(str(body.get("id") or ""))
        return ""

    def state(self) -> dict:
        """Для страницы настроек. Токена здесь нет и быть не должно."""
        cfg, account = self._store.get(), self.account.get()
        presets = {p["subject_id"]: p for p in cfg["presets"]["items"] if p.get("subject_id")}
        subjects = [{**s, "preset": presets[s["id"]]["name"] if s["id"] in presets else "",
                     "hidden": bool(presets.get(s["id"], {}).get("hidden"))} for s in self._subjects]
        return {
            "linked": bool(account), "server": account.get("server") or cfg["telegram"]["server"] or BOT_SERVER,
            "group": self._group, "user": account.get("user", ""), "send": cfg["telegram"]["send"],
            "problem": self.problem, "problem_text": error_text(self.problem),
            "sync_error": "" if self.problem else error_text(self._sync_error),
            "subjects": subjects, "suggestions": subject_sync.suggestions(cfg, self._subjects),
            "queue": [{**i, "error": error_text(i["error"]), "error_code": i["error"], "text": self._item_text(i)}
                      for i in self.queue.snapshot()],
        }

    def _item_text(self, item: dict) -> str:
        if item["state"] == "watching" and item["server_state"] == "needs_subject":
            return msg("tg.state.needs_subject")
        if item["state"] == "queued" and item["next"] > time.time():
            return msg("tg.state.retry", time=time.strftime("%H:%M", time.localtime(item["next"])))
        return msg("tg.state." + item["state"])
