"""Приложение целиком: строка состояния, окна ответов, конвейер, горячие клавиши, трей и окно настроек."""

import json
import logging
import os
import threading
from datetime import datetime

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtGui import QActionGroup, QIcon
from PySide6.QtWidgets import QApplication, QInputDialog, QMenu, QSystemTrayIcon

from . import app_windows, context_files, electron_ui
from .config import INSTANCE_PATH, PROVIDERS, ConfigStore, restart_needed
from .glass_overlay import GlassController
from .history import HistoryStore
from .hotkeys import HotkeyListener, pretty_hotkey
from .i18n import msg, tr
from .llm import PROVIDER_NAMES, other_provider, provider, resolve_api_key
from .math_render import warm_up as warm_up_math
from .overlay import AnswerWindow, StatusOverlay
from .pipeline import Events, Pipeline, cancel_answer
from .settings_server import PACKAGE_DIR, SettingsServer
from .usage import UsageStore

log = logging.getLogger(__name__)

ICON_PATH = PACKAGE_DIR / "assets" / "icon.png"
HOTKEYS_RESUME_MS = 20_000  # если окно настроек закрыли во время записи сочетания
HISTORY_PRUNE_MS = 3_600_000  # раз в час удаляем записи старше срока хранения
CASCADE_STEP, CASCADE_LIMIT = 28, 8  # открытые окна ответов ставятся лесенкой
ELECTRON_RESTARTS = 3  # сколько раз перезапускать упавший Electron, прежде чем сдаться


