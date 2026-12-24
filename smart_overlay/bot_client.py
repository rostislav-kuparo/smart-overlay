"""Сервер бота (docs/bot-contract.md): запросы и подключение этого ПК.

Токен устройства хранится отдельно от config.toml — в файле, зашифрованном DPAPI: прочитать его может только этот
пользователь Windows на этом ПК. В журнал программы и на страницу настроек он не попадает. Вместе с токеном записан
адрес сервера, который его выдал: на другой адрес токен не уйдёт, даже если адрес в настройках сменили.
"""

import base64
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import logging
import os
import re
import threading
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from . import __version__
from .config import APP_DIR

log = logging.getLogger(__name__)

ACCOUNT_PATH = APP_DIR / "telegram.dat"
TIMEOUT = httpx.Timeout(30, connect=10)
UPLOAD_TIMEOUT = httpx.Timeout(180, connect=10)
LOCAL_HOSTS = ("localhost", "127.0.0.1")


class BotError(Exception):
    """Ошибка сервера бота. code — из договора; offline — не дозвонились; server — непонятный ответ."""

    def __init__(self, code: str, status: int = 0, retry_after: int = 0):
        super().__init__(code)
        self.code, self.status, self.retry_after = code, status, retry_after


def normalize_server(address: str) -> str:
    """«bot.example.com/» → «https://bot.example.com». Без шифрования — только сервер на этом же ПК."""
    text = address.strip()
    if text and "://" not in text:
        text = "https://" + text
    try:
        url = urlsplit(text)
        host, port = url.hostname or "", url.port
    except ValueError:
        raise BotError("bad_server") from None
    if not re.fullmatch(r"[a-z0-9.-]+", host) or url.username or url.password \
            or not (url.scheme == "https" or url.scheme == "http" and host in LOCAL_HOSTS):
        raise BotError("bad_server")
    return f"{url.scheme}://{host}" + (f":{port}" if port else "")


class BotClient:
    """Запросы API v1. Каждый возвращает разобранный ответ или бросает BotError."""

    def __init__(self, server: str, token: str = "", transport: httpx.BaseTransport | None = None):
        self.server = server
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        # Перенаправлениям не следуем: токен не должен уйти на другой адрес
        self._http = httpx.Client(base_url=server + "/api/v1", headers=headers, timeout=TIMEOUT,
                                  follow_redirects=False, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            log.info("Сервер бота не отвечает: %s", type(e).__name__)
            raise BotError("offline") from None
        if response.status_code == 204:
            return {}
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 200 and isinstance(data, dict):
            return data
        error = data.get("error") if isinstance(data, dict) else None
        code = str(error.get("code") or "") if isinstance(error, dict) else ""
        retry = response.headers.get("Retry-After", "")
        if response.status_code == 401:
            code = "unauthorized"
        elif response.status_code == 426:
            code = "upgrade_required"
        raise BotError(code or "server", response.status_code, int(retry) if retry.isdecimal() else 0)

    def pair(self, code: str, device_name: str) -> dict:
        return self._call("POST", "/pair", json={"code": code, "device_name": device_name, "app_version": __version__})

    def forget_device(self) -> None:
        self._call("DELETE", "/me/device")

    def subjects(self) -> dict:
        return self._call("GET", "/subjects")

    def notes(self, known: str = "") -> dict:
        return self._call("GET", "/notes", params={"known": known} if known else None)

    def note(self, note_id: str) -> dict:
        return self._call("GET", f"/notes/{quote(note_id)}")

    def create(self, start: dict, subject: dict | None) -> str:
        return str(self._call("POST", "/recordings", json={"start": start, "subject": subject}).get("status", ""))

    def heartbeat(self, recording_id: str, t: float, subject_id: str | None) -> bool:
        """True — человек попросил в боте промежуточный конспект."""
        reply = self._call("POST", f"/recordings/{recording_id}/heartbeat",
                           json={"t": round(t, 1), "subject_id": subject_id})
        return bool(reply.get("draft"))

    def draft(self, recording_id: str) -> None:
        self._call("POST", f"/recordings/{recording_id}/draft")

    def withdraw(self, recording_id: str) -> None:
        self._call("DELETE", f"/recordings/{recording_id}")

    def put_journal(self, recording_id: str, data: bytes) -> None:
        self._call("PUT", f"/recordings/{recording_id}/journal", content=data, timeout=UPLOAD_TIMEOUT,
                   headers={"Content-Type": "application/x-ndjson"})

    def put_file(self, recording_id: str, name: str, data: bytes) -> None:
        self._call("PUT", f"/recordings/{recording_id}/files/{quote(name)}", content=data, timeout=UPLOAD_TIMEOUT,
                   headers={"Content-Type": "image/jpeg", "X-Content-SHA256": hashlib.sha256(data).hexdigest()})

    def complete(self, recording_id: str, files: list[str]) -> dict:
        return self._call("POST", f"/recordings/{recording_id}/complete", json={"files": files})

    def state(self, recording_id: str) -> dict:
        return self._call("GET", f"/recordings/{recording_id}")


# ---------- хранение токена ----------

class _Blob(ctypes.Structure):
    _fields_ = [("size", wt.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(name: str, data: bytes) -> bytes:
    source, result = _Blob(len(data), ctypes.create_string_buffer(data, len(data))), _Blob()
    # 1 = CRYPTPROTECT_UI_FORBIDDEN
    if not getattr(ctypes.windll.crypt32, name)(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise OSError(ctypes.GetLastError(), name)
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(result.data)


def protect(data: bytes) -> bytes:
    return _dpapi("CryptProtectData", data)


def unprotect(data: bytes) -> bytes:
    return _dpapi("CryptUnprotectData", data)


class Account:
    """Подключение этого ПК к группе: {server, device_token, device_id, user, group} или пусто."""

    def __init__(self, path: Path = ACCOUNT_PATH):
        self._path = path
        self._lock = threading.Lock()
        self._data: dict = {}
        try:
            data = json.loads(unprotect(base64.b64decode(path.read_bytes())))
            if isinstance(data, dict) and data.get("device_token") and data.get("server"):
                self._data = data
        except FileNotFoundError:
            pass
        except (OSError, ValueError):  # файл с другого ПК или испорчен — подключиться придётся заново
            log.warning("Не удалось прочитать подключение к группе — подключите ПК заново")

    def get(self) -> dict:
        return self._data

    @property
    def linked(self) -> bool:
        return bool(self._data)

    def save(self, data: dict) -> None:
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_bytes(base64.b64encode(protect(json.dumps(data, ensure_ascii=False).encode())))
            os.replace(tmp, self._path)
            self._data = data

    def clear(self) -> None:
        with self._lock:
            self._data = {}
            self._path.unlink(missing_ok=True)
