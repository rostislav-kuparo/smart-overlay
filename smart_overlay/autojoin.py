"""Уроки по расписанию: зайти на встречу Teams, записать конспект, выйти.

Таймер на потоке GUI решает, когда пора; нажатия в Teams (это секунды PowerShell) идут в фоновом потоке.
Записью конспекта управляет Controller по сигналам.
"""

import logging
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta

from PySide6.QtCore import QObject, QTimer, Signal

from . import lecture, schedule, teams_ui
from .i18n import msg
from .system import open_path

log = logging.getLogger(__name__)

TICK_MS = 15_000
JOIN_TIMEOUT_S = 60  # не нашли кнопок за это время — просим зайти самим
SILENCE_S = 180  # после конца урока: столько тишины — и выходим
MISSING_TICKS = 2  # окно встречи пропало на столько проверок подряд — встреча закончилась


class LessonAutomation(QObject):
    start_recording = Signal(str, str)  # название урока, id пресета
    stop_recording = Signal(str)  # почему: meeting_ended | schedule (как в событии stop журнала)
    notify = Signal(str, str)  # заголовок, текст

    def __init__(self, get_config: Callable[[], dict], last_speech: Callable[[], float]):
        super().__init__()
        self._get_config = get_config
        self._last_speech = last_speech
        self._handled: set[str] = set()
        self._current: schedule.Occurrence | None = None
        self._seen_meeting = False
        self._missing = 0
        self._busy = threading.Event()  # в Teams сейчас что-то нажимается
        self._timer = QTimer(self, interval=TICK_MS)
        self._timer.timeout.connect(self.tick)
        self._timer.start()
        QTimer.singleShot(3000, self.tick)  # запустили к уроку — не ждать первого срабатывания

    @property
    def current(self) -> schedule.Occurrence | None:
        return self._current

    def stop(self) -> None:
        self._timer.stop()

    def tick(self, now: datetime | None = None) -> None:
        cfg = self._get_config()["schedule"]
        now = now or datetime.now()
        if self._current is not None:
            self._follow(cfg, now)
            return
        if not cfg["enabled"]:
            return
        lessons = schedule.parse(cfg["lessons"])
        for occurrence in schedule.due(lessons, now, timedelta(minutes=cfg["join_before_min"])):
            if occurrence.key in self._handled:
                continue
            self._handled.add(occurrence.key)
            self._begin(occurrence, cfg)
            break

    # ---------- вход ----------

    def _begin(self, occurrence: schedule.Occurrence, cfg: dict) -> None:
        log.info("Урок по расписанию: %s, %s–%s", occurrence.lesson.name, occurrence.start, occurrence.end)
        self._current = occurrence
        self._seen_meeting = False
        self._missing = 0
        if cfg["record"]:
            self.start_recording.emit(occurrence.lesson.name, occurrence.lesson.preset)
        self._busy.set()
        threading.Thread(target=self._join, args=(occurrence,), name="teams-join", daemon=True).start()

    def _join(self, occurrence: schedule.Occurrence) -> None:
        name = occurrence.lesson.name or msg("lecture.default_title")
        try:
            hwnd, minimized = lecture.find_meeting_window()
            if hwnd or minimized:
                log.info("Встреча Teams уже открыта — заходить не нужно")
                return
            if not occurrence.lesson.link:
                self.notify.emit(name, msg("schedule.no_link"))
                return
            open_path(schedule.meeting_uri(occurrence.lesson.link))
            if sys.platform == "darwin":  # нажимать кнопки в Teams программа умеет только на Windows (teams_ui.py)
                self.notify.emit(name, msg("schedule.join_yourself"))
                return
            if not self._press_join():
                self.notify.emit(name, msg("schedule.join_failed"))
                return
            time.sleep(6)  # после входа — ещё раз проверить, что микрофон выключен
            for control in teams_ui.switches_to_press(teams_ui.scan()):
                teams_ui.press(control)
                log.info("Teams: после входа нажато «%s»", control.name)
            self.notify.emit(name, msg("schedule.joined"))
        except Exception as e:
            log.exception("Не удалось зайти на урок")
            self.notify.emit(name, msg("schedule.join_error", error=e))
        finally:
            self._busy.clear()

    def _press_join(self) -> bool:
        deadline = time.monotonic() + JOIN_TIMEOUT_S
        while time.monotonic() < deadline:
            time.sleep(2)
            controls = teams_ui.scan()
            switches = teams_ui.switches_to_press(controls)
            for control in switches:  # сначала микрофон и камера, потом снова смотрим на экран
                teams_ui.press(control)
                log.info("Teams: нажато «%s»", control.name)
            if switches:
                continue
            button = teams_ui.join_button(controls)
            if button is not None and teams_ui.press(button):
                log.info("Teams: нажато «%s»", button.name)
                return True
            if teams_ui.leave_button(controls) is not None:  # уже внутри (например, вошли сами)
                return True
        return False

    # ---------- урок идёт ----------

    def _follow(self, cfg: dict, now: datetime) -> None:
        occurrence = self._current
        if self._busy.is_set():
            return
        hwnd, minimized = lecture.find_meeting_window()
        present = bool(hwnd) or minimized
        if present:
            self._seen_meeting = True
            self._missing = 0
        elif self._seen_meeting:
            self._missing += 1
            if self._missing >= MISSING_TICKS:
                log.info("Окно встречи закрылось — урок закончен")
                self._finish("meeting_ended")
                return
        if now < occurrence.end:
            return
        silent = time.monotonic() - self._last_speech() >= SILENCE_S
        overtime = now >= occurrence.end + timedelta(minutes=cfg["leave_after_min"])
        if not present:
            self._finish()
        elif silent or overtime:
            if cfg.get("leave"):  # на Mac этой настройки нет
                self._busy.set()
                threading.Thread(target=self._leave, name="teams-leave", daemon=True).start()
            self._finish()

    def _leave(self) -> None:
        try:
            button = teams_ui.leave_button(teams_ui.scan())
            if button is not None and teams_ui.press(button):
                log.info("Teams: нажато «%s»", button.name)
            else:
                log.warning("Кнопка выхода из встречи не найдена")
        except Exception:
            log.exception("Не удалось выйти из встречи")
        finally:
            self._busy.clear()

    def _finish(self, reason: str = "schedule") -> None:
        self._current = None
        self.stop_recording.emit(reason)
