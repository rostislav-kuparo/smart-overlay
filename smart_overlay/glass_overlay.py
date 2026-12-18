"""«Письмо на стекле»: управление режимом. Снимок и запрос к модели (glass.py) — в отдельном потоке;
показать / убрать / пересканировать; Esc на время показа меток. Метки рисует окно Electron (electron_ui.ElectronGlass):
прозрачное, во весь монитор, поверх всего, клики проходят насквозь, на скриншоты не попадает.
"""

from __future__ import annotations

import logging
import threading

from PySide6.QtCore import QObject, Signal, Slot

from . import glass
from .hotkeys import HotkeyListener
from .i18n import msg
from .llm import PROVIDER_NAMES

log = logging.getLogger(__name__)

ESC_HOTKEY_ID = 100  # свои номера, чтобы не пересечься с основными горячими клавишами


class GlassController(QObject):
    """Режим «письмо на стекле»: hotkey → снимок → модель → метки; повторное нажатие или Esc убирает их."""

    _finished = Signal(int, object, object)  # (номер сканирования, monitor, ScanResult)
    _failed = Signal(int, object, str)
    changed = Signal()  # метки появились или исчезли — например, чтобы обновить галочку в трее
    _esc_pressed = Signal()  # из потока горячих клавиш в GUI-поток

    def __init__(self, get_config, usage_store, overlay):
        """overlay — окно меток: electron_ui.ElectronGlass (в тестах — заглушка с теми же методами)."""
        super().__init__()
        self._get_config = get_config
        self._usage = usage_store
        self._overlay = overlay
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
