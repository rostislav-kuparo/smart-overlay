"""Окна поверх всех окон: строка состояния и окна ответов.

Строка состояния (StatusOverlay) живёт всё время: состояние, пресет и последняя распознанная фраза.
Каждый ответ открывается в своём окне (AnswerWindow) и висит, пока его не закроют.

Окна не берут фокус сами. Их можно таскать мышью, растягивать за края и углы, колёсико прокручивает
ответ, Ctrl + колёсико меняет размер текста в окне ответа. Текст ответа выделяется мышью, поэтому окно ответа таскается за заголовок и поля, а фокус
получает, только когда в нём что-то выделили: иначе Ctrl+C уйдёт в другую программу. Строка состояния
может пропускать клики сквозь себя (настройка), окна ответов — нет: их нужно уметь закрыть.
"""

import ctypes
import html
import math
import time
from datetime import datetime

from PySide6.QtCore import QMimeData, QPoint, QRect, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QFontInfo, QFontMetricsF, QGuiApplication, QPainter, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import (
    QApplication, QFrame, QLabel, QLayout, QMenu, QTextBrowser, QToolButton, QVBoxLayout, QWidget,
)

from .i18n import msg
from .math_render import Formula, render_formula, replace_math

WDA_NONE = 0x0
WDA_EXCLUDEFROMCAPTURE = 0x11
GWL_EXSTYLE = -20
DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND = 33, 2  # скругление углов окна средствами Windows 11
PANEL_COLOR = QColor(18, 18, 22)
WS_EX_TRANSPARENT = 0x20
WS_EX_LAYERED = 0x80000
STATUS_COLORS = {"ok": "#4ade80", "busy": "#facc15", "idle": "#9ca3af", "error": "#f87171"}
ACCENT = "#b9adff"
PAD = 14
TRANSCRIPT_MAX_CHARS = 180
RESIZE_MARGIN = 8  # ширина «рамки», за которую окно растягивается
MIN_WIDTH, MIN_HEIGHT = 280, 60
BUTTON_GAP = 4  # между кнопками в заголовке окна ответа
TEXT_COLOR = "#ececf1"
MATH_SCALE = 1.1  # шрифт формул визуально мельче шрифта интерфейса того же размера
OBJECT_CHAR = "\ufffc"  # так документ Qt обозначает картинку в тексте
# Ответ приходит десятками мелких кусков, а перерисовка Markdown с формулами — дорогая: кусок, пришедший сразу
# после перерисовки, ждёт следующей, не дольше этого времени. Без этого длинный ответ «тормозил» окно.
RENDER_INTERVAL_MS = 50
TICK_MS = 100  # секундомер ожидания первых слов
ZOOM_LIMITS = (-4, 10)  # на сколько пунктов можно уменьшить / увеличить текст ответа
EDGE_CURSORS = {
    "l": Qt.CursorShape.SizeHorCursor, "r": Qt.CursorShape.SizeHorCursor,
    "t": Qt.CursorShape.SizeVerCursor, "b": Qt.CursorShape.SizeVerCursor,
    "lt": Qt.CursorShape.SizeFDiagCursor, "rb": Qt.CursorShape.SizeFDiagCursor,
    "rt": Qt.CursorShape.SizeBDiagCursor, "lb": Qt.CursorShape.SizeBDiagCursor,
}

