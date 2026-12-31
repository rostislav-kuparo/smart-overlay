"""Окна программы на Electron: панель инструментов, окна ответов, настройки и история, трей, «письмо на стекле».

Python запускает процесс Electron из папки `electron/` рядом с пакетом и управляет его окнами через
локальное TCP-соединение: строки JSON в обе стороны. На стороне Python у каждого окна — объект с сигналами
и методами: ElectronAnswer (окно ответа), ElectronStatus (панель инструментов), ElectronSubject (выбор предмета
записи), ElectronCard (карточки «записать пару?» и «слайды не сохраняются»), ElectronTray, ElectronGlass.
Без Electron программа не запускается — install.bat ставит его через Node.js.
"""

import json
import logging
import os
import secrets
import socket
import subprocess
import threading
import time
from pathlib import Path

from datetime import datetime

from PySide6.QtCore import QObject, QPoint, QRect, QTimer, Signal
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QMenu

log = logging.getLogger(__name__)

ELECTRON_DIR = Path(__file__).resolve().parent.parent / "electron"
# У установленной программы Electron — отдельная часть, общая для версий (release/run.py); из папки с git — node_modules
ELECTRON_EXE = Path(os.environ.get("SMART_OVERLAY_ELECTRON")
                    or ELECTRON_DIR / "node_modules" / "electron" / "dist" / "electron.exe")
CONNECT_TIMEOUT_S = 20
ANSWER_MESSAGES = {"closed", "reask", "moved", "resized"}
STRING_KEYS = ("waiting", "timing_first", "timing_done", "stopped", "copy", "copy_menu", "select_all", "close")


ANSWER_COLORS = 7  # столько градиентов у окон ответов (answer.css: body[data-color])


def free_color(used: list[int], last: int) -> int:
    """Градиент нового окна: следующий по кругу, которого нет у открытых окон."""
    order = [(last + step) % ANSWER_COLORS for step in range(1, ANSWER_COLORS + 1)]
    return min(order, key=used.count)  # min берёт первый из одинаковых; все заняты — самый редкий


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
    return {key: style_cfg[key] for key in ("font_size", "opacity", "exclude_from_capture", "translucent")}


class ElectronHost(QObject):
    """Процесс Electron и соединение с ним. Сообщения из Electron приходят сигналом в поток GUI."""

    received = Signal(dict)
    event = Signal(dict)  # всё, что не относится к окнам ответов: панель, трей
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

    def allow_foreground(self) -> None:
        """Разрешает окну Electron забрать фокус (окно вопроса): право на это есть у того, кто получил горячую клавишу."""
        if self._process is not None and os.name == "nt":
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(self._process.pid)

    @property
    def alive(self) -> bool:
        return self._alive

    @property
    def connected(self) -> bool:
        """Electron не только запущен, но и ответил."""
        return self._alive and self._conn is not None

    def start(self) -> bool:
        if self._alive:
            return True
        if not available():
            log.error("Electron не установлен (%s) — запустите install.bat", ELECTRON_EXE)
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
        self._pending.clear()  # команды для прошлого процесса новому не нужны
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
        if kind in ANSWER_MESSAGES:
            window = self._answers.get(message.get("id"))
            if window is not None:
                window.handle(message)
        else:
            self.event.emit(message)


