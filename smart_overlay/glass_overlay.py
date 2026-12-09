"""«Письмо на стекле» на экране: прозрачное окно во весь монитор поверх всего, клики проходят насквозь,
на скриншоты не попадает. Рисует точку и короткий ответ у каждого задания, найденного glass.py.

GlassController — всё управление: снимок и запрос к модели в отдельном потоке, показать / убрать / пересканировать,
Esc на время показа меток.
"""

from __future__ import annotations

import ctypes
import logging
import os
import threading

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

from . import glass
from .hotkeys import HotkeyListener
from .i18n import msg
from .llm import PROVIDER_NAMES

log = logging.getLogger(__name__)

WDA_EXCLUDEFROMCAPTURE = 0x11
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT, WS_EX_LAYERED, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = 0x20, 0x80000, 0x80, 0x08000000
DOT_RADIUS = 4.0
OUTLINE_WIDTH = 2.2  # обводка букв: тоньше — буквы слипаются меньше, толще — лучше видно на пёстром фоне
TEXT_MIN_PT, TEXT_MAX_PT = 10.0, 20.0
STATUS_HIDE_MS = 4000
ESC_HOTKEY_ID = 100  # свои номера, чтобы не пересечься с основными горячими клавишами
# Для проверки точности: метки видны на скриншотах (обычно они от захвата скрыты)
CAPTURABLE = os.environ.get("SMART_OVERLAY_GLASS_CAPTURABLE") == "1"


def _screen_for(monitor: glass.Monitor):
    """Экран Qt для монитора mss. Левый верхний угол экрана Qt на Windows совпадает с физическим углом монитора,
    а размер — в логических пикселях (физические / масштаб)."""
    screens = QGuiApplication.screens()
    for screen in screens:
        g = screen.geometry()
        if (g.x(), g.y()) == (monitor.left, monitor.top):
            return screen
    return min(screens, key=lambda s: abs(s.geometry().x() - monitor.left) + abs(s.geometry().y() - monitor.top))


