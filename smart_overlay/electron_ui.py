"""Окна ответов на Electron (проба).

Python запускает процесс Electron из папки `electron/` рядом с пакетом и управляет его окнами через
локальное TCP-соединение: строки JSON в обе стороны. Окно ответа на стороне Python — объект ElectronAnswer
с тем же набором сигналов и методов, что у overlay.AnswerWindow, поэтому app.py работает с обоими одинаково.

Electron запускается заранее и держит наготове скрытое окно, так что новое окно ответа появляется сразу.
Если Electron не установлен или упал, app.py возвращается к окнам на Qt.
"""

import json
import logging
import os
import secrets
import socket
import subprocess
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, Signal
from PySide6.QtGui import QGuiApplication

log = logging.getLogger(__name__)

ELECTRON_DIR = Path(__file__).resolve().parent.parent / "electron"
ELECTRON_EXE = ELECTRON_DIR / "node_modules" / "electron" / "dist" / "electron.exe"
CONNECT_TIMEOUT_S = 20
STRING_KEYS = ("waiting", "timing_first", "timing_done", "stopped", "stop", "copy", "copy_menu", "select_all", "close")


def available() -> bool:
    return ELECTRON_EXE.is_file()


def to_physical(x: int, y: int) -> tuple[int, int]:
    """Координаты Qt → физические пиксели экрана.

    У Qt левый верхний угол каждого монитора — в физических пикселях, а внутри монитора всё делится на его
    масштаб. У Chromium логические координаты устроены иначе, поэтому с Electron обмениваемся физическими.
    """
    screen = QGuiApplication.screenAt(QPoint(x, y)) or QGuiApplication.primaryScreen()
    origin, ratio = screen.geometry().topLeft(), screen.devicePixelRatio()
    return round(origin.x() + (x - origin.x()) * ratio), round(origin.y() + (y - origin.y()) * ratio)


def from_physical(x: int, y: int) -> tuple[int, int]:
    """Физические пиксели → координаты Qt (обратное к to_physical)."""
    for screen in QGuiApplication.screens():
        origin, ratio = screen.geometry().topLeft(), screen.devicePixelRatio()
        size = screen.geometry().size()
        if origin.x() <= x < origin.x() + size.width() * ratio and origin.y() <= y < origin.y() + size.height() * ratio:
            return round(origin.x() + (x - origin.x()) / ratio), round(origin.y() + (y - origin.y()) / ratio)
    return x, y


def style_of(style_cfg: dict) -> dict:
    return {key: style_cfg[key] for key in ("font_size", "opacity", "exclude_from_capture")}


