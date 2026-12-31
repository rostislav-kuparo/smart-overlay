"""Приложение целиком: строка состояния, окна ответов, конвейер, горячие клавиши, трей и окно настроек."""

import json
import logging
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta

from PySide6.QtCore import QCoreApplication, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from . import (
    answer_bank, app_windows, autojoin, autosetup, autostart, context_files, electron_ui, hardware, lecture, lecture_notes,
    schedule, subjects, teams_ui,
)
from .config import (
    INSTANCE_PATH, PROVIDERS, ConfigStore, active_preset, find_preset, preset_name, restart_needed, visible_presets,
)
from .glass_overlay import GlassController
from .history import HistoryStore
from .hotkeys import HotkeyListener, pretty_hotkey
from .i18n import msg, tr
from .llm import PROVIDER_NAMES, other_provider, provider, resolve_api_key
from .usage import format_cost
from .pipeline import Events, Pipeline, cancel_answer
from .settings_server import PACKAGE_DIR, SettingsServer
from .single_instance import release_lock
from .setup_flow import RUNNING, SetupFlow, windows_language
from .telegram_link import TelegramLink
from .update_link import UpdateLink
from .usage import UsageStore

log = logging.getLogger(__name__)

ICON_PATH = PACKAGE_DIR / "assets" / "icon.png"
HOTKEYS_RESUME_MS = 20_000  # если окно настроек закрыли во время записи сочетания
HISTORY_PRUNE_MS = 3_600_000  # раз в час удаляем записи старше срока хранения
CASCADE_STEP, CASCADE_LIMIT = 28, 8  # открытые окна ответов ставятся лесенкой
CLOSED_ANSWERS = 10  # столько последних закрытых окон ответов можно вернуть
ELECTRON_RESTARTS = 3  # сколько раз перезапускать упавший Electron, прежде чем сдаться
MEETING_CHECK_MS = 5000  # как часто смотреть, открыта ли встреча Teams (автостарт записи)
MEETING_GONE_CHECKS = 2  # встречи нет столько проверок подряд — она закончилась
MEETING_RECHECK_S = 30  # открыто окно Teams, но это не встреча: переспрашивать не чаще, чем раз в столько секунд
MEETING_DOUBTS = 3  # столько раз не поняли, встреча ли это, — считаем, что встреча
SUBJECT_ACCEPT_S = 15  # предмет урока из расписания выбирается сам, если за это время не ответили
DRAIN_LIMIT_S = 900  # после «Стоп» столько ждём последних фраз: без NVIDIA очередь отстаёт на минуты
DRAIN_STALL_S = 120  # но если за это время не распозналось ни одной — больше не ждём
EXIT_DRAIN_S = 60  # а при выходе из программы — не больше стольких (панель с остатком пока на экране)