class GlassOverlay(QWidget):
    def __init__(self):
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._monitor: glass.Monitor | None = None
        self._ratio = 1.0
        self._marks: list[glass.Mark] = []
        self._status = ""
        self._status_kind = "busy"
        self._dots = 0
        self._spinner = QTimer(self, interval=350)
        self._spinner.timeout.connect(self._tick)
        self._status_hide = QTimer(self, singleShot=True, interval=STATUS_HIDE_MS)
        self._status_hide.timeout.connect(self._hide_status)

    @property
    def has_marks(self) -> bool:
        return bool(self._marks)

    # ---------- что показать ----------

    def show_scanning(self, monitor: glass.Monitor) -> None:
        self._marks = []
        self._set_status(msg("glass.scanning"), "busy")
        self._spinner.start()
        self._show_on(monitor)

    def show_marks(self, monitor: glass.Monitor, marks: list[glass.Mark], note: str) -> None:
        self._spinner.stop()
        self._marks = marks
        self._set_status(note, "ok" if marks else "idle", hide_after=True)
        self._show_on(monitor)

    def show_error(self, monitor: glass.Monitor, text: str) -> None:
        self._spinner.stop()
        self._marks = []
        self._set_status(text, "error", hide_after=True)
        self._show_on(monitor)

    def clear(self) -> None:
        self._spinner.stop()
        self._status_hide.stop()
        self._marks = []
        self._status = ""
        self.hide()

    # ---------- окно ----------

    def _show_on(self, monitor: glass.Monitor) -> None:
        if monitor != self._monitor or not self.isVisible():
            self._monitor = monitor
            screen = _screen_for(monitor)
            self._ratio = screen.devicePixelRatio() or 1.0
            self.setScreen(screen)
            # На пиксель ниже монитора: окно ровно во весь экран Windows считает полноэкранной программой
            # (прячет панель задач, включает «не беспокоить»)
            self.setGeometry(screen.geometry().adjusted(0, 0, 0, -1))
        self.show()
        self.raise_()
        self.update()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        user32 = ctypes.windll.user32
        hwnd = int(self.winId())
        # Метки не должны попадать на снимки — иначе при повторном сканировании модель увидела бы свои ответы
        user32.SetWindowDisplayAffinity(hwnd, 0 if CAPTURABLE else WDA_EXCLUDEFROMCAPTURE)
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                              style | WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)

    def _set_status(self, text: str, kind: str, hide_after: bool = False) -> None:
        self._status, self._status_kind = text, kind
        if hide_after and text:
            self._status_hide.start()
        else:
            self._status_hide.stop()

    def _hide_status(self) -> None:
        self._status = ""
        if not self._marks:
            self.hide()
        self.update()

    def _tick(self) -> None:
        self._dots = (self._dots + 1) % 4
        self.update()

    # ---------- рисование ----------

    def _local(self, x: float, y: float) -> QPointF:
        """Физические пиксели рабочего стола → логические пиксели внутри окна."""
        m = self._monitor
        return QPointF((x - m.left) / self._ratio, (y - m.top) / self._ratio)

    def paintEvent(self, event) -> None:
        if self._monitor is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        for mark in self._marks:
            self._paint_mark(painter, mark)
        if self._status:
            self._paint_status(painter)

    def _paint_mark(self, painter: QPainter, mark: glass.Mark) -> None:
        fill, outline = QColor(mark.color), QColor(mark.outline)
        dot = self._local(*mark.dot)
        line_height = (mark.box[3] - mark.box[1]) / self._ratio  # высота строки задания на экране, лог. пиксели
        font = QFont("Segoe UI")
        font.setWeight(QFont.Weight.DemiBold)
        font.setPointSizeF(min(TEXT_MAX_PT, max(TEXT_MIN_PT, line_height * 0.62)))
        metrics = QFontMetricsF(font)
        width = metrics.horizontalAdvance(mark.answer)
        x = self._local(*mark.text_at).x()
        if x + width > self.width():  # не влезает справа — пишем слева от точки
            x = dot.x() - DOT_RADIUS - 4 - width
        baseline = dot.y() + (metrics.ascent() - metrics.descent()) / 2

        painter.setPen(QPen(outline, 1.5))
        painter.setBrush(fill)
        painter.drawEllipse(dot, DOT_RADIUS, DOT_RADIUS)

        path = QPainterPath()
        path.addText(QPointF(x, baseline), font, mark.answer)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        stroke = min(OUTLINE_WIDTH, max(1.4, font.pointSizeF() * 0.15))  # у мелкого текста буквы иначе слипаются
        painter.strokePath(path, QPen(outline, stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                      Qt.PenJoinStyle.RoundJoin))
        painter.fillPath(path, fill)

    def _paint_status(self, painter: QPainter) -> None:
        text = self._status + ("." * self._dots if self._spinner.isActive() else "")
        font = QFont("Segoe UI", 10)
        metrics = QFontMetricsF(font)
        width = metrics.horizontalAdvance(self._status + "...") + 28
        rect = QRectF((self.width() - width) / 2, 10, width, metrics.height() + 12)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(18, 18, 22, 220))
        painter.drawRoundedRect(rect, rect.height() / 2, rect.height() / 2)
        color = {"busy": "#facc15", "ok": "#4ade80", "idle": "#d4d4dc", "error": "#f87171"}[self._status_kind]
        painter.setPen(QColor(color))
        painter.setFont(font)
        painter.drawText(rect.adjusted(14, 0, -14, 0), Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


class GlassController(QObject):
    """Режим «письмо на стекле»: hotkey → снимок → модель → метки; повторное нажатие или Esc убирает их."""

    _finished = Signal(int, object, object)  # (номер сканирования, monitor, ScanResult)
    _failed = Signal(int, object, str)
    changed = Signal()  # метки появились или исчезли — например, чтобы обновить галочку в трее
    _esc_pressed = Signal()  # из потока горячих клавиш в GUI-поток

    def __init__(self, get_config, usage_store=None, overlay=None):
        """overlay — окно меток; по умолчанию на Qt, в окнах на Electron — electron_ui.ElectronGlass."""
        super().__init__()
        self._get_config = get_config
        self._usage = usage_store
        self._overlay = overlay or GlassOverlay()
        self._generation = 0  # чей ответ ещё ждём: убрали или пересканировали — старый ответ выбрасываем
        self._busy = False
        self._esc: HotkeyListener | None = None
        self._finished.connect(self._on_finished)
        self._failed.connect(self._on_failed)
        self._esc_pressed.connect(self.clear)

    @property
    def busy(self) -> bool:
        """Идёт сканирование: снимок отправлен модели, ответа ещё нет."""
        return self._busy

    @property
    def active(self) -> bool:
        """Метки на экране или идёт сканирование."""
        return self._busy or self._overlay.has_marks

    def toggle(self) -> None:
        if self.active:
            self.clear()
        else:
            self.scan()

    def rescan(self) -> None:
        self.clear()
        self.scan()

    def clear(self) -> None:
        self._generation += 1
        self._busy = False
        self._overlay.clear()
        self._set_esc(False)
        self.changed.emit()

    def scan(self) -> None:
        cfg = self._get_config()
        if not cfg["glass"]["enabled"]:
            log.info("Письмо на стекле выключено в настройках")
            return
        self._generation += 1
        generation = self._generation
        try:
            monitor = glass.pick_monitor(glass.list_monitors(), cfg["glass"]["monitor"], glass.cursor_position())
        except Exception:
            log.exception("Не удалось определить монитор")
            return
        self._busy = True
        self._overlay.show_scanning(monitor)
        self._set_esc(True)
        self.changed.emit()
        threading.Thread(target=self._work, args=(generation, cfg, monitor), name="glass", daemon=True).start()

    def _work(self, generation: int, cfg: dict, monitor: glass.Monitor) -> None:
        spent = self._usage.today("claude") if self._usage is not None else 0.0
        provider = glass.choose_provider(cfg, spent)
        try:
            capture = glass.grab(monitor, cfg["glass"]["max_side"], provider)
            result = glass.ask(cfg, capture, provider, self._usage.add if self._usage is not None else None,
                               use_files=cfg["files"]["enabled"])
        except Exception as e:  # noqa: BLE001 — сеть, ключ, лимит: показываем коротко на экране
            log.exception("Письмо на стекле: ошибка")
            self._failed.emit(generation, monitor, str(e) or type(e).__name__)
            return
        self._finished.emit(generation, monitor, result)

    @Slot(int, object, object)
    def _on_finished(self, generation: int, monitor: glass.Monitor, result: glass.ScanResult) -> None:
        if generation != self._generation:
            return
        self._busy = False
        for mark in result.marks:
            log.info("Стекло: %s «%s» точка %s рамка %s", mark.kind, mark.answer, mark.dot, mark.box)
        name = PROVIDER_NAMES.get(result.provider, result.provider)
        if result.marks:
            note = msg("glass.found", n=len(result.marks), name=name, seconds=f"{result.seconds:.1f}")
            if result.cost_text:
                note += f" · {result.cost_text}"
        else:
            note = msg("glass.nothing", name=name)
            self._set_esc(False)
        self._overlay.show_marks(monitor, result.marks, note)
        self.changed.emit()

    @Slot(int, object, str)
    def _on_failed(self, generation: int, monitor: glass.Monitor, error: str) -> None:
        if generation != self._generation:
            return
        self._busy = False
        self._set_esc(False)
        self._overlay.show_error(monitor, msg("glass.error", error=error[:160]))
        self.changed.emit()

    def _set_esc(self, enabled: bool) -> None:
        """Esc убирает метки — но перехватываем его только пока они на экране, иначе он нужен другим программам."""
        enabled = enabled and self._get_config()["glass"]["esc_clears"]
        if enabled and self._esc is None:
            self._esc = HotkeyListener({"glass_clear": "esc"}, lambda name: self._esc_pressed.emit(),
                                       first_id=ESC_HOTKEY_ID)
            self._esc.start()
        elif not enabled and self._esc is not None:
            self._esc.stop()
            self._esc = None

    def shutdown(self) -> None:
        self.clear()