class ElectronAnswer(QObject):
    """Окно ответа в Electron."""

    closed = Signal(int)
    reask_requested = Signal(int, str)
    moved = Signal(int, int)
    resized = Signal(int, int, int, int)

    def __init__(self, host: ElectronHost, answer_id: int, fields: dict):
        super().__init__()
        self._host = host
        self.answer_id = answer_id
        # question, meta, other, style, max_ratio, strings, color, service (кто отвечает; "" — готовый ответ из банка)
        self._fields = fields
        self._place = (0, 0, 520, 0)
        self._closed = False
        self._parts: list[str] = []
        self._ending: tuple[str, str] | None = None  # ("finish", расход) или ("fail", ошибка); None — ещё пишется
        self._interrupted = False  # окно вернули, а ответ в нём оборван закрытием

    @property
    def color(self) -> int:
        return self._fields.get("color", 0)

    def snapshot(self) -> dict:
        """Всё, чтобы вернуть закрытое окно. finished=False — закрыли, пока ответ писался: генерация остановлена."""
        return {"id": self.answer_id, "fields": self._fields, "place": self._place, "text": "".join(self._parts),
                "ending": self._ending, "finished": self._ending is not None and not self._interrupted}

    def restore(self, saved: dict) -> None:
        """Показывает сохранённый ответ целиком, без ожидания."""
        self._parts, self._ending = [saved["text"]], saved["ending"] or ("finish", "")
        self._interrupted = not saved["finished"]
        self.show(restored=True)
        if saved["text"]:
            self._send("append", text=saved["text"])
        kind, detail = self._ending
        if kind == "fail":
            self._send("fail", error=detail)
        else:
            self._send("finish", usage=detail, stopped=self._interrupted)

    def place(self, x: int, y: int, width: int, height: int) -> None:
        self._place = (x, y, width, height)

    def show(self, restored: bool = False) -> None:
        x, y, width, height = self._place
        x, y = to_physical(x, y)
        other = self._fields.get("other")
        self._host.send({
            "type": "open", "id": self.answer_id, "question": self._fields["question"], "meta": self._fields["meta"],
            "reask": other[1] if other else None, "reaskProvider": other[0] if other else "",
            "provider": self._fields.get("service", ""), "color": self.color, "restored": restored, "strings": self._fields["strings"], "style": self._fields["style"],
            "x": x, "y": y, "width": width, "height": height, "maxRatio": self._fields["max_ratio"],
        })

    def append(self, chunk: str) -> None:
        self._parts.append(chunk)
        self._send("append", text=chunk)

    def finish(self, usage: str = "") -> None:
        self._ending = ("finish", usage)
        self._send("finish", usage=usage)

    def fail(self, error: str) -> None:
        self._ending = ("fail", error)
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
        elif kind == "reask":
            other = self._fields.get("other")
            if other:
                self.reask_requested.emit(self.answer_id, other[0])
        elif kind == "moved":
            x, y = from_physical(message["x"], message["y"])
            self._place = (x, y, *self._place[2:])
            self.moved.emit(x, y)
        elif kind == "resized":
            self._place = (*from_physical(message["x"], message["y"]), message["width"], message["height"])
            self.resized.emit(*self._place)