class ElectronHost(QObject):
    """Процесс Electron и соединение с ним. Сообщения из Electron приходят сигналом в поток GUI."""

    received = Signal(dict)
    died = Signal()

    def __init__(self):
        super().__init__()
        self._process: subprocess.Popen | None = None
        self._server: socket.socket | None = None
        self._conn: socket.socket | None = None
        self._token = secrets.token_hex(16)
        self._lock = threading.Lock()
        self._pending: list[bytes] = []  # команды, отправленные до того, как Electron подключился
        self._alive = False
        self._stopping = False
        self._answers: dict[int, "ElectronAnswer"] = {}
        self.received.connect(self._dispatch)

    @property
    def alive(self) -> bool:
        return self._alive

    def start(self) -> bool:
        if self._alive:
            return True
        if not available():
            log.warning("Electron не установлен (%s) — окна ответов остаются на Qt", ELECTRON_EXE)
            return False
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._server.bind(("127.0.0.1", 0))
        self._server.listen(1)
        port = self._server.getsockname()[1]
        env = dict(os.environ)
        env.pop("ELECTRON_RUN_AS_NODE", None)  # иначе electron.exe запустится как обычный Node
        try:
            self._process = subprocess.Popen(
                [str(ELECTRON_EXE), str(ELECTRON_DIR), f"--port={port}", f"--token={self._token}"],
                cwd=ELECTRON_DIR, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError:
            log.exception("Не удалось запустить Electron")
            self._server.close()
            return False
        self._alive = True
        self._stopping = False
        threading.Thread(target=self._serve, name="electron", daemon=True).start()
        log.info("Electron запущен (pid %s)", self._process.pid)
        return True

    def _serve(self) -> None:
        try:
            self._server.settimeout(CONNECT_TIMEOUT_S)
            conn, _ = self._server.accept()
            conn.settimeout(None)
            reader = conn.makefile("r", encoding="utf-8")
            hello = json.loads(reader.readline() or "{}")
            if hello.get("type") != "hello" or not secrets.compare_digest(str(hello.get("token")), self._token):
                raise ConnectionError("чужое подключение")
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._lock:
                self._conn = conn
                for data in self._pending:
                    conn.sendall(data)
                self._pending.clear()
            for line in reader:
                if line.strip():
                    self.received.emit(json.loads(line))
        except Exception as e:
            if not self._stopping:
                log.warning("Связь с Electron потеряна: %s", e)
        finally:
            self._server.close()
            with self._lock:
                self._conn = None
            was_alive, self._alive = self._alive, False
            if was_alive and not self._stopping:
                self.died.emit()

    def send(self, message: dict) -> None:
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            if self._conn is None:
                self._pending.append(data)
                return
            try:
                self._conn.sendall(data)
            except OSError as e:
                log.warning("Electron не принял команду: %s", e)

    def stop(self) -> None:
        self._stopping = True
        if self._alive:
            self.send({"type": "quit"})
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        if self._process is not None:
            try:
                self._process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self._alive = False

    # ---------- окна ----------

    def open_answer(self, answer_id: int, **fields) -> "ElectronAnswer":
        window = ElectronAnswer(self, answer_id, fields)
        self._answers[answer_id] = window
        return window

    def forget(self, answer_id: int) -> None:
        self._answers.pop(answer_id, None)

    def _dispatch(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "log":
            log.info("Electron: %s", message.get("text"))
            return
        if kind == "ready":
            log.info("Electron готов")
            return
        window = self._answers.get(message.get("id"))
        if window is not None:
            window.handle(message)


class ElectronAnswer(QObject):
    """Окно ответа в Electron — с теми же сигналами и методами, что у overlay.AnswerWindow."""

    closed = Signal(int)
    stop_requested = Signal(int)
    reask_requested = Signal(int, str)
    moved = Signal(int, int)
    resized = Signal(int, int, int, int)

    def __init__(self, host: ElectronHost, answer_id: int, fields: dict):
        super().__init__()
        self._host = host
        self.answer_id = answer_id
        self._fields = fields  # question, meta, other, style, max_ratio, strings
        self._place = (0, 0, 520, 0)
        self._closed = False

    def place(self, x: int, y: int, width: int, height: int) -> None:
        self._place = (x, y, width, height)

    def show(self) -> None:
        x, y, width, height = self._place
        x, y = to_physical(x, y)
        other = self._fields.get("other")
        self._host.send({
            "type": "open", "id": self.answer_id, "question": self._fields["question"], "meta": self._fields["meta"],
            "reask": other[1] if other else None, "strings": self._fields["strings"], "style": self._fields["style"],
            "x": x, "y": y, "width": width, "height": height, "maxRatio": self._fields["max_ratio"],
        })

    def append(self, chunk: str) -> None:
        self._send("append", text=chunk)

    def finish(self, usage: str = "") -> None:
        self._send("finish", usage=usage)

    def fail(self, error: str) -> None:
        self._send("fail", error=error)

    def scroll(self, direction: int) -> None:
        self._send("scroll", direction=direction)

    def apply_style(self, style_cfg: dict) -> None:
        self._send("style", style=style_of(style_cfg))

    def close(self) -> None:
        self._send("close")
        self._on_closed()

    def hide(self) -> None:
        self._send("close")

    def _send(self, kind: str, **fields) -> None:
        if not self._closed:
            self._host.send({"type": kind, "id": self.answer_id, **fields})

    def _on_closed(self) -> None:
        if not self._closed:
            self._closed = True
            self._host.forget(self.answer_id)
            self.closed.emit(self.answer_id)

    def handle(self, message: dict) -> None:
        kind = message["type"]
        if kind == "closed":
            self._on_closed()
        elif kind == "stop":
            self.stop_requested.emit(self.answer_id)
        elif kind == "reask":
            other = self._fields.get("other")
            if other:
                self.reask_requested.emit(self.answer_id, other[0])
        elif kind == "moved":
            self.moved.emit(*from_physical(message["x"], message["y"]))
        elif kind == "resized":
            self.resized.emit(*from_physical(message["x"], message["y"]), message["width"], message["height"])