STYLE = """
#panel {{
    background-color: rgba(18, 18, 22, 235);
    border: 1px solid rgba(255, 255, 255, 28);
    border-radius: 12px;
}}
#panel[moving="true"] {{ border: 2px dashed #8b7bff; }}
#panel[opaque="true"] {{ background-color: rgb(18, 18, 22); border-radius: 8px; }}
QLabel, QTextBrowser {{ background: transparent; border: none; color: #ececf1; font-size: {fs}pt; }}
QTextBrowser {{ selection-background-color: rgba(139, 123, 255, 130); selection-color: #ffffff; }}
#hint {{ color: #c9c0ff; font-size: {small}pt; }}
#status, #meta {{ color: #a1a1aa; font-size: {small}pt; }}
#transcript {{ color: #8b8b95; font-size: {small}pt; font-style: italic; }}
#question {{ color: #fcd34d; font-weight: 600; }}
#error {{ color: #f87171; }}
QToolButton {{ background: rgba(255, 255, 255, 18); border: none; border-radius: 6px; color: #d4d4dc;
               font-size: {small}pt; padding: 0; }}
QToolButton:hover {{ background: rgba(255, 255, 255, 45); color: #ffffff; }}
QToolButton:checked {{ background: rgba(139, 123, 255, 120); color: #ffffff; }}
QToolButton[paused="true"] {{ background: rgba(250, 204, 21, 110); color: #ffffff; }}
QScrollBar:vertical {{ width: 4px; background: transparent; }}
QScrollBar::handle:vertical {{ background: rgba(255, 255, 255, 70); border-radius: 2px; min-height: 24px; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ height: 0; background: none; }}
"""