class Controller(QObject):
    settings_changed = Signal(object, object)  # (было, стало) — из потока веб-сервера в GUI-поток
    draft_done = Signal(str)  # промежуточный конспект передан ("") или почему нет
    share_decided = Signal(str)  # о записи решили без карточки: в настройках
    share_waiting = Signal()  # после запуска: есть записи, о которых не решили, делиться ли ими
    telegram_notice = Signal(str)  # отправка лекций в группу остановилась — нужен человек
    notes_changed = Signal()  # у активного предмета новые конспекты группы
    meeting_checked = Signal(object, object)  # окно встречи Teams; на ней ли уже человек (None — не понять)
    control_requested = Signal(str, bool)
    hotkeys_enabled = Signal(bool)
    lecture_done = Signal(str, str, bool)  # путь к конспекту (пусто — не вышло), примечание, была ли ошибка
    lectures_recovered = Signal(str)  # названия уроков, конспекты которых восстановлены после сбоя
    setup_offered = Signal(str)  # стоит подобрать модель заново: почему (autosetup.offer_reason)

    setup: autosetup.SetupFile | None = None
    mismatch: electron_ui.ElectronCard | None = None
    _demo = False
    _pipeline_held = False  # модель подбирается (setup_flow.py): конвейер есть, но не запущен

    def __init__(self, app: QApplication, open_settings: bool = False, demo: bool = False, background: bool = False):
        super().__init__()
        self._app = app
        self.store = ConfigStore()
        self._demo = demo
        self.setup = autosetup.SetupFile()
        if self.store.fresh and not self.setup.state:
            self.setup.update(state="new")
            if (language := windows_language()) != self.store.get()["language"]["interface"]:
                self.store.update(lambda cfg: cfg["language"].__setitem__("interface", language))
        cfg = self.store.get()
        self.status = (msg("status.starting"), "busy")
        # Состояние, которое не хранится в файле: пауза, видимость окна, режим перемещения.
        self.runtime = {"listening": True, "overlay_visible": True, "move_mode": False}

        self.events = Events()
        # Все окна программы — в Electron (electron_ui.py, папка electron): открытые окна ответов, в порядке открытия
        self.answers: dict[int, electron_ui.ElectronAnswer] = {}
        self._closed_answers: deque[dict] = deque(maxlen=CLOSED_ANSWERS)  # закрытые окна ответов: их можно вернуть
        self._answer_color = -1  # градиент последнего открытого окна
        self._ask_items: list[dict] | None = None  # открытый список «На что ответить?»; None — закрыт
        self._electron: electron_ui.ElectronHost | None = None
        if self._electron_host() is None:
            release_lock()  # пока висит эта ошибка, можно всё починить и запустить снова
            QMessageBox.critical(None, "Smart Overlay", msg("error.no_electron"))
            raise SystemExit(1)
        self.overlay = electron_ui.ElectronStatus(self._electron, cfg["overlay"], self._toolbar_strings())
        self.overlay.ask_clicked.connect(self.toggle_ask)
        self.overlay.ask_picked.connect(self._on_ask_picked)
        self.overlay.ask_closed.connect(self._on_ask_closed)
        self.overlay.reopen_clicked.connect(self.reopen_answer)
        self.overlay.collapse_clicked.connect(
            lambda: self._set_setting("overlay", "collapsed", not self.store.get()["overlay"]["collapsed"]))
        self.overlay.chat_clicked.connect(self.open_chat)
        self._electron.event.connect(self._on_electron_event)
        self.overlay.glass_clicked.connect(lambda: self.glass.toggle())
        self.overlay.history_clicked.connect(lambda: self.server.open_window("/history"))
        self.overlay.provider_clicked.connect(self.switch_provider)
        self.overlay.preset_clicked.connect(self._next_preset)
        self.overlay.lecture_clicked.connect(self.toggle_lecture)
        self.overlay.draft_clicked.connect(self.send_draft)
        self.overlay.answers_clicked.connect(self.toggle_answers)
        self.overlay.picked.connect(self._on_picked)
        self.overlay.set_preset(preset_name(cfg, cfg["presets"]["active"]))
        self.overlay.set_provider(PROVIDER_NAMES[provider(cfg)])
        self.overlay.set_context(cfg["files"]["enabled"])
        self._update_toolbar_menus(cfg)
        self.overlay.pause_clicked.connect(lambda: self.set_listening(not self.runtime["listening"]))
        self.overlay.context_clicked.connect(self.toggle_context)
        self.overlay.settings_clicked.connect(lambda: self.server.open_window())
        self.overlay.moved.connect(self._on_overlay_moved)
        self.overlay.resized.connect(self._on_overlay_resized)
        self.events.status.connect(self._on_status)
        self.events.transcript.connect(self.overlay.set_transcript)
        self.events.live.connect(self.overlay.set_live)
        self.events.question.connect(self._open_answer)
        self.events.answer_chunk.connect(lambda answer_id, chunk: self._with_answer(answer_id, "append", chunk))
        self.events.answer_done.connect(lambda answer_id, usage: self._with_answer(answer_id, "finish", usage))
        self.events.answer_failed.connect(lambda answer_id, error: self._with_answer(answer_id, "fail", error))
        self.events.hotkey.connect(self._on_hotkey)
        self.events.subject_hint.connect(self._on_subject_hint)
        self._mismatch = ("", "")  # карточка «похоже, другой предмет»: (какой выбран, какой предлагаем)
        self._mismatch_declined: set[tuple[str, str]] = set()  # (выбранный, предложенный): уже отказались
        self.mismatch = electron_ui.ElectronCard(self._electron, "mismatch")
        self.mismatch.clicked.connect(self._on_mismatch)
        self.mismatch.dismissed.connect(lambda: self._on_mismatch("keep"))
        # Конспект урока: запись идёт, пока _lecture не None (lecture.py); сборка — в фоне (lecture_notes.py)
        self._lecture: lecture.LectureRecorder | None = None
        self.events.phrase.connect(self._on_phrase)
        self.events.drained.connect(self._on_drained)
        # Остановленные записи: ждут последних фраз из распознавания (id → запись, причина) и собирают конспект
        self._drain_progress: dict[str, tuple[float, float, int | None]] = {}  # начали ждать, очередь сдвинулась, осталось
        self._draining: dict[str, tuple[lecture.LectureRecorder, str]] = {}
        self._finishing: dict[str, lecture.LectureRecorder] = {}
        self._exiting = False
        # Предмет записи: окно выбора, что в нём предложено, запомненные встречи
        self.subject = electron_ui.ElectronSubject(self._electron)
        self.subject.picked.connect(self._on_subject_picked)
        self.subject.dismissed.connect(lambda _recording: self._subject_timer.stop())
        self.overlay.subject_clicked.connect(self.choose_subject)
        self._meetings = subjects.MeetingMemory()
        self._offered: subjects.Suggestion | None = None
        self._lesson_hint = ""  # пресет урока расписания, который сейчас идёт
        self._subject_timer = QTimer(self, singleShot=True, interval=SUBJECT_ACCEPT_S * 1000)
        self._subject_timer.timeout.connect(self._accept_subject)
        # Карточки поверх экрана: «записать эту пару?» по центру и «слайды не сохраняются» сверху
        self.offer = electron_ui.ElectronCard(self._electron, "offer")
        self.offer.clicked.connect(self._on_offer)
        self.offer.dismissed.connect(lambda: self._on_offer("later"))
        self.meeting_checked.connect(self._on_meeting_checked)
        self.notice = electron_ui.ElectronCard(self._electron, "notice")
        self.notice.clicked.connect(self._on_notice)
        self.notice.dismissed.connect(lambda: self._on_notice("ok"))
        self._share_queue: list[tuple[str, str]] = []  # (id записи, текст карточки): спрашиваем по одной
        self.share = electron_ui.ElectronCard(self._electron, "share")
        self.share.clicked.connect(self._on_share)
        self.share.dismissed.connect(lambda: self._on_share("later"))
        self.share_waiting.connect(self._ask_waiting)
        self.share_decided.connect(self._on_share_decided)
        self.draft_done.connect(self._on_draft_done)
        self.lectures_recovered.connect(
            lambda names: self._tray.showMessage("Smart Overlay", msg("lecture.recovered", names=names)))
        self.lecture_done.connect(self._on_lecture_done)
        self._lecture_timer = QTimer(self, interval=1000)
        self._lecture_timer.timeout.connect(self._update_lecture_view)
        self._drain_timer = QTimer(self, interval=1000)  # сколько фраз остановленного урока ещё распознаётся
        self._drain_timer.timeout.connect(self._follow_drain)
        # Уроки по расписанию: зайти в Teams, записать, выйти (autojoin.py)
        self._last_speech = time.monotonic()
        self._lesson_preset: str | None = None  # пресет до урока — вернуть после
        self.lessons = autojoin.LessonAutomation(self.store.get, self._speech_moment)
        self.lessons.start_recording.connect(self._start_lesson)
        self.lessons.stop_recording.connect(self._stop_lesson)
        self.lessons.notify.connect(lambda title, text: self._tray.showMessage(title, text))
        # «Начинать запись, когда открыта встреча Teams»
        self._auto_lecture = False  # текущую запись начала программа сама — сама её и остановит
        self._meeting_declined = False  # запись этой встречи остановили вручную — до её конца не начинаем
        self._meeting_missing = 0
        self._meeting_timer = QTimer(self, interval=MEETING_CHECK_MS)
        self._meeting_timer.timeout.connect(self._watch_meeting)
        self._meeting_timer.start()
        self._update_autostart(cfg)
        self.settings_changed.connect(self._apply)
        self.control_requested.connect(self._on_control)
        self.hotkeys_enabled.connect(self._set_hotkeys_enabled)

        self.history = HistoryStore()
        self._prune_history()
        try:
            context_files.prune(cfg["presets"]["items"])
        except Exception:
            log.exception("Не удалось убрать неиспользуемые файлы контекста")
        answer_bank.migrate_banks(cfg["presets"]["items"])
        self._history_prune = QTimer(self, interval=HISTORY_PRUNE_MS)
        self._history_prune.timeout.connect(self._prune_history)
        self._history_prune.start()

        self.usage = UsageStore()
        self.pipeline = Pipeline(cfg, self.events, self.history, self.usage, self.setup)
        self._update_answers_view(cfg)
        self.telegram = TelegramLink(self.store, self.settings_changed.emit, on_notice=self.telegram_notice.emit,
                                     on_notes=self.notes_changed.emit, on_draft=self.draft_done.emit,
                                     on_decided=self.share_decided.emit)
        self.notes_changed.connect(lambda: self.pipeline.reload_context())
        self.telegram_notice.connect(lambda text: self._tray.showMessage("Smart Overlay", text))
        self.server = SettingsServer(
            store=self.store,
            history=self.history,
            on_changed=self.settings_changed.emit,
            get_status=self._status_snapshot,
            on_control=self.control_requested.emit,
            on_history_ask=self._on_history_ask,
            set_hotkeys_enabled=self.hotkeys_enabled.emit,
            usage=self.usage,
            telegram=self.telegram,
        )
        # Подбор модели под этот ПК: при первом запуске — до загрузки модели, потом — по кнопке в настройках
        self.fitting = SetupFlow(
            self.store, self.setup, recording=lambda: self._lecture is not None or bool(self._draining),
            hold=self._hold_pipeline, release=self._release_pipeline, apply=self._apply,
            used_vram=lambda: self.pipeline.vram_mb())
        self.server.fitting = self.fitting
        self.setup_offered.connect(self._offer_setup)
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
        glass_window = electron_ui.ElectronGlass(
            self._electron, msg("glass.scanning"), os.environ.get("SMART_OVERLAY_GLASS_CAPTURABLE") == "1")
        self.glass = GlassController(self.store.get, self.usage, overlay=glass_window)
        self.glass.changed.connect(lambda: self._tray_rebuild.start())
        self.glass.changed.connect(self._update_toolbar_glass)
        self._update_toolbar_glass()
        self.events.hotkey.connect(self._on_glass_hotkey)
        app.aboutToQuit.connect(self.glass.shutdown)

        self._tray = electron_ui.ElectronTray(self._electron, ICON_PATH.with_suffix(".ico"))
        self._tray.double_clicked.connect(lambda: self.server.open_window())
        self._menu: QMenu | None = None
        self._tray_rebuild = QTimer(self, singleShot=True, interval=0)
        self._tray_rebuild.timeout.connect(self._build_tray_menu)
        self.update_card = electron_ui.ElectronCard(self._electron, "update")
        self.updates = UpdateLink(
            self.store.get, self._update_busy, lambda: self._electron is not None and self._electron.connected,
            lambda text: self._tray.showMessage("Smart Overlay", text), app.quit,
            card=self.update_card, in_meeting=self._meeting_present,
            occupied=lambda: self.share.opened or self.offer.opened)
        self.updates.changed.connect(self._tray_rebuild.start)  # метод, а не lambda: сигнал приходит из другого потока
        self._build_tray_menu()
        self._tray.show()

        app.aboutToQuit.connect(self._shutdown)
        self.overlay.show()
        if demo:
            self._run_demo()
        else:
            if self.setup.state == "new" and not background:
                self._pipeline_held = True
                self._on_status(msg("status.setup"), "busy")
                QTimer.singleShot(300, lambda: self.server.open_window("/setup"))
            elif self.setup.state == "new":  # программу запустил Планировщик к уроку: спрашивать некого
                self._pipeline_held = True
                self.fitting.skip()
            else:
                self.pipeline.start()
                self._check_setup()
            self.telegram.start()
            threading.Thread(target=self._recover_lectures, name="lecture-recover", daemon=True).start()
        # Без ключа ИИ запись и отправка в группу работают: после первой настройки о нём больше не напоминаем
        if open_settings or (not demo and not self.setup.state and not resolve_api_key(cfg)):
            QTimer.singleShot(300, self.server.open_window)

    def _update_busy(self) -> str:
        """Почему сейчас нельзя обновляться. Вызывается и из потока обновления — только чтение."""
        if self._lecture is not None or self.lessons.current is not None:
            return "recording"
        if self._draining or self._finishing:
            return "notes"
        if any(item["state"] == "sending" for item in self.telegram.queue.snapshot()):
            return "sending"
        if self.fitting.phase == RUNNING or self.pipeline.loading:
            return "setup"
        if self.server.banks.busy:
            return "bank"
        return ""

    # ---------- настройки ----------

    def _set_setting(self, section: str, key: str, value) -> None:
        old, new = self.store.update(lambda cfg: cfg[section].__setitem__(key, value))
        self._apply(old, new)

    @Slot(object, object)
    def _apply(self, old: dict, new: dict) -> None:
        """Применяет изменения настроек на лету — откуда бы они ни пришли (окно настроек, трей, мышь)."""
        if restart_needed(old, new):
            log.info("Перезапуск распознавания с новыми настройками")
            stopped = self._new_pipeline(new)
            stopped.stop(self.pipeline)
            if not self._pipeline_held:
                self.pipeline.start()
            self.runtime["listening"] = True  # новый конвейер слушает, даже если прежний стоял на паузе
            self.overlay.set_listening(True)
        else:
            self.pipeline.update_config(new)
        if old["schedule"] != new["schedule"]:
            self._update_autostart(new)
        if old["telegram"]["send"] != new["telegram"]["send"]:
            self._share_switched(new["telegram"]["send"])
        if old["overlay"] != new["overlay"]:
            self.overlay.apply_config(new["overlay"])
            for window in self.answers.values():
                window.apply_style(new["overlay"])
        if old["presets"]["active"] != new["presets"]["active"] and self.mismatch is not None:
            self.mismatch.close()  # предмет уже сменили — предложение устарело
        self.overlay.set_preset(preset_name(new, new["presets"]["active"]))  # могли и переименовать
        if old["presets"]["active"] != new["presets"]["active"] and not self._choosing_subject:
            if new["presets"]["active"] or find_preset(new, old["presets"]["active"]) is not None:  # а не удалили его
                self._record_active(new)
        self._update_toolbar_menus(new)  # пресеты, выбранная модель, ключи, язык — что угодно могло поменяться
        if old["ai"] != new["ai"]:
            self.overlay.set_provider(PROVIDER_NAMES[provider(new)])
        if old["glass"] != new["glass"]:
            self._update_toolbar_glass()
        if old["presets"]["active"] != new["presets"]["active"] \
                or old["files"]["group_notes"] != new["files"]["group_notes"]:
            self.telegram.refresh_notes()
        if old["files"]["enabled"] != new["files"]["enabled"]:
            self.overlay.set_context(new["files"]["enabled"])
        if old["hotkeys"] != new["hotkeys"]:
            self._restart_hotkeys()
            self._update_move_hint()
        if old["language"]["interface"] != new["language"]["interface"]:
            self.overlay.set_strings(self._toolbar_strings())
            self._update_move_hint()
            self.pipeline.refresh_status()
        elif old["detector"]["auto_answer"] != new["detector"]["auto_answer"] or any(
            old[section] != new[section] for section in ("ai", "gemini", "claude")
        ):
            # Например, сохранили ключ — надпись «нет ключа API» больше не актуальна
            self.pipeline.refresh_status()
        self._update_quiet(new)
        self._update_answers_view(new)
        self._tray_rebuild.start()

    def _new_pipeline(self, cfg: dict) -> Pipeline:
        """Ставит новый, ещё не запущенный конвейер. Возвращает прежний."""
        previous, self.pipeline = self.pipeline, Pipeline(cfg, self.events, self.history, self.usage, self.setup)
        self._update_quiet(cfg)
        return previous

    # ---------- подбор модели под ПК ----------

    def _hold_pipeline(self) -> Pipeline | None:
        """Освобождает видеокарту и процессор для теста скорости. Возвращает остановленный конвейер: его модель ещё
        выгружается. Вместо него — незапущенный: вопросы текстом и окна работают и без распознавания."""
        if self._pipeline_held:
            return None
        self._pipeline_held = True
        stopped = self._new_pipeline(self.store.get())
        stopped.stop()
        self._on_status(msg("status.setup"), "busy")
        return stopped

    def _release_pipeline(self, after: threading.Thread | None) -> None:
        """Запускает распознавание с тем, что сейчас в настройках. after — поток теста, который ещё держит модель."""
        if not self._pipeline_held:
            return
        self._pipeline_held = False
        if after is not None and after.is_alive():
            self.pipeline.start_after(after)
        else:
            self.pipeline.start()
        self.pipeline.set_paused(not self.runtime["listening"])
        self._update_answers_view()

    def _check_setup(self) -> None:
        """В фоне: если выбранная модель этому ПК не подходит — предложить подобрать. Сами ничего не меняем."""
        if self.setup is None:
            return

        def check() -> None:
            hw = hardware.detect()
            reason = autosetup.offer_reason(self.store.get(), hw, self.setup)
            if reason and self.setup.offer_once(reason, hw):
                self.setup_offered.emit(reason)

        threading.Thread(target=check, name="setup-check", daemon=True).start()

    @Slot(str)
    def _offer_setup(self, reason: str) -> None:
        log.info("Предлагаю подобрать модель заново: %s", reason)
        self._tray.showMessage("Smart Overlay", msg(f"setup.offer_{reason}") + " " + msg("setup.offer_where"))

    def _speech_moment(self) -> float:
        """Когда в последний раз говорили. Если речь не распознаётся, тишину не отличить — считаем, что говорят."""
        return time.monotonic() if self.pipeline.rung is None else self._last_speech

    @Slot(int, int)
    def _on_overlay_moved(self, x: int, y: int) -> None:
        def place(cfg: dict) -> None:
            cfg["overlay"].update(position="custom", x=x, y=y)

        self._apply(*self.store.update(place))

    def _on_overlay_resized(self, width: int, height: int) -> None:
        self._apply(*self.store.update(lambda cfg: cfg["overlay"].update(bar_width=width, drawer_height=height)))

    # ---------- окна ответов ----------

    @Slot(int, str, str, str)
    def _open_answer(self, answer_id: int, question: str, model: str, service: str) -> None:
        """Каждый ответ — в своём окне. Окна открываются лесенкой и висят, пока их не закроют."""
        cfg = self.store.get()
        # Кнопка «↻ другая модель»: например, Gemini ответил невнятно — переспросить у Claude
        other = other_provider(service) if service in PROVIDER_NAMES else ""
        reask = (other, PROVIDER_NAMES[other]) if other and resolve_api_key(cfg, other) else None
        strings = {key: msg("answer." + key, seconds="{seconds}", first="{first}", total="{total}")
                   for key in electron_ui.STRING_KEYS}
        strings["reask"] = msg("answer.reask", name=reask[1]) if reask else ""
        preset = active_preset(cfg)
        meta = [datetime.now().strftime("%H:%M:%S"), preset["name"] if preset else "", model]  # в окне — тегами
        self._answer_color = electron_ui.free_color([w.color for w in self.answers.values()], self._answer_color)
        window = self._answer_window(answer_id, {
            "question": question, "meta": meta, "other": reask, "strings": strings, "color": self._answer_color,
            "service": "" if model == msg("bank.model") else service,
        })
        if window is None:
            return
        place = cfg["answers"]
        if place["position"] == "custom":
            x, y = place["x"], place["y"]
        else:
            strip = self.overlay.frameGeometry()
            x, y = strip.left(), strip.bottom() + 10
        step = CASCADE_STEP * (len(self.answers) % CASCADE_LIMIT)
        self.answers[answer_id] = window
        window.place(x + step, y + step, place["width"], place["height"])
        window.show()
        self._tray_rebuild.start()

    def _answer_window(self, answer_id: int, fields: dict) -> electron_ui.ElectronAnswer | None:
        host = self._electron_host()
        if host is None:
            log.error("Electron не запустился — ответ %d не показан", answer_id)
            return None
        cfg = self.store.get()
        window = host.open_answer(answer_id, **{**fields, "style": electron_ui.style_of(cfg["overlay"]),
                                                "max_ratio": cfg["answers"]["max_height_ratio"]})
        window.closed.connect(self._on_answer_closed)
        window.reask_requested.connect(lambda number, name: self.pipeline.reask(number, name))
        window.moved.connect(self._remember_answer_place)
        window.resized.connect(self._remember_answer_size)
        return window

    def reopen_answer(self) -> None:
        """Возвращает последнее закрытое окно ответа — на то же место и того же цвета."""
        if not self._closed_answers:
            return
        saved = self._closed_answers.pop()
        fields, service = dict(saved["fields"]), saved["fields"].get("service", "")
        if not saved["finished"] and service in PROVIDER_NAMES:  # ответ оборвали закрытием — предлагаем получить его снова
            fields["other"] = (service, PROVIDER_NAMES[service])
            fields["strings"] = {**fields["strings"], "reask": msg("answer.again", name=PROVIDER_NAMES[service])}
        answer_id = self.pipeline.renew_answer(saved["id"])
        if not self.pipeline.can_reask(answer_id):  # вопрос слишком давний — кнопка ничего бы не сделала
            fields["other"] = None
        window = self._answer_window(answer_id, fields)
        if window is None:
            self._closed_answers.append(saved)
            return
        self.answers[answer_id] = window
        window.place(*saved["place"])
        window.restore(saved)
        self.overlay.set_closed_answers(len(self._closed_answers))
        self._tray_rebuild.start()

    # ---------- «Спросить сейчас»: список последних предложений ----------

    def toggle_ask(self) -> None:
        """Кнопка на панели: открывает список последних предложений, повторное нажатие закрывает его."""
        if self._ask_items is not None:
            self.overlay.close_ask()
            self._ask_items = None
            return
        self._ask_items = self.pipeline.recent_sentences()
        strings = {key: msg(f"ask.{key}") for key in ("title", "last", "answered", "empty")}
        self.overlay.open_ask([{key: item[key] for key in ("text", "time", "question", "answered")}
                               for item in self._ask_items], strings)

    def ask_by_hotkey(self) -> None:
        """Клавиша: первый раз открывает список, второй — отвечает на последний вопрос. Если панель не видно или сквозь
        неё проходят клики, выбирать не из чего — отвечает сразу."""
        reachable = self.runtime["overlay_visible"] and (
            not self.store.get()["overlay"]["click_through"] or self.runtime["move_mode"])
        if self._ask_items is None and reachable:
            self.toggle_ask()
        else:
            if self._ask_items is not None:
                self.overlay.close_ask()
            self._on_ask_picked("")

    @Slot(str)
    def _on_ask_picked(self, value: str) -> None:
        items, self._ask_items = self._ask_items, None
        if not value:
            self.pipeline.ask_now()
        elif items is not None and value.isdecimal() and int(value) < len(items):
            item = items[int(value)]
            self.pipeline.ask_sentence(item["moment"], item["text"])

    @Slot()
    def _on_ask_closed(self) -> None:
        self._ask_items = None

    # ---------- выбран не тот предмет ----------

    @Slot(str)
    def _on_subject_hint(self, preset_id: str) -> None:
        cfg = self.store.get()
        active = cfg["presets"]["active"]
        if preset_id == active or find_preset(cfg, preset_id) is None or self.mismatch.opened \
                or self.subject.recording or (active, preset_id) in self._mismatch_declined:
            return
        self._mismatch = (active, preset_id)
        name = preset_name(cfg, preset_id)
        self.mismatch.open(
            msg("mismatch.title", name=name),
            msg("mismatch.text", name=name, current=preset_name(cfg, active) or msg("tray.no_preset")),
            [{"value": "switch", "label": msg("mismatch.switch"), "primary": True},
             {"value": "keep", "label": msg("mismatch.keep"), "primary": False}],
            msg("answer.close"), cfg["overlay"])

    @Slot(str)
    def _on_mismatch(self, value: str) -> None:
        if value == "switch" and find_preset(self.store.get(), self._mismatch[1]) is not None:
            self._pick_subject(self._mismatch[1])
        else:
            self._mismatch_declined.add(self._mismatch)

    def _electron_host(self) -> electron_ui.ElectronHost | None:
        """Процесс Electron со всеми окнами программы; None — не установлен или не запустился."""
        if getattr(self, "_exiting", False):
            return None
        if self._electron is None:
            self._electron = electron_ui.ElectronHost()
            self._electron.died.connect(self._on_electron_died)
        if not self._electron.alive and not self._electron.start():
            return None
        return self._electron

    @Slot()
    def _on_electron_died(self) -> None:
        log.warning("Electron завершился — открытые в нём окна ответов закрыты, запускаю его заново")
        self._ask_items = None
        for window in list(self.answers.values()):
            window.close()
        self._electron_restarts = getattr(self, "_electron_restarts", 0) + 1
        if self._electron_restarts <= ELECTRON_RESTARTS:
            QTimer.singleShot(1000, self._restart_electron)

    def _restart_electron(self) -> None:
        if self._electron is not None and self._electron.start():
            self.overlay.resend()
            self._tray.resend()
            self.subject.resend()
            self.offer.resend()
            self.share.resend()
            self.notice.resend()
            self.mismatch.resend()
            self.update_card.resend()
            if not self.runtime["overlay_visible"]:
                self.overlay.setVisible(False)

    def open_chat(self) -> None:
        """Окно «спросить текстом»: вопрос, который программа не расслышала, или номер из банка ответов."""
        host = self._electron
        if host is not None and host.alive:
            host.allow_foreground()
            strings = {key: msg(f"chat.{key}") for key in
                       ("title", "placeholder", "placeholder_bank", "hint", "hint_plain", "bank", "nothing", "send")}
            strings["close"] = msg("answer.close")
            style = self.store.get()["overlay"]
            host.send({"type": "chat", "action": "open", "questions": self.pipeline.bank_questions(),
                       "strings": strings, "fontSize": style["font_size"], "style": electron_ui.style_of(style)})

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
            "lecture_start": msg("toolbar.lecture_start"), "lecture_stop": msg("toolbar.lecture_stop"),
            "draft": msg("toolbar.draft"),
            "no_preset": msg("tray.no_preset"), "subject": msg("toolbar.subject"),
            "subject_unset": msg("toolbar.subject_unset"), "subject_confirm": msg("toolbar.subject_confirm"),
            "subject_name": msg("toolbar.subject_name"), "subject_none": msg("subject.none"),
            "answers_on": msg("toolbar.answers_on"), "answers_off": msg("toolbar.answers_off"),
            "reopen": msg("toolbar.reopen", n="{n}"), "collapse": msg("toolbar.collapse"), "expand": msg("toolbar.expand"),
            "drag": msg("toolbar.drag"),
        }

    def _update_toolbar_menus(self, cfg: dict) -> None:
        presets = cfg["presets"]
        preset_items = [{"value": "", "label": msg("tray.no_preset"), "checked": not presets["active"]}]
        preset_items += [{"value": p["id"], "label": p["name"], "checked": p["id"] == presets["active"]}
                         for p in visible_presets(cfg)]
        provider_items = [{"value": name, "label": tr(label), "checked": name == provider(cfg),
                           "enabled": bool(resolve_api_key(cfg, name))} for name, label in PROVIDERS]
        self.overlay.set_menus({"preset": preset_items, "provider": provider_items})

    @Slot(str, str)
    def _on_picked(self, kind: str, value: str) -> None:
        cfg = self.store.get()
        if kind == "preset" and (not value or find_preset(cfg, value) is not None):
            self._pick_subject(value)
        elif kind == "provider" and value in PROVIDER_NAMES:
            self._set_setting("ai", "provider", value)

    # ---------- уроки по расписанию ----------

    @Slot(str, str)
    def _start_lesson(self, title: str, preset: str) -> None:
        cfg = self.store.get()
        recorder = self._lecture
        chosen = recorder is not None and recorder.confirmed  # предмет идущей записи человек выбрал сам — не меняем
        if preset != cfg["presets"]["active"] and not chosen and find_preset(cfg, preset) is not None:
            self._lesson_preset, self._lesson_active = cfg["presets"]["active"], preset
            self._activate(preset)
        self.start_lecture("schedule", title, preset)

    @Slot(str)
    def _stop_lesson(self, reason: str) -> None:
        # Без вопроса — только запись самого расписания: начатую рукой во время урока оно лишь останавливает
        self.stop_lecture(reason, self._lecture is not None and self._lecture.recording_id == self._scheduled)  # конспект прикрепится к предмету записи: он запомнен в ней
        previous, self._lesson_preset = self._lesson_preset, None
        cfg = self.store.get()
        if previous is not None and cfg["presets"]["active"] == self._lesson_active and (not previous or find_preset(cfg, previous) is not None):
            self._activate(previous)

    def _update_autostart(self, cfg: dict) -> None:
        if self._demo:  # задание Планировщика — одно на пользователя: пример без настроек удалил бы настоящее
            return
        section = cfg["schedule"]
        lessons = schedule.parse(section["lessons"])
        enabled = section["enabled"] and section["autostart"]

        def run() -> None:
            try:
                autostart.apply(lessons, enabled, section["join_before_min"])
            except Exception as e:
                log.exception("Не удалось обновить задание Планировщика Windows")
                self.lessons.notify.emit("Smart Overlay", msg("schedule.autostart_failed", error=e))

        threading.Thread(target=run, name="autostart", daemon=True).start()

    def _update_toolbar_glass(self) -> None:
        self.overlay.set_glass(self.store.get()["glass"]["enabled"], self.glass.active, self.glass.busy)

    def _with_answer(self, answer_id: int, method: str, *args) -> None:
        window = self.answers.get(answer_id)
        if window is not None:  # окно могли закрыть, пока ответ ещё печатался
            getattr(window, method)(*args)

    @Slot(int)
    def _on_answer_closed(self, answer_id: int) -> None:
        cancel_answer(answer_id)  # окно закрыли — генерация останавливается: закрытый ответ никто не прочитает — незачем тратить на него токены
        window = self.answers.pop(answer_id, None)
        if window is not None:
            self._closed_answers.append(window.snapshot())
            self.overlay.set_closed_answers(len(self._closed_answers))
            window.deleteLater()
        self._tray_rebuild.start()

    def _latest_answer(self) -> electron_ui.ElectronAnswer | None:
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
        cfg = self.store.get()
        ids = [""] + [p["id"] for p in visible_presets(cfg)]
        active = cfg["presets"]["active"]
        current = ids.index(active) if active in ids else 0
        self._pick_subject(ids[(current + 1) % len(ids)])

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
        # Галочка — как кнопка на панели: во время записи с выключенным «отвечать при записи»
        # ответов нет, хотя auto_answer включён; клик по «включённой» галочке выключал бы и его.
        self._add_check(menu, "tray.auto_answer", self._answers_on(cfg), lambda _on: self.toggle_answers())
        self._add_check(menu, "tray.screenshots", cfg["screenshot"]["enabled"],
                        lambda on: self._set_setting("screenshot", "enabled", on))
        self._add_check(menu, "tray.llm_check", cfg["detector"]["use_llm_check"],
                        lambda on: self._set_setting("detector", "use_llm_check", on))
        self._add_check(menu, "tray.context", cfg["files"]["enabled"],
                        lambda on: self._set_setting("files", "enabled", on))

        presets = menu.addMenu(msg("tray.preset"))
        group = QActionGroup(presets)
        for name, label in [("", msg("tray.no_preset"))] + [(p["id"], p["name"]) for p in visible_presets(cfg)]:
            action = presets.addAction(label)
            action.setCheckable(True)
            action.setChecked(name == cfg["presets"]["active"])
            action.setActionGroup(group)
            action.triggered.connect(lambda _checked=False, n=name: self._pick_subject(n))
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
        self._add_check(menu, "tray.lecture", self._lecture is not None, lambda _on: self.toggle_lecture())
        if self._lecture is not None:
            menu.addAction(msg("tray.lecture_mark"), self.mark_lecture)
            if self.telegram.can_draft(self._lecture.recording_id):
                menu.addAction(msg("tray.draft"), self.send_draft)
        menu.addAction(msg("tray.lecture_folder"), self.open_lectures_folder)
        self._add_glass_menu(menu, cfg)
        if self._closed_answers:
            menu.addAction(msg("tray.reopen"), self.reopen_answer)
        if self.answers:
            menu.addAction(msg("tray.close_answers", n=len(self.answers)), self.close_all_answers)
        menu.addSeparator()
        self.updates.add_menu(menu)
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
            "ask": self.ask_by_hotkey,
            "reopen": self.reopen_answer,
            "chat": self.open_chat,
            "clear": self.close_latest_answer,
            "pause": lambda: self.set_listening(not self.runtime["listening"]),
            "move": lambda: self.set_move_mode(not self.runtime["move_mode"]),
            "next_preset": self._next_preset,
            "switch_provider": self.switch_provider,
            "scroll_up": lambda: (window := self._latest_answer()) and window.scroll(-1),
            "scroll_down": lambda: (window := self._latest_answer()) and window.scroll(1),
            "settings": self.server.open_window,
            "lecture": self.toggle_lecture,
            "lecture_mark": self.mark_lecture,
            "quit": self._app.quit,
        }
        if name in actions:
            actions[name]()

    @Slot(str, str)
    def _on_status(self, text: str, kind: str) -> None:
        self.status = (text, kind)
        self.overlay.set_status(text, kind)
        if self._answers_shown is not None and self._answers_shown != self._answers_on(self.store.get()):
            self._update_answers_view()  # распознавание перешло на процессор — или вернулось на видеокарту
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

    # ---------- конспект урока ----------

    def _lecture_quiet(self, cfg: dict) -> bool:
        return self._lecture is not None and not cfg["lecture"]["answer_questions"]

    def _update_quiet(self, cfg: dict) -> None:
        """Пока дораспознаются последние фразы остановленного урока, на вопросы из него тоже не отвечаем."""
        self.pipeline.recording = self._lecture is not None or bool(self._draining)
        self.pipeline.lecture_quiet = self._lecture_quiet(cfg) or (
            bool(self._draining) and not cfg["lecture"]["answer_questions"])

    def toggle_lecture(self) -> None:
        if self._lecture is None:
            self.start_lecture()
        else:
            if self._meeting_present():
                self._meeting_declined = True  # не начинать заново, пока эта встреча идёт
            self.stop_lecture()

    # ---------- автоответы и автостарт записи ----------

    def _answers_on(self, cfg: dict) -> bool:
        return cfg["detector"]["auto_answer"] and not self._lecture_quiet(cfg) and not self.pipeline.answers_blocked()

    _answers_shown: bool | None = None

    def _update_answers_view(self, cfg: dict | None = None) -> None:
        self._answers_shown = self._answers_on(cfg or self.store.get())
        self.overlay.set_answers(self._answers_shown)

    def toggle_answers(self) -> None:
        """Кнопка автоответов: выключает то, что сейчас мешает или помогает отвечать (во время записи — своё)."""
        cfg = self.store.get()
        recording = self._lecture is not None
        if reason := self.pipeline.answers_blocked():
            self._on_status(msg(f"answers.blocked_{reason}"), "idle")
            QTimer.singleShot(8000, self.pipeline.refresh_status)
            self._update_answers_view(cfg)
            return
        if self._answers_on(cfg):
            change = (lambda c: c["lecture"].__setitem__("answer_questions", False)) if recording \
                else (lambda c: c["detector"].__setitem__("auto_answer", False))
        else:
            def change(c: dict) -> None:
                c["detector"]["auto_answer"] = True
                if recording:
                    c["lecture"]["answer_questions"] = True
        old, new = self.store.update(change)
        self._apply(old, new)

    @staticmethod
    def _meeting_present() -> bool:
        try:
            hwnd, minimized = lecture.find_meeting_window()
        except Exception:
            return False
        return bool(hwnd) or minimized

    def _watch_meeting(self) -> None:
        self._show_share()
        present = self._meeting_present()
        if not present:
            self._meeting_missing += 1
            if self._meeting_missing >= MEETING_GONE_CHECKS:
                self._meeting_declined = False
                self._meeting_doubts, self._meeting_window = 0, None
                self.offer.close()
                if self._auto_lecture and self._lecture is not None and self.lessons.current is None:
                    log.info("Встреча Teams закончилась — останавливаю запись конспекта")
                    self.stop_lecture("meeting_ended")
            return
        self._meeting_missing = 0
        self._follow_meeting()
        if (self.store.get()["lecture"]["auto_start"] and self.pipeline.role != autosetup.RECEIVE and self._lecture is None and not self._meeting_declined
                and self.lessons.current is None):
            log.info("Открыта встреча Teams — начинаю запись конспекта")
            self.start_lecture("auto")
        else:
            self._offer_recording()

    # ---------- «записать эту пару?» ----------

    _checking_meeting = False
    _meeting_window: int | None = None  # окно, про которое уже спрашивали Teams
    _meeting_doubts = 0
    _meeting_check_at = 0.0

    def _can_offer(self) -> bool:
        cfg = self.store.get()
        return (cfg["lecture"]["offer"] and not cfg["lecture"]["auto_start"] and cfg["whisper"]["role"] != autosetup.RECEIVE
                and self._lecture is None and not self._meeting_declined and not self._exiting
                and self.lessons.current is None and not self.offer.opened)

    def _offer_recording(self) -> None:
        """Открыто окно встречи: в фоне проверить, что человек уже на ней (экран входа и отдельное окно чата не
        считаются), — и предложить запись."""
        now = time.monotonic()
        if not self._can_offer() or self._checking_meeting:
            return
        hwnd, _ = lecture.find_meeting_window()
        if hwnd is None:  # свёрнуто: спросим, когда развернут
            return
        if hwnd != self._meeting_window:
            self._meeting_window, self._meeting_doubts, self._meeting_check_at = hwnd, 0, 0.0
        if now < self._meeting_check_at:
            return
        self._checking_meeting = True

        def check() -> None:
            joined = None
            try:
                joined = teams_ui.in_meeting([c for c in teams_ui.scan() if c.window == hwnd])
            except Exception:
                log.debug("Не удалось узнать, идёт ли встреча", exc_info=True)
            self.meeting_checked.emit(hwnd, joined)

        threading.Thread(target=check, name="meeting-check", daemon=True).start()

    @Slot(object, object)
    def _on_meeting_checked(self, hwnd: int, joined: bool | None) -> None:
        self._checking_meeting = False
        if hwnd != self._meeting_window or not self._meeting_present():
            return
        self._meeting_doubts += 1
        # Каждая проверка — секунда работы PowerShell: чем дольше это не встреча, тем реже спрашиваем
        self._meeting_check_at = time.monotonic() + min(5 * self._meeting_doubts, MEETING_RECHECK_S)
        if joined is False or joined is None and self._meeting_doubts < MEETING_DOUBTS or not self._can_offer():
            return
        self._show_offer(hwnd)

    def _show_offer(self, hwnd: int) -> None:
        self.share.close()  # вопрос о прошлой записи подождёт: пара уже идёт
        cfg, meeting = self.store.get(), self._meeting_name()
        hint = subjects.suggest(cfg, self._meetings, self._lesson_now(cfg), meeting)
        suggested = hint.preset["id"] if hint.preset else ""
        shown = visible_presets(cfg)
        several = len({p["group_name"] for p in shown if p["group_name"]}) > 1  # одна группа — повторять её незачем
        items = [{"value": "subject:" + p["id"], "label": p["name"], "suggested": p["id"] == suggested,
                  "note": msg(f"subject.{hint.source}") if p["id"] == suggested else p["group_name"] if several else ""}
                 for p in shown]
        items.sort(key=lambda item: not item["suggested"])
        buttons = [{"value": "later", "label": msg("offer.later")},
                   {"value": "subject:", "label": msg("offer.no_subject" if items else "offer.record"),
                    "primary": not items}]
        text = msg("offer.pick") if items else msg("offer.no_subjects")
        self.offer.open(msg("offer.title"), f"{meeting}. {text}" if meeting else text, buttons, msg("offer.later"),
                        cfg["overlay"], items, lecture.window_center(hwnd))

    @Slot(str)
    def _on_offer(self, value: str) -> None:
        if not value.startswith("subject:"):
            self._meeting_declined = True  # до конца этой встречи больше не спрашиваем
            return
        self.start_lecture("manual", subject=value.removeprefix("subject:"))
        self._auto_lecture = self._lecture is not None  # встреча кончится — запись остановится сама
        self._meeting_declined = self._lecture is None  # не началась: причина на экране, окно по кругу не показываем

    @staticmethod
    def _meeting_name() -> str:
        try:
            return lecture.meeting_name()
        except Exception:
            return ""

    def start_lecture(self, trigger: str = "manual", title: str = "", lesson_preset: str = "",
                      subject: str | None = None) -> None:
        """Единственный вход для всех способов начать запись: кнопка, клавиша и трей (manual), встреча Teams (auto),
        расписание (schedule, с пресетом урока). Запись начинается сразу, предмет спрашивается, когда она уже идёт, —
        если его не выбрали до начала (subject: id пресета, "" — без предмета)."""
        if self._exiting:  # выход ждёт последних фраз, а клавиши ещё работают
            return
        cfg = self.store.get()
        if self._lecture is not None:
            if trigger == "schedule":
                self._adopt_lecture(cfg, lesson_preset)
            return
        if cfg["whisper"]["role"] == autosetup.RECEIVE:
            self._on_status(msg("lecture.role_receive"), "idle")
            QTimer.singleShot(8000, self.pipeline.refresh_status)
            return
        if self._pipeline_held:  # урок важнее подбора: модель — по таблице, без теста
            self.fitting.interrupt()
            cfg = self.store.get()
        meeting = self._meeting_name()
        self._lesson_hint = lesson_preset or self._lesson_now(cfg)
        hint = subjects.suggest(cfg, self._meetings, self._lesson_hint, meeting)
        chosen = find_preset(cfg, subject) if subject else None
        if subject is not None and (chosen is not None or not subject):
            hint = subjects.Suggestion(chosen, "picked")
        title = title or meeting or (hint.preset["name"] if hint.preset else "") or msg("lecture.default_title")
        try:
            recorder = lecture.LectureRecorder(cfg, title, trigger=trigger, meeting=meeting,
                                               asr_model=self.pipeline.asr_model, asr_device=self.pipeline.asr_device)
        except Exception as e:
            log.exception("Не удалось начать запись урока")
            self._on_status(msg("lecture.failed", error=e), "error")
            return
        picked = hint.source == "picked"
        recorder.set_subject(hint.preset, "picked" if picked else "unconfirmed")
        self.offer.close()
        # Урок по расписанию может закончиться без человека у ПК: такой уходит без вопроса
        self.telegram.begin(recorder, ask=trigger != "schedule")
        self._lecture = recorder
        if trigger == "schedule":
            self._scheduled = recorder.recording_id
        if picked:
            self._meetings.remember(meeting, subject)
            self._activate(subject)
        self.telegram.refresh_notes()
        self._auto_lecture = trigger == "auto"
        self._update_quiet(cfg)
        self._update_answers_view(cfg)
        if not self.runtime["listening"]:
            self.set_listening(True)
        self._lecture_timer.start()
        self._update_lecture_view()
        started = msg("lecture.started_slides" if cfg["whisper"]["role"] == autosetup.SLIDES else "lecture.started")
        if cfg["detector"]["auto_answer"] and cfg["lecture"]["answer_questions"] \
                and self.pipeline.answers_blocked() == "recording":
            started += ". " + msg("answers.blocked_recording")
        self._on_status(started, "ok")
        self._tray_rebuild.start()
        if not picked:
            self._offer_subject(hint, accept=trigger == "schedule" and hint.source == "schedule")

    def _adopt_lecture(self, cfg: dict, lesson_preset: str) -> None:
        """Начался урок по расписанию, а запись уже идёт: дальше ею управляет расписание, предмет — урока."""
        recorder = self._lecture
        log.info("Урок по расписанию: запись уже идёт — продолжаю её")
        self._scheduled = recorder.recording_id
        self._auto_lecture = False
        self._lesson_hint = lesson_preset
        hint = subjects.suggest(cfg, self._meetings, lesson_preset, recorder.meeting)
        if hint.source != "schedule" or recorder.confirmed and recorder.preset_id == lesson_preset:
            return
        confirmed = recorder.confirmed  # выбрали сами — без ответа их выбор не меняем, только предлагаем
        if not confirmed:
            recorder.set_subject(hint.preset, "unconfirmed")
            self._update_lecture_view()
        self._offer_subject(hint, accept=not confirmed)

    # ---------- предмет записи ----------
    # Предмет записи и предмет быстрых ответов — одно и то же: выбрали один, меняется и другой.

    _choosing_subject = False
    _lesson_active = ""  # предмет, который включило расписание

    def _activate(self, preset_id: str) -> None:
        """Отвечать по этому предмету; записи не касается (её предмет уже выбран)."""
        if self.store.get()["presets"]["active"] == preset_id:
            return
        self._choosing_subject = True
        try:
            self._set_setting("presets", "active", preset_id)
        finally:
            self._choosing_subject = False

    def _pick_subject(self, preset_id: str) -> None:
        """Предмет выбрали на панели, в трее или клавишей."""
        self._activate(preset_id)
        self._record_active(self.store.get())

    def _record_active(self, cfg: dict) -> None:
        """Предмет сменили, пока идёт запись: он и у записи теперь такой."""
        recorder, preset_id = self._lecture, cfg["presets"]["active"]
        if recorder is None or recorder.confirmed and recorder.preset_id == preset_id:
            return
        self._subject_timer.stop()
        self.subject.close()
        recorder.set_subject(find_preset(cfg, preset_id), "picked")
        self._meetings.remember(recorder.meeting, preset_id)
        self._update_lecture_view()

    def _lesson_now(self, cfg: dict) -> str:
        """Пресет урока, который сейчас идёт по расписанию, — подсказка, даже если запись начали вручную."""
        if self.lessons.current is not None:
            return self.lessons.current.lesson.preset
        section = cfg["schedule"]
        due = schedule.due(schedule.parse(section["lessons"]), datetime.now(),
                           timedelta(minutes=section["join_before_min"]))
        return due[-1].lesson.preset if due else ""  # на стыке двух уроков — тот, что начинается

    def _offer_subject(self, hint: subjects.Suggestion, accept: bool = False, reason: str = "") -> None:
        """Окно выбора предмета. accept — если не ответят, предложенный предмет выберется сам."""
        self._subject_timer.stop()
        cfg = self.store.get()
        presets = visible_presets(cfg)
        if self._lecture is None or not presets:
            return
        self._offered = hint
        strings = {key: msg(f"subject.{key}") for key in ("title", "recording", "accept_in", "others", "none", "later")}
        self.subject.open(
            self._lecture.recording_id,
            [{"value": p["id"], "label": p["name"], "group": p["group_name"]} for p in presets],
            hint.preset["id"] if hint.preset else "", reason or msg(f"subject.{hint.source}"),
            SUBJECT_ACCEPT_S if accept else 0, strings, cfg["overlay"])
        if accept:
            self._subject_timer.start()

    def choose_subject(self) -> None:
        """Выбрать или сменить предмет идущей записи — с панели или из трея."""
        recorder = self._lecture
        if recorder is None or self.subject.recording == recorder.recording_id:
            return
        cfg = self.store.get()
        if recorder.confirmed:
            current = subjects.Suggestion(find_preset(cfg, recorder.preset_id), "picked")
            self._offer_subject(current, reason=msg("subject.current"))
        else:
            self._offer_subject(subjects.suggest(cfg, self._meetings, self._lesson_hint, recorder.meeting))

    @Slot(str, str)
    def _on_subject_picked(self, recording: str, preset_id: str) -> None:
        self._subject_timer.stop()
        recorder = self._lecture
        preset = find_preset(self.store.get(), preset_id)
        if recorder is None or recorder.recording_id != recording or preset_id and preset is None:
            return
        hint = self._offered
        agreed = preset is not None and hint is not None and hint.preset is not None and hint.preset["id"] == preset_id
        recorder.set_subject(preset, hint.source if agreed else "picked")
        self._meetings.remember(recorder.meeting, preset_id)
        self._activate(preset_id)
        self._update_lecture_view()

    @Slot()
    def _accept_subject(self) -> None:
        """На окно не ответили: предмет урока из расписания выбирается сам."""
        recorder, hint = self._lecture, self._offered
        if recorder is None or hint is None or self.subject.recording != recorder.recording_id:
            return
        self.subject.close()
        if hint.preset is not None and (preset := find_preset(self.store.get(), hint.preset["id"])) is not None:
            recorder.set_subject(preset, hint.source)
            self._activate(preset["id"])
            self._update_lecture_view()

    def _follow_meeting(self) -> None:
        """Название встречи узнали уже во время записи (начали раньше, чем зашли) или оно сменилось."""
        recorder = self._lecture
        if recorder is None:
            return
        first = not recorder.meeting
        if not recorder.set_meeting(self._meeting_name()):
            return
        if recorder.confirmed:
            if first and recorder.subject_source != "schedule":  # запоминаем только то, что выбрал человек
                self._meetings.remember(recorder.meeting, recorder.preset_id)
            return
        hint = subjects.suggest(self.store.get(), self._meetings, self._lesson_hint, recorder.meeting)
        if hint.preset is None or hint.preset["id"] == recorder.preset_id:
            return
        recorder.set_subject(hint.preset, "unconfirmed")
        self._update_lecture_view()
        if self.subject.recording == recorder.recording_id:
            self._offer_subject(hint)

    # ---------- конец записи ----------

    def stop_lecture(self, reason: str = "user", scheduled: bool = False) -> None:
        """Останавливает запись. Последние фразы ещё могут распознаваться: журнал закроется, когда они придут
        (_on_drained), — интерфейс всё это время работает, и можно начать новую запись."""
        recorder, self._lecture = self._lecture, None
        if recorder is None:
            return
        recorder.cut()
        if scheduled:
            self.telegram.queue.hold(recorder.recording_id, ask=False)
        elif reason != "app_exit" and self.telegram.queue.hold(recorder.recording_id) and self.telegram.sending:
            length = msg("share.length", time=lecture_notes.clock(recorder.elapsed), slides=recorder.slides)
            self._ask_share(recorder.recording_id, msg("share.text", title=recorder.title, length=length))
        self._subject_timer.stop()
        self.subject.close()
        self._lesson_hint = ""
        self._auto_lecture = False
        self._draining[recorder.recording_id] = (recorder, reason)
        self._update_quiet(self.store.get())
        self._update_answers_view()
        self._lecture_timer.stop()
        self._update_lecture_view()
        self._tray_rebuild.start()
        self._on_status(msg("lecture.building"), "busy")
        now = time.monotonic()
        self._drain_progress[recorder.recording_id] = (now, now, None)
        self._drain_timer.start()
        self.pipeline.drain(recorder.recording_id)

    # ---------- делиться ли конспектом ----------

    _scheduled = ""  # запись, которую начало или приняло расписание
    update_card = None

    def _ask_share(self, recording: str, text: str) -> None:
        if all(recording != waiting for waiting, _ in self._share_queue):
            self._share_queue.append((recording, text))
        self._show_share()

    def _show_share(self) -> None:
        """Карточки по центру — по одной: пока там другая, ждём (_watch_meeting зовёт нас снова)."""
        if self.share.opened or not self._share_queue or self._exiting or self.offer.opened \
                or self.update_card is not None and self.update_card.opened:
            return
        buttons = [{"value": "no", "label": msg("share.no")},
                   {"value": "yes", "label": msg("share.yes"), "primary": True}]
        self.share.open(msg("share.title"), self._share_queue[0][1], buttons, msg("share.later"),
                        self.store.get()["overlay"])

    @Slot(str)
    def _on_share(self, value: str) -> None:
        """Крестик — не ответ: запись не уходит и ждёт решения в настройках, а при следующем запуске спросим снова."""
        if not self._share_queue:
            return
        recording, _ = self._share_queue.pop(0)
        if value == "later":
            self._tray.showMessage("Smart Overlay", msg("share.left"))
        else:
            self.telegram.queue.share(recording, value == "yes")
        self._show_share()

    @Slot(str)
    def _on_share_decided(self, recording: str) -> None:
        shown = self._share_queue[0][0] if self._share_queue else ""
        self._share_queue = [entry for entry in self._share_queue if entry[0] != recording]
        if recording == shown:
            self.share.close()
        self._show_share()

    def _share_switched(self, on: bool) -> None:
        """Отправку включили или выключили: пока выключена, спрашивать не о чем."""
        if on:
            self._ask_waiting()
        else:
            self._share_queue = []
            self.share.close()

    @Slot()
    def _ask_waiting(self) -> None:
        for item in self.telegram.queue.waiting():
            date = datetime.fromtimestamp(item["added"]).strftime("%d.%m, %H:%M")
            self._ask_share(item["id"], msg("share.text", title=item["title"], length=msg("share.date", date=date)))

    def send_draft(self) -> None:
        """Промежуточный конспект: записанное до этой минуты бот пришлёт файлом в личку, урок пишется дальше."""
        recorder = self._lecture
        if recorder is not None and self.telegram.can_draft(recorder.recording_id) \
                and self.telegram.queue.draft(recorder.recording_id):
            self._on_status(msg("draft.sending"), "busy")

    @Slot(str)
    def _on_draft_done(self, error: str) -> None:
        self._on_status(msg("draft.failed", error=error) if error else msg("draft.sent"), "error" if error else "ok")
        QTimer.singleShot(8000, self.pipeline.refresh_status)

    def _follow_drain(self) -> None:
        """Раз в секунду: показать, сколько осталось распознать, и не ждать вечно."""
        now = time.monotonic()
        total = 0
        for recording in list(self._draining):
            started, moved, before = self._drain_progress[recording]
            left = self.pipeline.pending(recording)
            if before is None or left < before:
                moved = now
            self._drain_progress[recording] = (started, moved, left)
            if now - started > DRAIN_LIMIT_S or now - moved > DRAIN_STALL_S:
                self._on_drained(recording, late=True)
            else:
                total = max(total, left)  # очередь общая: позднему уроку ждать и фразы раннего
        if total:
            self._on_status(msg("lecture.draining", left=total), "busy")

    @Slot(object)
    def _on_drained(self, recording: str, late: bool = False) -> None:
        recorder, reason = self._draining.pop(recording, (None, ""))
        if recorder is None:
            return
        self._drain_progress.pop(recording, None)
        if not self._draining:
            self._drain_timer.stop()
        if late:
            log.warning("Конспект: последние фразы так и не распознались — собираю без них")
        self._on_status(msg("lecture.building"), "busy")
        cfg = self.store.get()
        self._update_quiet(cfg)
        if self._exiting:
            self._finish_at_exit(recorder, reason)
            return
        self._finishing[recording] = recorder
        threading.Thread(target=self._finish_lecture, args=(recorder, cfg, reason), name="lecture-notes",
                         daemon=True).start()

    def _finish_lecture(self, recorder: lecture.LectureRecorder, cfg: dict, reason: str) -> None:
        """В фоне: закрыть журнал, при желании получить выжимку, собрать конспект."""
        try:
            self.lecture_done.emit(*self._make_notes(recorder, cfg, reason))
        finally:
            self._finishing.pop(recorder.recording_id, None)

    def _make_notes(self, recorder: lecture.LectureRecorder, cfg: dict, reason: str) -> tuple[str, str, bool]:
        folder = recorder.stop(reason)
        self.telegram.finished(recorder.recording_id)
        notes: list[str] = []
        failed = False
        summary = None
        if cfg["lecture"]["ai_summary"]:
            limit = cfg["claude"]["daily_limit"]
            if provider(cfg) == "claude" and limit and self.usage.today("claude") >= limit:
                notes.append(msg("lecture.summary_limit", spent=format_cost(self.usage.today("claude"))))
                failed = True
            else:
                try:
                    summary = lecture_notes.summarize(cfg, lecture_notes.load(folder), self.usage.add)
                except Exception as e:
                    log.exception("Конспект: выжимка не получилась")
                    notes.append(msg("lecture.summary_failed", error=str(e)[:200]))
                    failed = True
        try:
            path = lecture_notes.build(folder, summary)
        except Exception as e:
            log.exception("Конспект: не удалось собрать")
            return "", msg("lecture.failed", error=e), True
        try:
            if name := self._attach_to_preset(folder, recorder.preset_id):
                notes.insert(0, msg("lecture.attached", preset=name))
        except Exception as e:
            log.exception("Конспект: не удалось прикрепить к пресету")
            notes.append(msg("lecture.attach_failed", error=str(e)[:200]))
            failed = True
        return str(path), " ".join(notes), failed

    def _finish_at_exit(self, recorder: lecture.LectureRecorder, reason: str) -> None:
        """Программа закрывается: конспект без выжимки, чтобы не задерживать выход."""
        try:
            folder = recorder.stop(reason)
            lecture_notes.build(folder)
            self._attach_to_preset(folder, recorder.preset_id, apply=False)
        except Exception:
            log.exception("Конспект: не удалось собрать при выходе")

    def _attach_to_preset(self, folder, preset_id: str, apply: bool = True) -> str:
        """Конспект — в файлы пресета, выбранного предметом записи. Возвращает название пресета; пусто — прикреплять не
        нужно или не к чему (пресет удалили, пока шёл урок)."""
        cfg = self.store.get()
        preset = find_preset(cfg, preset_id)
        if preset is None or not cfg["lecture"]["attach_to_preset"]:
            return ""
        summary_path = folder / lecture_notes.SUMMARY_NAME
        summary = summary_path.read_text(encoding="utf-8") if summary_path.exists() else ""
        notes = lecture_notes.load(folder)
        if not notes.phrases:  # одни слайды: в контексте вопроса от них нет толку
            return ""
        text = lecture_notes.render_context(notes, summary)
        name = msg("lecture.file_name", date=notes.wall[:16].replace("T", " ").replace(":", "-"))
        entry = context_files.store_upload(name, text.encode("utf-8"))
        entry["recording"] = notes.recording_id  # по нему узнаём этот урок среди конспектов группы

        def add(cfg: dict) -> None:
            target = find_preset(cfg, preset_id)
            if target is not None and all(f["id"] != entry["id"] for f in target["files"]):
                target["files"] = [*target["files"], entry]

        old, new = self.store.update(add)
        if apply:
            self.settings_changed.emit(old, new)  # применится в GUI-потоке
        log.info("Конспект прикреплён к пресету «%s»: %s", preset["name"], name)
        return preset["name"]

    def _recover_lectures(self) -> None:
        """В фоне при запуске: записи, которые оборвались вместе с программой, — в конспекты."""
        names = []
        for folder in lecture.unfinished(lecture.lectures_root(self.store.get())):
            try:
                if not lecture_notes.recover(folder):
                    continue
                notes = lecture_notes.load(folder)
                names.append(notes.title or folder.name)
                log.info("Восстановлен конспект прерванной записи: %s", folder)
                if notes.phrases:
                    self._attach_to_preset(folder, notes.preset_id)
            except Exception:
                log.exception("Не удалось восстановить конспект %s", folder)
        self.telegram.queue.wake()  # прерванные записи теперь закрыты — их можно отправлять
        if self.telegram.sending:
            self.share_waiting.emit()
        if names:
            self.lectures_recovered.emit(", ".join(names[:3]) + ("…" if len(names) > 3 else ""))

    @Slot(str, str, bool)
    def _on_lecture_done(self, path: str, note: str, failed: bool) -> None:
        if not path:
            self._on_status(note, "error")
            return
        self._on_status(msg("lecture.saved") + (f" {note}" if note else ""), "error" if failed else "ok")
        if self.store.get()["lecture"]["open_when_done"]:
            try:
                os.startfile(path)
            except OSError:
                log.exception("Не удалось открыть конспект")
        QTimer.singleShot(10_000, self.pipeline.refresh_status)
        self._check_setup()  # распознавание могло не успевать за этим уроком

    def mark_lecture(self) -> None:
        recorder = self._lecture
        if recorder is None:
            self._on_status(msg("lecture.not_recording"), "idle")
            QTimer.singleShot(4000, self.pipeline.refresh_status)
            return
        threading.Thread(target=recorder.mark, name="lecture-mark", daemon=True).start()  # снимок экрана — не в GUI
        self._on_status(msg("lecture.marked", n=recorder.marks + 1), "ok")

    @Slot(str, float, float, object)
    def _on_phrase(self, text: str, started: float, ended: float, quality: tuple[float, float] | None) -> None:
        self._last_speech = time.monotonic()
        # Остановленная запись сама отберёт фразы, сказанные до «Стоп», а новая — после её начала
        recorders = [recorder for recorder, _ in self._draining.values()]
        for recorder in [*recorders, self._lecture] if self._lecture is not None else recorders:
            recorder.phrase(text, started, ended, quality=quality)

    def _update_lecture_view(self) -> None:
        recorder = self._lecture
        text = ""
        if recorder is not None:
            text = lecture_notes.clock(recorder.elapsed)
            if recorder.elapsed < 3600:
                text = text[3:]
        info = ""
        if recorder is not None:
            info = msg("toolbar.lecture_info", slides=recorder.slides, marks=recorder.marks)
            if recorder.meeting_hidden:
                info += msg("toolbar.lecture_hidden")
            elif not recorder.sharing:
                info += msg("toolbar.lecture_no_share")
        cfg = self.store.get()
        self.overlay.set_lecture(recorder is not None, text, info, self._answers_on(cfg),
                                 recorder is not None and bool(self.telegram.can_draft(recorder.recording_id)))
        if recorder is not None:
            self.overlay.set_subject(recorder.subject_name, recorder.confirmed)

        self._update_notice(recorder)

    _notice_kind = ""
    _notice_closed = ""  # что закрыли крестиком: снова — только когда это кончится и начнётся заново

    def _update_notice(self, recorder: lecture.LectureRecorder | None) -> None:
        """«Слайды не сохраняются»: Teams свернули во время демонстрации или он на незнакомом языке."""
        kind = "" if recorder is None else "hidden" if recorder.share_hidden else \
            "language" if recorder.unknown_language else ""
        if kind != self._notice_closed:
            self._notice_closed = ""
        wanted = "" if self._notice_closed else kind
        if wanted == self._notice_kind:
            return
        self._notice_kind = wanted
        if not wanted:
            self.notice.close()
            return
        buttons = [{"value": "restore", "label": msg("notice.restore"), "primary": True}] if wanted == "hidden" \
            else [{"value": "ok", "label": msg("notice.ok")}]
        self.notice.open(msg("notice.no_slides"), msg(f"notice.{wanted}"), buttons, msg("answer.close"),
                         self.store.get()["overlay"])

    @Slot(str)
    def _on_notice(self, value: str) -> None:
        self._notice_closed, self._notice_kind = self._notice_kind, ""
        if value == "restore":
            lecture.restore_meeting()

    def open_lectures_folder(self) -> None:
        folder = lecture.lectures_root(self.store.get())
        try:
            folder.mkdir(parents=True, exist_ok=True)
            os.startfile(folder)
        except OSError:
            log.exception("Не удалось открыть папку конспектов")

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

    def _finish_lectures_at_exit(self) -> None:
        """Выход посреди урока или пока собирается конспект: дождаться последних фраз (недолго) и собрать."""
        self.stop_lecture("app_exit")
        deadline = time.monotonic() + EXIT_DRAIN_S
        while self._draining and time.monotonic() < deadline:
            QCoreApplication.processEvents()  # фразы приходят сигналами, а цикл событий уже остановлен
            time.sleep(0.02)
        for recording in list(self._draining):
            self._on_drained(recording, late=True)
        for recorder in list(self._finishing.values()):  # поток ждёт выжимку — её уже не будет
            self._finish_at_exit(recorder, "user")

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
        self._exiting = True
        self.updates.stop()
        self._meeting_timer.stop()
        self.lessons.stop()
        self.fitting.cancel()
        for window in list(self.answers.values()):
            window.hide()
        self._finish_lectures_at_exit()  # может занять до минуты — панель показывает, сколько осталось
        self.telegram.stop()  # недосланное уйдёт при следующем запуске
        self.overlay.hide()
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