class Controller(QObject):
    settings_changed = Signal(object, object)  # (было, стало) — из потока веб-сервера в GUI-поток
    control_requested = Signal(str, bool)
    hotkeys_enabled = Signal(bool)

    def __init__(self, app: QApplication, open_settings: bool = False, demo: bool = False):
        super().__init__()
        self._app = app
        self.store = ConfigStore()
        cfg = self.store.get()
        self.status = (msg("status.starting"), "busy")
        # Состояние, которое не хранится в файле: пауза, видимость окна, режим перемещения.
        self.runtime = {"listening": True, "overlay_visible": True, "move_mode": False}

        self.events = Events()
        # открытые окна ответов, в порядке открытия: на Qt или на Electron (см. electron_ui)
        self.answers: dict[int, AnswerWindow | electron_ui.ElectronAnswer] = {}
        self._electron: electron_ui.ElectronHost | None = None
        # Окна на Electron, если он выбран и запустился; иначе — прежние окна на Qt
        self._ui_electron = self._answers_engine(cfg) == "electron" and self._electron_host() is not None
        if self._ui_electron:
            self.overlay = electron_ui.ElectronStatus(self._electron, cfg["overlay"], self._toolbar_strings())
            self.overlay.ask_clicked.connect(lambda: self.pipeline.ask_now())
            self.overlay.chat_clicked.connect(self.open_chat)
            self._electron.event.connect(self._on_electron_event)
            self.overlay.glass_clicked.connect(lambda: self.glass.toggle())
            self.overlay.history_clicked.connect(lambda: self.server.open_window("/history"))
            self.overlay.provider_clicked.connect(self.switch_provider)
            self.overlay.preset_clicked.connect(self._next_preset)
        else:
            self.overlay = StatusOverlay(cfg["overlay"])
        self.overlay.set_preset(cfg["presets"]["active"])
        self.overlay.set_provider(PROVIDER_NAMES[provider(cfg)])
        self.overlay.set_context(cfg["files"]["enabled"])
        self.overlay.pause_clicked.connect(lambda: self.set_listening(not self.runtime["listening"]))
        self.overlay.context_clicked.connect(self.toggle_context)
        self.overlay.settings_clicked.connect(lambda: self.server.open_window())
        self.overlay.moved.connect(self._on_overlay_moved)
        self.overlay.resized.connect(self._on_overlay_resized)
        self.events.status.connect(self._on_status)
        self.events.transcript.connect(self.overlay.set_transcript)
        self.events.question.connect(self._open_answer)
        self.events.answer_chunk.connect(lambda answer_id, chunk: self._with_answer(answer_id, "append", chunk))
        self.events.answer_done.connect(lambda answer_id, usage: self._with_answer(answer_id, "finish", usage))
        self.events.answer_failed.connect(lambda answer_id, error: self._with_answer(answer_id, "fail", error))
        self.events.hotkey.connect(self._on_hotkey)
        self.settings_changed.connect(self._apply)
        self.control_requested.connect(self._on_control)
        self.hotkeys_enabled.connect(self._set_hotkeys_enabled)

        self.history = HistoryStore()
        self._prune_history()
        try:
            context_files.prune(cfg["presets"]["items"])
        except Exception:
            log.exception("Не удалось убрать неиспользуемые файлы контекста")
        self._history_prune = QTimer(self, interval=HISTORY_PRUNE_MS)
        self._history_prune.timeout.connect(self._prune_history)
        self._history_prune.start()

        self.usage = UsageStore()
        self.pipeline = Pipeline(cfg, self.events, self.history, self.usage)
        self.server = SettingsServer(
            store=self.store,
            history=self.history,
            on_changed=self.settings_changed.emit,
            get_status=self._status_snapshot,
            on_control=self.control_requested.emit,
            on_history_ask=self._on_history_ask,
            set_hotkeys_enabled=self.hotkeys_enabled.emit,
            usage=self.usage,
        )
        if self._ui_electron:
            self.server.window_opener = self._open_page_window
        self.server.start()
        INSTANCE_PATH.write_text(
            json.dumps({"pid": os.getpid(), "port": self.server.port, "token": self.server.token}), encoding="utf-8"
        )

        self._hotkeys: HotkeyListener | None = None
        self._hotkeys_suspended = False
        self._hotkeys_resume = QTimer(self, singleShot=True, interval=HOTKEYS_RESUME_MS)
        self._hotkeys_resume.timeout.connect(lambda: self._set_hotkeys_enabled(True))
        self._restart_hotkeys()

        # Письмо на стекле: ответы точками прямо на экране (glass.py, glass_overlay.py)
        glass_window = None
        if self._ui_electron:
            glass_window = electron_ui.ElectronGlass(
                self._electron, msg("glass.scanning"), os.environ.get("SMART_OVERLAY_GLASS_CAPTURABLE") == "1")
        self.glass = GlassController(self.store.get, self.usage, overlay=glass_window)
        self.glass.changed.connect(lambda: self._tray_rebuild.start())
        self.glass.changed.connect(self._update_toolbar_glass)
        self._update_toolbar_glass()
        self.events.hotkey.connect(self._on_glass_hotkey)
        app.aboutToQuit.connect(self.glass.shutdown)

        if self._ui_electron:
            self._tray = electron_ui.ElectronTray(self._electron, ICON_PATH.with_suffix(".ico"))
            self._tray.double_clicked.connect(lambda: self.server.open_window())
        else:
            self._tray = QSystemTrayIcon(QIcon(str(ICON_PATH)), self)
            self._tray.activated.connect(
                lambda reason: reason == QSystemTrayIcon.ActivationReason.DoubleClick and self.server.open_window()
            )
        self._menu: QMenu | None = None
        self._tray_rebuild = QTimer(self, singleShot=True, interval=0)
        self._tray_rebuild.timeout.connect(self._build_tray_menu)
        self._build_tray_menu()
        self._tray.show()

        app.aboutToQuit.connect(self._shutdown)
        self.overlay.show()
        threading.Thread(target=warm_up_math, name="math", daemon=True).start()
        if demo:
            self._run_demo()
        else:
            self.pipeline.start()
        if open_settings or (not demo and not resolve_api_key(cfg)):
            QTimer.singleShot(300, self.server.open_window)

    # ---------- настройки ----------

    def _set_setting(self, section: str, key: str, value) -> None:
        old, new = self.store.update(lambda cfg: cfg[section].__setitem__(key, value))
        self._apply(old, new)

    @Slot(object, object)
    def _apply(self, old: dict, new: dict) -> None:
        """Применяет изменения настроек на лету — откуда бы они ни пришли (окно настроек, трей, мышь)."""
        if restart_needed(old, new):
            log.info("Перезапуск распознавания с новыми настройками")
            self.pipeline.stop()
            self.pipeline = Pipeline(new, self.events, self.history, self.usage)
            self.pipeline.start()
            self.runtime["listening"] = True
            self.overlay.set_listening(True)
        else:
            self.pipeline.update_config(new)
        if old["overlay"] != new["overlay"]:
            self.overlay.apply_config(new["overlay"])
            for window in self.answers.values():
                window.apply_style(new["overlay"])
        if old["presets"]["active"] != new["presets"]["active"]:
            self.overlay.set_preset(new["presets"]["active"])
        if old["ai"] != new["ai"]:
            self.overlay.set_provider(PROVIDER_NAMES[provider(new)])
        if old["glass"] != new["glass"]:
            self._update_toolbar_glass()
        if old["files"]["enabled"] != new["files"]["enabled"]:
            self.overlay.set_context(new["files"]["enabled"])
        if old["hotkeys"] != new["hotkeys"]:
            self._restart_hotkeys()
            self._update_move_hint()
        if old["language"]["interface"] != new["language"]["interface"]:
            if isinstance(self.overlay, electron_ui.ElectronStatus):
                self.overlay.set_strings(self._toolbar_strings())
            self._update_move_hint()
            self.pipeline.refresh_status()
        elif old["detector"]["auto_answer"] != new["detector"]["auto_answer"] or any(
            old[section] != new[section] for section in ("ai", "gemini", "claude")
        ):
            # Например, сохранили ключ — надпись «нет ключа API» больше не актуальна
            self.pipeline.refresh_status()
        self._tray_rebuild.start()

    @Slot(int, int)
    def _on_overlay_moved(self, x: int, y: int) -> None:
        def place(cfg: dict) -> None:
            cfg["overlay"].update(position="custom", x=x, y=y)

        self._apply(*self.store.update(place))

    @Slot(int, int, int, int)
    def _on_overlay_resized(self, x: int, y: int, width: int, height: int) -> None:
        def place(cfg: dict) -> None:
            cfg["overlay"].update(position="custom", x=x, y=y, width=width, height=height)

        self._apply(*self.store.update(place))

    # ---------- окна ответов ----------

    @Slot(int, str, str, str)
    def _open_answer(self, answer_id: int, question: str, model: str, service: str) -> None:
        """Каждый ответ — в своём окне. Окна открываются лесенкой и висят, пока их не закроют."""
        cfg = self.store.get()
        # Кнопка «↻ другая модель»: например, Gemini ответил невнятно — переспросить у Claude
        other = other_provider(service) if service in PROVIDER_NAMES else ""
        reask = (other, PROVIDER_NAMES[other]) if other and resolve_api_key(cfg, other) else None
        host = self._electron_host() if self._answers_engine(cfg) == "electron" else None
        if host is not None:
            strings = {key: msg("answer." + key, seconds="{seconds}", first="{first}", total="{total}")
                       for key in electron_ui.STRING_KEYS}
            strings["reask"] = msg("answer.reask", name=reask[1]) if reask else ""
            meta = [datetime.now().strftime("%H:%M:%S"), cfg["presets"]["active"], model]  # в окне — тегами
            window = host.open_answer(answer_id, question=question, meta=meta, other=reask, strings=strings,
                                      style=electron_ui.style_of(cfg["overlay"]),
                                      max_ratio=cfg["answers"]["max_height_ratio"])
        else:
            window = AnswerWindow(cfg["overlay"], answer_id, question, cfg["presets"]["active"],
                                  cfg["answers"]["max_height_ratio"], model, reask)
        window.closed.connect(self._on_answer_closed)
        window.reask_requested.connect(lambda number, name: self.pipeline.reask(number, name))
        window.stop_requested.connect(cancel_answer)
        window.moved.connect(self._remember_answer_place)
        window.resized.connect(self._remember_answer_size)
        place = cfg["answers"]
        if place["position"] == "custom":
            x, y = place["x"], place["y"]
        else:
            strip = self.overlay.frameGeometry()
            x, y = strip.left(), strip.bottom() + 10
        step = CASCADE_STEP * (len(self.answers) % CASCADE_LIMIT)
        self.answers[answer_id] = window
        window.place(x + step, y + step, place["width"] or cfg["overlay"]["width"], place["height"])
        window.show()
        self._tray_rebuild.start()

    @staticmethod
    def _answers_engine(cfg: dict) -> str:
        # SMART_OVERLAY_UI=electron|qt — попробовать другие окна, не меняя настроек
        return os.environ.get("SMART_OVERLAY_UI") or cfg["answers"]["engine"]

    def _electron_host(self) -> electron_ui.ElectronHost | None:
        """Процесс Electron для окон ответов; None — не установлен или не запустился, тогда окна на Qt."""
        if self._electron is None:
            self._electron = electron_ui.ElectronHost()
            self._electron.died.connect(self._on_electron_died)
        if not self._electron.alive and not self._electron.start():
            return None
        return self._electron

    @Slot()
    def _on_electron_died(self) -> None:
        log.warning("Electron завершился — открытые в нём окна ответов закрыты, запускаю его заново")
        for window in [w for w in self.answers.values() if isinstance(w, electron_ui.ElectronAnswer)]:
            window.close()
        self._electron_restarts = getattr(self, "_electron_restarts", 0) + 1
        if self._ui_electron and self._electron_restarts <= ELECTRON_RESTARTS:
            QTimer.singleShot(1000, self._restart_electron)

    def _restart_electron(self) -> None:
        if self._electron is not None and self._electron.start():
            self.overlay.resend()
            self._tray.resend()
            if not self.runtime["overlay_visible"]:
                self.overlay.setVisible(False)

    def open_chat(self) -> None:
        """Окно «спросить текстом»: вопрос, который программа не расслышала, или номер из банка ответов."""
        host = self._electron
        if self._ui_electron and host is not None and host.alive:
            host.allow_foreground()
            strings = {key: msg(f"chat.{key}") for key in
                       ("title", "placeholder", "placeholder_bank", "hint", "hint_plain", "bank", "nothing", "send")}
            strings["close"] = msg("answer.close")
            style = self.store.get()["overlay"]
            host.send({"type": "chat", "action": "open", "questions": self.pipeline.bank_questions(),
                       "strings": strings, "fontSize": style["font_size"], "style": electron_ui.style_of(style)})
            return
        text, ok = QInputDialog.getText(None, msg("chat.title"), msg("chat.placeholder_bank"))
        if ok and text.strip():
            self.pipeline.ask_text(text)

    @Slot(dict)
    def _on_electron_event(self, message: dict) -> None:
        if message.get("type") == "chat_ask" and isinstance(message.get("text"), str):
            self.pipeline.ask_text(message["text"])

    def _open_page_window(self, page: str, url: str) -> bool:
        """Настройки и история — в окне программы на Electron (вызывается и из потока веб-сервера)."""
        host = self._electron
        if host is None or not host.alive:
            return False
        host.send({"type": "page", "page": page, "url": url, "icon": str(ICON_PATH.with_suffix(".ico")),
                   "strings": {key: msg(f"page.{key}") for key in ("unsaved", "unsaved_detail", "leave", "stay")},
                   "style": electron_ui.style_of(self.store.get()["overlay"])})
        return True

    @staticmethod
    def _toolbar_strings() -> dict:
        return {
            "pause": msg("overlay.pause"), "resume": msg("overlay.resume"), "ask": msg("tray.ask"),
            "glass": msg("tray.glass"), "glass_off": msg("toolbar.glass_off"),
            "context_on": msg("overlay.context_on"), "context_off": msg("overlay.context_off"),
            "chat": msg("tray.chat").rstrip("…"), "transcript": msg("toolbar.transcript"), "transcript_empty": msg("toolbar.transcript_empty"),
            "history": msg("toolbar.history"), "settings": msg("overlay.settings"),
            "provider": msg("toolbar.provider"), "preset": msg("toolbar.preset"),
        }

    def _update_toolbar_glass(self) -> None:
        if isinstance(self.overlay, electron_ui.ElectronStatus):
            self.overlay.set_glass(self.store.get()["glass"]["enabled"], self.glass.active, self.glass.busy)

    def _with_answer(self, answer_id: int, method: str, *args) -> None:
        window = self.answers.get(answer_id)
        if window is not None:  # окно могли закрыть, пока ответ ещё печатался
            getattr(window, method)(*args)

    @Slot(int)
    def _on_answer_closed(self, answer_id: int) -> None:
        cancel_answer(answer_id)  # закрытый ответ никто не прочитает — незачем тратить на него токены
        window = self.answers.pop(answer_id, None)
        if window is not None:
            window.deleteLater()
        self._tray_rebuild.start()

    def _latest_answer(self) -> AnswerWindow | None:
        return next(reversed(self.answers.values()), None)

    def close_latest_answer(self) -> None:
        if (window := self._latest_answer()) is not None:
            window.close()

    def close_all_answers(self) -> None:
        for window in list(self.answers.values()):
            window.close()

    @Slot(int, int)
    def _remember_answer_place(self, x: int, y: int) -> None:
        """Окно ответа перетащили — новые будут открываться там же."""
        def place(cfg: dict) -> None:
            cfg["answers"].update(position="custom", x=x, y=y)

        self._apply(*self.store.update(place))

    @Slot(int, int, int, int)
    def _remember_answer_size(self, x: int, y: int, width: int, height: int) -> None:
        """Окно ответа растянули — новые будут открываться такого же размера и там же."""
        def place(cfg: dict) -> None:
            cfg["answers"].update(position="custom", x=x, y=y, width=width, height=height)

        self._apply(*self.store.update(place))

    def _on_history_ask(self, request: dict) -> None:
        """Повторный вопрос из окна истории. Вызывается из потока веб-сервера: конвейер сам уходит в свои потоки."""
        if "event_id" in request:
            self.pipeline.ask_again(request["event_id"])
        else:
            self.pipeline.answer_phrase(request["phrase_id"])

    def _prune_history(self) -> None:
        try:
            self.history.prune(self.store.get()["history"]["keep_days"])
        except Exception:
            log.exception("Не удалось удалить старые записи истории")

    def toggle_context(self) -> None:
        self._set_setting("files", "enabled", not self.store.get()["files"]["enabled"])

    def switch_provider(self) -> None:
        self._set_setting("ai", "provider", other_provider(provider(self.store.get())))

    def _next_preset(self) -> None:
        cfg = self.store.get()["presets"]
        names = [""] + [p["name"] for p in cfg["items"]]
        current = names.index(cfg["active"]) if cfg["active"] in names else 0
        self._set_setting("presets", "active", names[(current + 1) % len(names)])

    # ---------- то, что не хранится в файле ----------

    def set_listening(self, enabled: bool) -> None:
        self.runtime["listening"] = enabled
        self.pipeline.set_paused(not enabled)
        self.overlay.set_listening(enabled)
        self._tray_rebuild.start()

    def set_overlay_visible(self, visible: bool) -> None:
        self.runtime["overlay_visible"] = visible
        self.overlay.setVisible(visible)
        self._tray_rebuild.start()

    def set_move_mode(self, enabled: bool) -> None:
        self.runtime["move_mode"] = enabled
        if enabled and not self.runtime["overlay_visible"]:
            self.set_overlay_visible(True)
        self._update_move_hint()
        self._tray_rebuild.start()

    def _update_move_hint(self) -> None:
        combo = self.store.get()["hotkeys"]["move"]
        hint = msg("overlay.move_hint", hotkey=pretty_hotkey(combo)) if combo else msg("overlay.move_hint_tray")
        self.overlay.set_move_mode(self.runtime["move_mode"], hint)

    @Slot(str, bool)
    def _on_control(self, name: str, value: bool) -> None:
        {"listening": self.set_listening, "overlay_visible": self.set_overlay_visible, "move_mode": self.set_move_mode}[
            name
        ](value)

    def _status_snapshot(self) -> dict:
        text, kind = self.status
        return {"text": text, "kind": kind, "version": self.store.version, "runtime": dict(self.runtime)}

    # ---------- трей, горячие клавиши ----------

    def _build_tray_menu(self) -> None:
        """Меню собирается заново при каждом изменении — так галочки и язык всегда актуальны."""
        cfg = self.store.get()
        menu = QMenu()
        # Через lambda: иначе Qt передаст в open_window флаг checked вместо адреса страницы
        menu.addAction(msg("tray.settings"), lambda: self.server.open_window())
        menu.addAction(msg("tray.history"), lambda: self.server.open_window("/history"))
        menu.addSeparator()
        self._add_check(menu, "tray.listen", self.runtime["listening"], self.set_listening)
        self._add_check(menu, "tray.auto_answer", cfg["detector"]["auto_answer"],
                        lambda on: self._set_setting("detector", "auto_answer", on))
        self._add_check(menu, "tray.screenshots", cfg["screenshot"]["enabled"],
                        lambda on: self._set_setting("screenshot", "enabled", on))
        self._add_check(menu, "tray.llm_check", cfg["detector"]["use_llm_check"],
                        lambda on: self._set_setting("detector", "use_llm_check", on))
        self._add_check(menu, "tray.context", cfg["files"]["enabled"],
                        lambda on: self._set_setting("files", "enabled", on))

        presets = menu.addMenu(msg("tray.preset"))
        group = QActionGroup(presets)
        for name, label in [("", msg("tray.no_preset"))] + [(p["name"], p["name"]) for p in cfg["presets"]["items"]]:
            action = presets.addAction(label)
            action.setCheckable(True)
            action.setChecked(name == cfg["presets"]["active"])
            action.setActionGroup(group)
            action.triggered.connect(lambda _checked=False, n=name: self._set_setting("presets", "active", n))
        providers = menu.addMenu(msg("tray.provider"))
        group = QActionGroup(providers)
        for name, label in PROVIDERS:
            action = providers.addAction(tr(label))
            action.setCheckable(True)
            action.setChecked(name == cfg["ai"]["provider"])
            action.setActionGroup(group)
            action.triggered.connect(lambda _checked=False, n=name: self._set_setting("ai", "provider", n))
        menu.addSeparator()

        self._add_check(menu, "tray.show_window", self.runtime["overlay_visible"], self.set_overlay_visible)
        self._add_check(menu, "tray.click_through", cfg["overlay"]["click_through"],
                        lambda on: self._set_setting("overlay", "click_through", on))
        self._add_check(menu, "tray.move", self.runtime["move_mode"], self.set_move_mode)
        menu.addAction(msg("tray.ask"), lambda: self.pipeline.ask_now())
        menu.addAction(msg("tray.chat"), self.open_chat)
        self._add_glass_menu(menu, cfg)
        if self.answers:
            menu.addAction(msg("tray.close_answers", n=len(self.answers)), self.close_all_answers)
        menu.addSeparator()
        menu.addAction(msg("tray.quit"), self._app.quit)
        self._tray.setContextMenu(menu)
        self._menu = menu  # иначе меню соберёт сборщик мусора

    @staticmethod
    def _add_check(menu: QMenu, key: str, checked: bool, handler) -> None:
        action = menu.addAction(msg(key))
        action.setCheckable(True)
        action.setChecked(checked)
        action.triggered.connect(handler)

    @Slot(str)
    def _on_hotkey(self, name: str) -> None:
        actions = {
            "toggle": lambda: self.set_overlay_visible(not self.runtime["overlay_visible"]),
            "ask": self.pipeline.ask_now,
            "chat": self.open_chat,
            "clear": self.close_latest_answer,
            "pause": lambda: self.set_listening(not self.runtime["listening"]),
            "move": lambda: self.set_move_mode(not self.runtime["move_mode"]),
            "next_preset": self._next_preset,
            "switch_provider": self.switch_provider,
            "scroll_up": lambda: (window := self._latest_answer()) and window.scroll(-1),
            "scroll_down": lambda: (window := self._latest_answer()) and window.scroll(1),
            "settings": self.server.open_window,
            "quit": self._app.quit,
        }
        if name in actions:
            actions[name]()

    @Slot(str, str)
    def _on_status(self, text: str, kind: str) -> None:
        self.status = (text, kind)
        self.overlay.set_status(text, kind)
        self._tray.setToolTip(f"Smart Overlay — {text}"[:120])

    @Slot(bool)
    def _set_hotkeys_enabled(self, enabled: bool) -> None:
        self._hotkeys_suspended = not enabled
        if enabled:
            self._hotkeys_resume.stop()
        else:
            self._hotkeys_resume.start()
        self._restart_hotkeys()

    def _restart_hotkeys(self) -> None:
        if self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys.join(timeout=1)
            self._hotkeys = None
        if not self._hotkeys_suspended:
            self._hotkeys = HotkeyListener(dict(self.store.get()["hotkeys"]), self.events.hotkey.emit)
            self._hotkeys.start()

    # ---------- письмо на стекле ----------

    @Slot(str)
    def _on_glass_hotkey(self, name: str) -> None:
        if name == "glass":
            self.glass.toggle()
        elif name == "glass_rescan":
            self.glass.rescan()

    def _add_glass_menu(self, menu: QMenu, cfg: dict) -> None:
        if not cfg["glass"]["enabled"]:
            return
        self._add_check(menu, "tray.glass", self.glass.active, lambda on: self.glass.scan() if on else self.glass.clear())
        if self.glass.active:
            menu.addAction(msg("tray.glass_rescan"), self.glass.rescan)

    # ---------- прочее ----------

    def _run_demo(self) -> None:
        """Пример вопроса и «печатающийся» ответ — проверить вид окна без звука и ключа."""
        self.events.status.emit(msg("status.listening"), "ok")
        self.events.transcript.emit(msg("demo.transcript"))
        self.events.question.emit(0, msg("demo.question"), "demo", "")
        words = iter(msg("demo.answer").split(" "))
        timer = QTimer(self, interval=40)

        def tick() -> None:
            word = next(words, None)
            if word is None:
                timer.stop()
                self.events.answer_done.emit(0, "")
            else:
                self.events.answer_chunk.emit(0, word + " ")

        timer.timeout.connect(tick)
        timer.start()

    @Slot()
    def _shutdown(self) -> None:
        # Сначала убираем всё с экрана: остановка потоков и соединений может занять секунду-другую,
        # и плашки не должны висеть, когда программа уже не работает.
        self.overlay.hide()
        for window in list(self.answers.values()):
            window.hide()
        self._tray.hide()
        app_windows.close_all()
        for answer_id in list(self.answers):
            cancel_answer(answer_id)
        if self._electron is not None:
            self._electron.stop()
        self.pipeline.stop()
        self._hotkeys_suspended = True
        self._restart_hotkeys()
        self.server.stop()
        try:
            if json.loads(INSTANCE_PATH.read_text(encoding="utf-8")).get("pid") == os.getpid():
                INSTANCE_PATH.unlink()
        except (OSError, ValueError):
            pass
        self._tray.hide()