class ElectronStatus(QObject):
    """Панель инструментов в Electron.

    Состояние целиком уходит в Electron при каждом изменении (не чаще раза за цикл событий Qt).
    """

    pause_clicked = Signal()
    context_clicked = Signal()
    settings_clicked = Signal()
    ask_clicked = Signal()
    chat_clicked = Signal()
    glass_clicked = Signal()
    history_clicked = Signal()
    provider_clicked = Signal()
    preset_clicked = Signal()
    lecture_clicked = Signal()
    answers_clicked = Signal()
    subject_clicked = Signal()
    reopen_clicked = Signal()
    draft_clicked = Signal()  # промежуточный конспект — в бот
    collapse_clicked = Signal()
    ask_picked = Signal(str)  # предложение из списка «На что ответить?»: номер в списке, "" — решить самой программе
    ask_closed = Signal()  # список закрыли, ничего не выбрав
    picked = Signal(str, str)  # выбор в списке под тегом: ("preset" | "provider", значение)
    moved = Signal(int, int)
    resized = Signal(int, int)  # ширина панели и высота распознанной речи, как их растянули; 0 — обычные

    ACTIONS = {"pause": "pause_clicked", "context": "context_clicked", "settings": "settings_clicked",
               "ask": "ask_clicked", "chat": "chat_clicked", "glass": "glass_clicked", "history": "history_clicked",
               "provider": "provider_clicked", "preset": "preset_clicked",
               "lecture": "lecture_clicked", "answers": "answers_clicked",
               "subject": "subject_clicked", "reopen": "reopen_clicked", "collapse": "collapse_clicked",
               "draft": "draft_clicked"}

    def __init__(self, host: ElectronHost, cfg: dict, strings: dict):
        super().__init__()
        self._host = host
        self._cfg = cfg
        self._state = {"text": "", "kind": "busy", "provider": "", "preset": "", "listening": True, "context": True,
                       "glass_enabled": False, "glass_active": False, "glass_busy": False, "move_mode": False,
                       "hint": "", "lecture": False, "lecture_text": "", "lecture_info": "", "subject": "", "subject_confirmed": False,
                       "lecture_answers": False, "can_draft": False, "answers": True, "closed_answers": 0, "menus": {}, "strings": strings}
        self._geometry = QRect(0, 0, 0, 0)
        self._flush = QTimer(self, singleShot=True, interval=0)
        self._flush.timeout.connect(self._send)
        host.event.connect(self._on_event)

    # ---------- состояние панели ----------

    def apply_config(self, cfg: dict) -> None:
        self._cfg = cfg
        self._changed()

    def set_move_mode(self, enabled: bool, hint: str) -> None:
        self._update(move_mode=enabled, hint=hint)

    def set_listening(self, listening: bool) -> None:
        self._update(listening=listening)

    def set_answers(self, enabled: bool) -> None:
        """Отвечает ли программа на вопросы сама прямо сейчас (с учётом записи конспекта)."""
        if self._state["answers"] != enabled:
            self._update(answers=enabled)

    def set_closed_answers(self, count: int) -> None:
        """Сколько закрытых окон ответов можно вернуть."""
        if self._state["closed_answers"] != count:
            self._update(closed_answers=count)

    def open_ask(self, items: list[dict], strings: dict) -> None:
        """Список «На что ответить?» под панелью: [{"text", "time", "question", "answered"}], новые сверху. Фокус не
        забирает: в Teams могут печатать."""
        self._host.send({"type": "ask", "action": "open", "items": items, "strings": strings})

    def close_ask(self) -> None:
        self._host.send({"type": "ask", "action": "close"})

    def set_context(self, enabled: bool) -> None:
        self._update(context=enabled)

    def set_status(self, text: str, kind: str) -> None:
        self._update(text=text, kind=kind)

    def set_provider(self, name: str) -> None:
        self._update(provider=name)

    def set_preset(self, name: str) -> None:
        self._update(preset=name)

    def set_glass(self, enabled: bool, active: bool, busy: bool) -> None:
        self._update(glass_enabled=enabled, glass_active=active, glass_busy=busy)

    def set_menus(self, menus: dict) -> None:
        """Списки под тегами: {"preset": [{"value", "label", "checked"}], "provider": [...]}."""
        self._update(menus=menus)

    def set_lecture(self, active: bool, text: str, info: str, answers: bool = False, can_draft: bool = False) -> None:
        """Запись конспекта: индикатор красный, а если при этом работают автоответы — фиолетовый."""
        self._update(lecture=active, lecture_text=text, lecture_info=info, lecture_answers=active and answers,
                     can_draft=can_draft)

    def set_subject(self, name: str, confirmed: bool) -> None:
        """Предмет идущей записи — строка под панелью; не подтверждён — она просит выбрать."""
        self._update(subject=name, subject_confirmed=confirmed)

    def set_strings(self, strings: dict) -> None:
        self._update(strings=strings)

    def set_transcript(self, text: str) -> None:
        self._host.send({"type": "transcript", "text": text, "time": datetime.now().strftime("%H:%M")})

    def set_live(self, serial: int, sure: str, maybe: str) -> None:
        """Фраза, которую ещё говорят; обе строки пусты — убрать её."""
        self._host.send({"type": "live", "id": serial, "sure": sure, "maybe": maybe})

    def show(self) -> None:
        self.setVisible(True)

    def hide(self) -> None:
        self.setVisible(False)

    def setVisible(self, visible: bool) -> None:  # noqa: N802 — как у QWidget
        self._host.send({"type": "status_visible", "visible": visible})

    def frameGeometry(self) -> QRect:  # noqa: N802 — как у QWidget
        return QRect(self._geometry)

    def resend(self) -> None:
        """Electron перезапустился — отправить ему всё заново."""
        self._send()

    # ---------- внутреннее ----------

    def _update(self, **fields) -> None:
        self._state.update(fields)
        self._changed()

    def _changed(self) -> None:
        if not self._flush.isActive():
            self._flush.start()

    def _send(self) -> None:
        cfg = self._cfg
        x, y = to_physical(cfg["x"], cfg["y"])
        state = dict(self._state, click_through=cfg["click_through"], collapsed=cfg["collapsed"], style=style_of(cfg),
                     place={"position": cfg["position"], "x": x, "y": y, "margin": cfg["margin"]},
                     size={"width": cfg["bar_width"], "height": cfg["drawer_height"]})
        self._host.send({"type": "status", "state": state})

    def _on_event(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "status_action" and message.get("action") == "pick":
            self.picked.emit(str(message.get("kind", "")), str(message.get("value", "")))
        elif kind == "status_action" and message.get("action") == "ask_pick":
            self.ask_picked.emit(str(message.get("value", "")))
        elif kind == "status_action" and message.get("action") == "ask_closed":
            self.ask_closed.emit()
        elif kind == "status_action" and message.get("action") in self.ACTIONS:
            getattr(self, self.ACTIONS[message["action"]]).emit()
        elif kind == "status_moved":
            self.moved.emit(*from_physical(message["x"], message["y"]))
        elif kind == "status_resized":
            self.resized.emit(int(message["width"]), int(message["height"]))
        elif kind == "status_bounds":
            left, top = from_physical(message["x"], message["y"])
            right, bottom = from_physical(message["x"] + message["width"] - 1, message["y"] + message["height"] - 1)
            self._geometry = QRect(QPoint(left, top), QPoint(right, bottom))


class ElectronSubject(QObject):
    """Окно «какой предмет записываем?» в Electron. Фокус не забирает: урок уже идёт, в Teams могут печатать.

    Отвечает на ту запись, для которой его открыли: recording — её id, запоздалый клик не уйдёт следующей записи.
    """

    picked = Signal(str, str)  # id записи, id пресета ("" — без предмета)
    dismissed = Signal(str)  # закрыли, не выбрав

    def __init__(self, host: ElectronHost):
        super().__init__()
        self._host = host
        self._message: dict | None = None
        host.event.connect(self._on_event)

    @property
    def recording(self) -> str:
        """Для какой записи открыто окно; "" — закрыто."""
        return self._message["recording"] if self._message else ""

    def open(self, recording: str, items: list[dict], suggested: str, reason: str, countdown_s: int, strings: dict,
             style_cfg: dict) -> None:
        """items: [{"value": id пресета, "label", "group"}]; countdown_s — через сколько предложенный предмет выберется
        сам (0 — не выберется): решает программа, окно только показывает отсчёт."""
        self._message = {"type": "subject", "action": "open", "recording": recording, "items": items,
                         "suggested": suggested, "reason": reason, "strings": strings,
                         "until": int((time.time() + countdown_s) * 1000) if countdown_s else 0,
                         "style": style_of(style_cfg)}
        self._host.send(self._message)

    def close(self) -> None:
        if self._message is not None:
            self._message = None
            self._host.send({"type": "subject", "action": "close"})

    def resend(self) -> None:
        if self._message is not None:
            self._host.send(self._message)

    def _on_event(self, message: dict) -> None:
        if message.get("type") != "subject_action" or message.get("recording") != self.recording or not self._message:
            return
        recording = self.recording
        value = str(message.get("value", ""))
        if message.get("action") == "dismiss":
            self.close()
            self.dismissed.emit(recording)
        elif message.get("action") == "pick" and (not value or any(i["value"] == value for i in self._message["items"])):
            self.close()
            self.picked.emit(recording, value)


class ElectronCard(QObject):
    """Карточка с кнопками: name="offer", "share" и "update" — по центру экрана, "notice" и "mismatch" — сверху. Фокус не забирает."""

    clicked = Signal(str)  # value нажатой кнопки
    dismissed = Signal()  # закрыли крестиком

    def __init__(self, host: ElectronHost, name: str):
        super().__init__()
        self._host, self._name = host, name
        self._message: dict | None = None
        host.event.connect(self._on_event)

    @property
    def opened(self) -> bool:
        return self._message is not None

    def open(self, title: str, text: str, buttons: list[dict], close: str, style_cfg: dict, items: list[dict] = (),
             at: tuple[int, int] | None = None) -> None:
        """buttons: [{"value", "label", "primary"}]; items: [{"value", "label", "note", "suggested"}]; at — точка на
        нужном мониторе, физические пиксели."""
        self._message = {"type": "card", "action": "open", "name": self._name, "title": title, "text": text,
                         "buttons": buttons, "items": list(items), "close": close, "at": at,
                         "style": style_of(style_cfg)}
        self._host.send(self._message)

    def close(self) -> None:
        if self._message is not None:
            self._message = None
            self._host.send({"type": "card", "action": "close", "name": self._name})

    def resend(self) -> None:
        if self._message is not None:
            self._host.send(self._message)

    def _on_event(self, message: dict) -> None:
        if message.get("type") != "card_action" or message.get("name") != self._name or self._message is None:
            return
        value = message.get("value")
        if value is not None and all(entry["value"] != value for entry in
                                     [*self._message["buttons"], *self._message["items"]]):
            return
        self.close()
        if value is None:
            self.dismissed.emit()
        else:
            self.clicked.emit(value)


class ElectronGlass:
    """Окно меток «письма на стекле» в Electron."""

    STATUS_HIDE_MS = 4000

    def __init__(self, host: ElectronHost, scanning_text: str, capturable: bool = False):
        self._host = host
        self._scanning_text = scanning_text
        self._capturable = capturable
        self._has_marks = False

    @property
    def has_marks(self) -> bool:
        return self._has_marks

    def show_scanning(self, monitor) -> None:
        self._has_marks = False
        self._show("scanning", monitor, [], {"text": self._scanning_text, "kind": "busy"})

    def show_marks(self, monitor, marks: list, note: str) -> None:
        self._has_marks = bool(marks)
        status = {"text": note, "kind": "ok" if marks else "idle", "hideAfter": self.STATUS_HIDE_MS}
        self._show("marks", monitor, marks, status)

    def show_error(self, monitor, text: str) -> None:
        self._has_marks = False
        self._show("error", monitor, [], {"text": text, "kind": "error", "hideAfter": self.STATUS_HIDE_MS})

    def clear(self) -> None:
        self._has_marks = False
        self._host.send({"type": "glass", "action": "clear"})

    def _show(self, action: str, monitor, marks: list, status: dict) -> None:
        self._host.send({
            "type": "glass", "action": action, "capturable": self._capturable, "status": status,
            "monitor": {"left": monitor.left, "top": monitor.top, "width": monitor.width, "height": monitor.height},
            "marks": [{"kind": m.kind, "answer": m.answer, "box": list(m.box), "dot": list(m.dot),
                       "text_at": list(m.text_at), "color": m.color, "outline": m.outline} for m in marks],
        })


def serialize_menu(menu: QMenu, actions: list[QAction]) -> list[dict]:
    """Меню Qt → пункты для меню трея в Electron. Действия складываются в actions: номер пункта — индекс в списке."""
    items: list[dict] = []
    for action in menu.actions():
        if action.isSeparator():
            items.append({"type": "separator"})
        elif action.menu() is not None:
            items.append({"label": action.text(), "submenu": serialize_menu(action.menu(), actions)})
        else:
            actions.append(action)
            item = {"id": len(actions) - 1, "label": action.text(), "enabled": action.isEnabled()}
            if action.isCheckable():
                exclusive = action.actionGroup() is not None and action.actionGroup().isExclusive()
                item.update(type="radio" if exclusive else "checkbox", checked=action.isChecked())
            items.append(item)
    return items


class ElectronTray(QObject):
    """Значок в трее через Electron — с методами QSystemTrayIcon, которыми пользуется app.py."""

    double_clicked = Signal()

    def __init__(self, host: ElectronHost, icon: Path):
        super().__init__()
        self._host = host
        self._icon = str(icon)
        self._tooltip = "Smart Overlay"
        self._items: list[dict] = []
        self._actions: list[QAction] = []
        self._menu: QMenu | None = None
        host.event.connect(self._on_event)

    def setContextMenu(self, menu: QMenu) -> None:  # noqa: N802 — как у QSystemTrayIcon
        self._menu = menu  # действия живут, пока живёт меню
        self._actions = []
        self._items = serialize_menu(menu, self._actions)
        self._send()

    def setToolTip(self, text: str) -> None:  # noqa: N802
        if text != self._tooltip:
            self._tooltip = text
            self._host.send({"type": "tray", "icon": self._icon, "tooltip": text})

    def show(self) -> None:
        self._send()

    def showMessage(self, title: str, text: str) -> None:  # noqa: N802 — всплывающее уведомление Windows
        self._host.send({"type": "tray", "icon": self._icon, "balloon": {"title": title, "content": text}})

    def hide(self) -> None:
        pass  # значок исчезает вместе с процессом Electron

    def resend(self) -> None:
        self._send()

    def _send(self) -> None:
        self._host.send({"type": "tray", "icon": self._icon, "tooltip": self._tooltip, "items": self._items})

    def _on_event(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "tray_click":
            index = message.get("id")
            if isinstance(index, int) and 0 <= index < len(self._actions):
                self._actions[index].trigger()
        elif kind == "tray_double_click":
            self.double_clicked.emit()