class FloatingWindow(QWidget):
    """Общее для окон поверх экрана: вид, перетаскивание, растягивание, сквозные клики, скрытие от захвата."""

    moved = Signal(int, int)  # левый верхний угол после перетаскивания
    resized = Signal(int, int, int, int)  # x, y, ширина, высота после растягивания

    def __init__(self, style_cfg: dict, translucent: bool = True):
        """translucent=False — обычное непрозрачное окно (см. AnswerWindow).

        Полупрозрачное окно в Windows «слоистое»: его кадры показываются, только пока размер и положение окна
        в точности совпадают с тем, что считает Qt. При расхождении (бывает с мониторами разного масштаба)
        Windows перестаёт показывать новые кадры, пока окно не сдвинуть или не растянуть. Обычное окно Windows
        перерисовывает само, и такой заморозки у него не бывает.
        """
        # Флаг Qt WindowTransparentForInput здесь не используется: с ним Qt выбрасывает нажатия мыши,
        # даже если Windows их доставила. Сквозные клики включаются стилем окна — см. _apply_native_input_mode().
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self._translucent = translucent
        if translucent:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        else:
            palette = self.palette()
            palette.setColor(self.backgroundRole(), PANEL_COLOR)
            self.setPalette(palette)
            self.setAutoFillBackground(True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)  # чтобы курсор менялся над краями ещё до нажатия

        self._panel = QFrame(self, objectName="panel")
        self._panel.setProperty("opaque", not translucent)
        self._panel.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)  # мышью занимается само окно
        self._inner = QVBoxLayout(self._panel)
        self._inner.setContentsMargins(PAD, PAD - 4, PAD, PAD)
        self._inner.setSpacing(6)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)  # размер окна задаём сами
        outer.addWidget(self._panel)

        self._labels: list[QLabel] = []  # текст над областью ответа, высота по содержимому
        self._browser: QTextBrowser | None = None
        self._interactive = True
        # Перетаскивание: (что делаем: "move" или края вроде "rb", точка нажатия, геометрия в момент нажатия)
        self._drag: tuple[str, QPoint, QRect] | None = None
        self._style_cfg = style_cfg

    # ---------- вид ----------

    def apply_style(self, style_cfg: dict) -> None:
        self._style_cfg = style_cfg
        self.setWindowOpacity(style_cfg["opacity"])
        font_size = style_cfg["font_size"]
        self.setStyleSheet(STYLE.format(fs=font_size, small=max(font_size - 2, 7)))
        if self.isVisible():
            self._apply_capture_exclusion()

    def _apply_capture_exclusion(self) -> None:
        # Окна не попадают на скриншоты — иначе модель видела бы собственные прошлые ответы.
        affinity = WDA_EXCLUDEFROMCAPTURE if self._style_cfg["exclude_from_capture"] else WDA_NONE
        ctypes.windll.user32.SetWindowDisplayAffinity(int(self.winId()), affinity)

    def _apply_native_input_mode(self) -> None:
        """Сквозные клики — стиль WS_EX_TRANSPARENT у «слоистого» окна (полупрозрачные окна Qt такие и есть)."""
        user32 = ctypes.windll.user32
        hwnd = int(self.winId())
        style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if self._interactive:
            style &= ~WS_EX_TRANSPARENT
        elif style & WS_EX_LAYERED:
            style |= WS_EX_TRANSPARENT
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._apply_capture_exclusion()
        self._apply_native_input_mode()
        if not self._translucent:
            preference = ctypes.c_int(DWMWCP_ROUND)
            try:  # в Windows 10 скругления нет — останутся прямые углы
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    ctypes.c_void_p(int(self.winId())), DWMWA_WINDOW_CORNER_PREFERENCE,
                    ctypes.byref(preference), ctypes.sizeof(preference))
            except OSError:
                pass

    def paintEvent(self, event) -> None:
        # Почти прозрачная заливка всего окна: полностью прозрачные пиксели «слоистого» окна пропускают
        # мышь, а так за скруглённые углы панели тоже можно ухватиться.
        if self._translucent:
            QPainter(self).fillRect(self.rect(), QColor(0, 0, 0, 1))

    # ---------- размер ----------

    @staticmethod
    def _screen_area(point: QPoint | None = None) -> QRect:
        screen = QGuiApplication.screenAt(point) if point is not None else None
        return (screen or QGuiApplication.primaryScreen()).availableGeometry()

    def _layout_content(self, width: int, fixed_height: int, max_ratio: float, area: QRect) -> int:
        """Раскладывает содержимое под ширину окна и возвращает высоту окна.

        fixed_height = 0 — высота по содержимому (область ответа — до max_ratio высоты экрана),
        иначе окно ровно такой высоты, а длинный ответ прокручивается.
        """
        # Рамку панели тоже учитываем: если окно ниже минимума раскладки, Qt сам дотягивает его на пару
        # пикселей, окно дёргается на каждом куске ответа, и Windows перестаёт показывать новый текст.
        margins = self._inner.contentsMargins()
        frame = self._panel.frameWidth()
        inner_width = width - margins.left() - margins.right() - 2 * frame
        visible = [w for w in self._labels if not w.isHidden()]
        used = margins.top() + margins.bottom() + 2 * frame
        used += sum(w.heightForWidth(inner_width) for w in visible) + self._inner.spacing() * max(0, len(visible) - 1)
        total = max(MIN_HEIGHT, min(fixed_height, area.height())) if fixed_height else used
        if self._browser is not None and not self._browser.isHidden():
            # Меряем копию: ширину самого документа QTextBrowser держит по своей области, трогать её нельзя
            document = self._browser.document().clone(self._browser)
            document.setTextWidth(inner_width)
            needed = math.ceil(document.size().height()) + 2
            document.deleteLater()
            if fixed_height:
                answer_height = total - used - self._inner.spacing()
            else:
                answer_height = min(needed, int(area.height() * max_ratio) - used - self._inner.spacing())
                total = used + self._inner.spacing() + max(24, answer_height)
            self._browser.setFixedHeight(max(24, answer_height))
        return total

    # ---------- мышь ----------

    def _edges_at(self, pos: QPoint) -> str:
        edges = ""
        if pos.x() <= RESIZE_MARGIN:
            edges += "l"
        elif pos.x() >= self.width() - RESIZE_MARGIN:
            edges += "r"
        if pos.y() <= RESIZE_MARGIN:
            edges += "t"
        elif pos.y() >= self.height() - RESIZE_MARGIN:
            edges += "b"
        return edges

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        mode = self._edges_at(event.position().toPoint()) or "move"
        self._drag = (mode, event.globalPosition().toPoint(), self.geometry())
        if mode == "move":
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event) -> None:
        if self._drag is None:
            edges = self._edges_at(event.position().toPoint())
            self.setCursor(EDGE_CURSORS.get(edges, Qt.CursorShape.OpenHandCursor))
            return
        mode, start_pos, start = self._drag
        delta = event.globalPosition().toPoint() - start_pos
        if mode == "move":
            self.move(start.topLeft() + delta)
            return
        x, y, width, height = start.x(), start.y(), start.width(), start.height()
        if "r" in mode:
            width = max(MIN_WIDTH, start.width() + delta.x())
        if "l" in mode:
            width = max(MIN_WIDTH, start.width() - delta.x())
            x = start.x() + start.width() - width
        if "b" in mode:
            height = max(MIN_HEIGHT, start.height() + delta.y())
        if "t" in mode:
            height = max(MIN_HEIGHT, start.height() - delta.y())
            y = start.y() + start.height() - height
        self.setGeometry(x, y, width, height)
        self._relayout_live(width, height)

    def mouseReleaseEvent(self, event) -> None:
        if self._drag is None or event.button() != Qt.MouseButton.LeftButton:
            return
        mode = self._drag[0]
        self._drag = None
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self._drag_finished(mode)
        if mode == "move":
            self.moved.emit(self.x(), self.y())
        else:
            self.resized.emit(self.x(), self.y(), self.width(), self.height())

    def wheelEvent(self, event) -> None:
        if self._browser is not None:
            scrollbar = self._browser.verticalScrollBar()
            scrollbar.setValue(scrollbar.value() - event.angleDelta().y() // 2)

    def _relayout_live(self, width: int, height: int) -> None:
        """Перекладка содержимого, пока окно растягивают мышью."""

    def _drag_finished(self, mode: str) -> None:
        """Окно отпустили после перетаскивания или растягивания."""


class StatusOverlay(FloatingWindow):
    """Строка состояния: состояние, пресет и последняя распознанная фраза. Видна всё время.

    Справа сверху — кнопки ⏸ (остановить / продолжить прослушивание), 📚 (файлы контекста вкл / выкл)
    и ⚙ (окно настроек).
    """

    pause_clicked = Signal()
    context_clicked = Signal()
    settings_clicked = Signal()

    def __init__(self, cfg: dict):
        super().__init__(cfg)
        self.setWindowTitle("Smart Overlay")
        self._hint = QLabel(objectName="hint", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self._status = QLabel(objectName="status", wordWrap=True)
        self._transcript = QLabel(objectName="transcript", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self._labels = [self._hint, self._status, self._transcript]
        for widget in self._labels:
            self._inner.addWidget(widget)
            widget.hide()
        self._inner.addStretch(1)  # при заданной вручную высоте содержимое прижато к верху
        self._status.show()

        self._pause_button = QToolButton(self, text="⏸", toolTip=msg("overlay.pause"))
        self._context_button = QToolButton(self, text="📚", checkable=True, checked=True,
                                           toolTip=msg("overlay.context_on"))
        self._settings_button = QToolButton(self, text="⚙", toolTip=msg("overlay.settings"))
        self._settings_button.clicked.connect(self.settings_clicked)
        self._buttons = (self._settings_button, self._context_button, self._pause_button)  # справа налево
        for button in self._buttons:
            button.setFixedSize(26, 22)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._pause_button.clicked.connect(self.pause_clicked)
        self._context_button.clicked.connect(self._on_context_clicked)
        self._status.setContentsMargins(0, 0, sum(b.width() + BUTTON_GAP for b in self._buttons), 0)

        self._status_text = ("", "idle")
        self._preset = ""
        self._provider = ""
        self._move_mode = False
        self.apply_config(cfg)
        self.set_status(msg("status.starting"), "busy")

    def apply_config(self, cfg: dict) -> None:
        """Применяет настройки на лету — и при старте, и после сохранения в окне настроек."""
        self._cfg = cfg
        self.apply_style(cfg)
        if not cfg["show_transcript"]:
            self._transcript.hide()
        self._update_input_mode()
        self._fit()

    def set_move_mode(self, enabled: bool, hint: str) -> None:
        self._move_mode = enabled
        self._hint.setText(hint)
        self._update_input_mode()
        self._fit()

    def set_listening(self, listening: bool) -> None:
        self._pause_button.setText("⏸" if listening else "▶")
        self._pause_button.setToolTip(msg("overlay.pause" if listening else "overlay.resume"))
        self._pause_button.setProperty("paused", not listening)
        self._pause_button.style().unpolish(self._pause_button)
        self._pause_button.style().polish(self._pause_button)

    def set_context(self, enabled: bool) -> None:
        self._context_button.setChecked(enabled)
        self._context_button.setToolTip(msg("overlay.context_on" if enabled else "overlay.context_off"))

    def _on_context_clicked(self) -> None:
        self._context_button.setChecked(not self._context_button.isChecked())  # состояние поменяют настройки
        self.context_clicked.emit()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        right = self.width() - PAD
        for button in self._buttons:
            right -= button.width()
            button.move(right, PAD - 7)
            button.raise_()
            right -= BUTTON_GAP

    def _update_input_mode(self) -> None:
        self._interactive = self._move_mode or not self._cfg["click_through"]
        for button in self._buttons:  # сквозь окно клики не доходят — кнопки бессмысленны
            button.setVisible(self._interactive)
        self._hint.setVisible(self._move_mode)
        self._panel.setProperty("moving", self._move_mode)
        self._panel.style().unpolish(self._panel)
        self._panel.style().polish(self._panel)
        self.setCursor(Qt.CursorShape.OpenHandCursor if self._interactive else Qt.CursorShape.ArrowCursor)
        if self.isVisible():
            self._apply_native_input_mode()

    def _fit(self) -> None:
        """Ставит строку на место из настроек и подгоняет высоту под содержимое."""
        cfg = self._cfg
        custom = cfg["position"] == "custom"
        area = self._screen_area(QPoint(cfg["x"] + 20, cfg["y"] + 20) if custom else None)
        width = max(MIN_WIDTH, min(cfg["width"], area.width()))
        if self._drag is not None:  # во время перетаскивания положением (и размером) управляет мышь
            if self._drag[0] == "move":
                self.resize(self.width(), self._layout_content(self.width(), cfg["height"], 1.0, area))
            return
        height = self._layout_content(width, cfg["height"], 1.0, area)
        margin = cfg["margin"]
        if custom:
            x = min(max(cfg["x"], area.left()), area.right() + 1 - width)
            y = min(max(cfg["y"], area.top()), area.bottom() + 1 - height)
        else:
            position = cfg["position"]
            x = area.right() + 1 - width - margin if position.endswith("right") else area.left() + margin
            y = area.bottom() + 1 - height - margin if position.startswith("bottom") else area.top() + margin
        self.setGeometry(x, y, width, height)

    def _relayout_live(self, width: int, height: int) -> None:
        self._layout_content(width, height, 1.0, self._screen_area(self.geometry().center()))

    @Slot(str, str)
    def set_status(self, text: str, kind: str) -> None:
        self._status_text = (text, kind)
        color = STATUS_COLORS.get(kind, STATUS_COLORS["idle"])
        tags = " · ".join(filter(None, [self._provider, self._preset]))
        preset = f' <span style="color:{ACCENT}">· {html.escape(tags)}</span>' if tags else ""
        self._status.setText(f'<span style="color:{color}">●</span> {html.escape(text)}{preset}')
        self._fit()

    def set_provider(self, name: str) -> None:
        self._provider = name
        self.set_status(*self._status_text)

    def set_preset(self, name: str) -> None:
        self._preset = name
        self.set_status(*self._status_text)

    @Slot(str)
    def set_transcript(self, text: str) -> None:
        if not self._cfg["show_transcript"]:
            return
        if len(text) > TRANSCRIPT_MAX_CHARS:
            text = "…" + text[-TRANSCRIPT_MAX_CHARS:]
        self._transcript.setText(text)
        self._transcript.show()
        self._fit()


class AnswerView(QTextBrowser):
    """Текст ответа: Markdown с формулами. Выделяется мышью, формулы копируются как LaTeX."""

    zoom_requested = Signal(int)  # Ctrl + колёсико: +1 крупнее, -1 мельче

    def __init__(self):
        super().__init__(openLinks=False)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.document().setDocumentMargin(0)
        self.document().setIndentWidth(18)
        self.document().setUndoRedoEnabled(False)
        self._formulas: dict[str, Formula] = {}  # адрес картинки в документе → формула

    def show_markdown(self, text: str) -> None:
        """Показывает текст заново, не сбрасывая выделение: ответ может ещё печататься."""
        selection = self.textCursor()
        anchor, position = selection.anchor(), selection.position()
        self.setMarkdown(replace_math(text, self._formula_markdown))
        self.fit_formulas()
        if anchor != position:
            end = self.document().characterCount() - 1
            cursor = self.textCursor()
            cursor.setPosition(min(anchor, end))
            cursor.setPosition(min(position, end), QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(cursor)

    def _formula_markdown(self, latex: str, display: bool, source: str) -> str:
        font = self.document().defaultFont()
        formula = render_formula(
            latex, display, source, QFontInfo(font).pixelSize() * MATH_SCALE, TEXT_COLOR,
            QFontMetricsF(font).xHeight() / 2, self.devicePixelRatioF(),
        )
        if formula is None:
            return f"`{source}`"  # пусть лучше будет виден исходный текст, чем разметка его испортит
        url = f"math:{id(formula)}"
        self._formulas[url] = formula
        image = f"![formula]({url})"  # без подписи Qt картинку выбрасывает
        return f"\n\n{image}\n\n" if display else image

    def loadResource(self, kind: int, name):
        formula = self._formulas.get(name.toString())
        return formula.image if formula is not None else super().loadResource(kind, name)

    def fit_formulas(self) -> None:
        """Ставит формулы на базовую линию и ужимает те, что шире окна."""
        document = self.document()
        available = self.viewport().width()
        cursor = document.find(OBJECT_CHAR)
        while not cursor.isNull():
            image_format = cursor.charFormat().toImageFormat()
            formula = self._formulas.get(image_format.name())
            if formula is not None:
                scale = min(1.0, available / formula.width) if available > 0 else 1.0
                image_format.setWidth(formula.width * scale)
                image_format.setHeight(formula.height * scale)
                image_format.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
                cursor.setCharFormat(image_format)
                if formula.display:
                    block_format = cursor.blockFormat()
                    block_format.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                    cursor.setBlockFormat(block_format)
            cursor = document.find(OBJECT_CHAR, cursor)

    def selected_text(self) -> str:
        """Выделенный текст, где вместо картинок стоит LaTeX. Пустая строка — ничего не выделено."""
        selection = self.textCursor()
        probe = QTextCursor(self.document())
        position = selection.selectionStart()
        parts = []
        for char in selection.selectedText():
            position += 2 if ord(char) > 0xFFFF else 1  # позиции Qt считаются в единицах UTF-16
            if char == OBJECT_CHAR:
                probe.setPosition(position)
                formula = self._formulas.get(probe.charFormat().toImageFormat().name())
                parts.append(formula.source if formula is not None else "")
            else:
                parts.append("\n" if char in "\u2028\u2029" else char)
        return "".join(parts)

    def createMimeDataFromSelection(self) -> QMimeData:
        data = QMimeData()
        data.setText(self.selected_text())
        return data

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:  # вместо встроенного масштаба QTextEdit
            self.zoom_requested.emit(1 if event.angleDelta().y() > 0 else -1)
            event.accept()
        else:
            super().wheelEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        if self.textCursor().hasSelection():
            ctypes.windll.user32.SetForegroundWindow(int(self.window().winId()))


class AnswerWindow(FloatingWindow):
    """Отдельное окно одного ответа. Живёт, пока его не закроют."""

    closed = Signal(int)
    stop_requested = Signal(int)
    reask_requested = Signal(int, str)  # номер ответа, у какого сервиса переспросить

    def __init__(self, style_cfg: dict, answer_id: int, question: str, preset: str, max_height_ratio: float,
                 model: str = "", other: tuple[str, str] | None = None):
        """other — (сервис, название) другой модели, у которой можно переспросить этот вопрос."""
        super().__init__(style_cfg, translucent=False)  # непрозрачное: текст ответа не «замерзает» на экране
        self.answer_id = answer_id
        self.setWindowTitle("Smart Overlay — " + question[:60])
        self._max_ratio = max_height_ratio
        self._question = QLabel(question, objectName="question", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        meta = " · ".join(filter(None, [datetime.now().strftime("%H:%M:%S"), preset, model]))
        self._meta = QLabel(meta, objectName="meta", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self._error = QLabel(objectName="error", wordWrap=True, textFormat=Qt.TextFormat.PlainText)
        self._error.hide()
        self._browser = AnswerView()
        self._browser.setPlainText("…")
        self._browser.zoom_requested.connect(self.zoom)
        self._browser.customContextMenuRequested.connect(self._show_menu)
        self._labels = [self._question, self._meta, self._error]

        for widget in (self._question, self._meta, self._error, self._browser):
            self._inner.addWidget(widget)
        self._inner.addStretch(1)
        # Мышь над текстом ответа достаётся ему (выделение), всё остальное панель передаёт окну
        self._panel.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self._panel.setMouseTracking(True)
        for label in self._labels:
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        self._stop_button = QToolButton(self, text="■", toolTip=msg("answer.stop"))
        self._copy_button = QToolButton(self, text="⧉", toolTip=msg("answer.copy"))
        self._close_button = QToolButton(self, text="✕", toolTip=msg("answer.close"))
        self._reask_button = QToolButton(self, text=f"↻ {other[1]}" if other else "",
                                         toolTip=msg("answer.reask", name=other[1]) if other else "")
        for button in (self._stop_button, self._copy_button, self._close_button, self._reask_button):
            button.setFixedSize(24, 22)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._reask_button.hide()  # появится, когда ответ допишется
        self._other = other
        self._reask_button.clicked.connect(lambda: other and self.reask_requested.emit(self.answer_id, other[0]))
        self._stop_button.clicked.connect(self.stop)
        self._copy_button.clicked.connect(self.copy_answer)
        self._copy_button.hide()  # появится вместе с первыми словами ответа
        self._close_button.clicked.connect(self.close)

        self._text = ""
        self._meta_text = meta
        self._stopped = False
        self._done = False
        self._usage = ""
        self._anchor = QPoint(0, 0)
        self._width = 520
        self._fixed_height = 0
        self._zoom = 0  # Ctrl + колёсико: на сколько пунктов текст ответа крупнее обычного
        self._opened = time.monotonic()
        self._first_s: float | None = None  # через сколько секунд пришли первые слова
        self._render_timer = QTimer(self, singleShot=True, interval=RENDER_INTERVAL_MS)
        self._render_timer.timeout.connect(self._show_text)
        self._tick = QTimer(self, interval=TICK_MS)  # пока ждём первые слова — идёт секундомер
        self._tick.timeout.connect(self._update_meta)
        self._tick.start()
        self.apply_style(style_cfg)

    def place(self, x: int, y: int, width: int, height: int) -> None:
        """Ставит окно: левый верхний угол, ширина и высота (0 — высота по размеру ответа)."""
        self._anchor = QPoint(x, y)
        self._width = max(MIN_WIDTH, width)
        self._fixed_height = height
        self._fit()

    def _fit(self) -> None:
        if self._drag is not None:
            return
        area = self._screen_area(self._anchor + QPoint(20, 20))
        width = min(self._width, area.width())
        height = self._layout_content(width, self._fixed_height, self._max_ratio, area)
        x = min(max(self._anchor.x(), area.left()), area.right() + 1 - width)
        y = min(max(self._anchor.y(), area.top()), area.bottom() + 1 - height)
        self.setGeometry(x, y, width, height)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._place_buttons()

    def _place_buttons(self) -> None:
        right = self.width() - PAD
        for button in (self._close_button, self._copy_button, self._stop_button, self._reask_button):
            if not button.isHidden():
                right -= button.width()
                button.move(right, PAD - 6)
                button.raise_()
                right -= BUTTON_GAP
        self._question.setContentsMargins(0, 0, self.width() - PAD - right, 0)  # справа от вопроса — кнопки

    def _relayout_live(self, width: int, height: int) -> None:
        self._layout_content(width, height, self._max_ratio, self._screen_area(self.geometry().center()))

    def _drag_finished(self, mode: str) -> None:
        self._anchor = self.pos()
        if mode != "move":  # растянули — дальше размер этого окна не меняется сам
            self._width, self._fixed_height = self.width(), self.height()
            self._show_text()

    def apply_style(self, style_cfg: dict) -> None:
        super().apply_style(style_cfg)
        # Ширину кнопки «↻ Gemini» считаем после таблицы стилей: шрифт задаёт она
        self._reask_button.ensurePolished()
        text_width = self._reask_button.fontMetrics().horizontalAdvance(self._reask_button.text())
        self._reask_button.setFixedWidth(text_width + 16)
        self._place_buttons()
        self._apply_zoom()

    def _apply_zoom(self) -> None:
        # Шрифт окнам задаёт таблица стилей, поэтому и размер текста ответа меняем стилем самого поля
        self._browser.setStyleSheet(f"font-size: {max(6, self._style_cfg['font_size'] + self._zoom)}pt;")
        if self._text:  # формулы — картинки: при смене шрифта их нужно нарисовать заново
            self._show_text()

    @Slot(int)
    def zoom(self, step: int) -> None:
        zoom = min(max(self._zoom + step, ZOOM_LIMITS[0]), ZOOM_LIMITS[1])
        if zoom != self._zoom:
            self._zoom = zoom
            self._apply_zoom()

    def wheelEvent(self, event) -> None:
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1 if event.angleDelta().y() > 0 else -1)
        else:
            super().wheelEvent(event)

    def _update_meta(self) -> None:
        """Время рядом с вопросом: пока ждём — секундомер, потом — когда пришли первые слова и весь ответ."""
        parts = [self._meta_text]
        elapsed = time.monotonic() - self._opened
        if self._stopped:
            parts.append(msg("answer.stopped"))
        elif self._first_s is None:
            if not self._done:
                parts.append(msg("answer.waiting", seconds=f"{elapsed:.1f}"))
        elif self._done:
            parts.append(msg("answer.timing_done", first=f"{self._first_s:.1f}", total=f"{elapsed:.1f}"))
            if self._usage:
                parts.append(self._usage)
        else:
            parts.append(msg("answer.timing_first", first=f"{self._first_s:.1f}"))
        self._meta.setText(" · ".join(parts))

    def _show_text(self) -> None:
        self._render_timer.stop()
        scrollbar = self._browser.verticalScrollBar()
        position = scrollbar.value()
        self._browser.show_markdown(self._text)
        self._fit()
        scrollbar.setValue(position)

    def append(self, chunk: str) -> None:
        if self._stopped:  # куски, которые успели прийти после нажатия ■
            return
        first = not self._text
        self._text += chunk
        if first:
            self._first_s = time.monotonic() - self._opened
            self._tick.stop()
            self._update_meta()
            self._copy_button.show()
            self._place_buttons()
            self._show_text()  # первые слова — сразу
        elif not self._render_timer.isActive():
            self._render_timer.start()  # остальные — пачками, не чаще раза в RENDER_INTERVAL_MS

    def finish(self, usage: str = "") -> None:
        self._done = True
        self._usage = usage
        if self._other is not None:
            self._reask_button.show()
        self._tick.stop()
        self._stop_button.hide()
        self._place_buttons()
        if self._render_timer.isActive():
            self._show_text()  # дорисовываем последнюю пачку
        if not self._text:
            self._browser.hide()
            self._fit()
        self._update_meta()

    @Slot()
    def stop(self) -> None:
        self._stopped = True
        self.finish()
        self.stop_requested.emit(self.answer_id)

    def fail(self, error: str) -> None:
        if self._stopped:
            return
        self.finish()
        self._error.setText(error)
        self._error.show()
        self._fit()

    @Slot()
    def copy_answer(self) -> None:
        text = self._browser.selected_text() or self._text
        if text:
            QApplication.clipboard().setText(text)
            self._copy_button.setText("✓")
            QTimer.singleShot(1200, lambda: self._copy_button.setText("⧉"))

    @Slot(QPoint)
    def _show_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction(msg("answer.copy_menu"), self.copy_answer)
        menu.addAction(msg("answer.select_all"), self._browser.selectAll)
        menu.exec(self._browser.viewport().mapToGlobal(position))

    def scroll(self, direction: int) -> None:
        scrollbar = self._browser.verticalScrollBar()
        scrollbar.setValue(scrollbar.value() + direction * int(self._browser.height() * 0.8))

    def closeEvent(self, event) -> None:
        super().closeEvent(event)
        self.closed.emit(self.answer_id)
