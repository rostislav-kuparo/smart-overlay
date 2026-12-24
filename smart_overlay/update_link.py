"""Обновление в интерфейсе: окошко «Вышла версия…», пункт в меню трея, уведомления, кнопка «Обновить» и подтверждение удачного запуска.

Само обновление — в updater.py (без Qt), переключение версий — в launcher.py. Здесь — только то, что связывает их
с окнами программы. Controller создаёт UpdateLink, а решения «занято» и «работает» отдаёт ему функциями.
"""

import logging
import webbrowser
from collections.abc import Callable

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtWidgets import QMenu

from . import __version__, launcher
from .i18n import T, tr
from .updater import Updater, managed_root

log = logging.getLogger(__name__)

HEALTHY_TICKS = 10  # столько секунд подряд окна должны работать, чтобы версия считалась запустившейся
NOTICE_MS = 60_000

TEXTS = {
    "ready": T("Версия {v} скачана и поставится при следующем запуске. Обновить сейчас можно из меню значка в трее.",
               "Версію {v} завантажено, вона встановиться під час наступного запуску. Оновити зараз можна з меню "
               "значка у треї.",
               "Version {v} is downloaded and will be installed at the next start. You can update now from the tray menu."),
    "found": T("Вышла версия {v}.", "Вийшла версія {v}.", "Version {v} is out."),
    "title": T("Вышла версия {v}", "Вийшла версія {v}", "Version {v} is out"),
    "card_ready": T("Она уже скачана. Программа закроется и через несколько секунд откроется обновлённой, настройки "
                    "сохранятся. «Позже» — поставится сама при следующем запуске.",
                    "Її вже завантажено. Програма закриється й за кілька секунд відкриється оновленою, налаштування "
                    "збережуться. «Пізніше» — встановиться сама під час наступного запуску.",
                    "It is already downloaded. The app will close and reopen updated in a few seconds; your settings stay. "
                    "Choose “Later” and it installs itself at the next start."),
    "card_found": T("Автоматическая загрузка выключена. Скачать сейчас?",
                    "Автоматичне завантаження вимкнено. Завантажити зараз?",
                    "Automatic downloads are off. Download it now?"),
    "card_page": T("Эта копия программы сама не обновляется. Новую версию можно скачать на странице релиза.",
                   "Ця копія програми сама не оновлюється. Нову версію можна завантажити на сторінці релізу.",
                   "This copy doesn't update itself. Get the new version from the release page."),
    "do_install": T("Обновить и перезапустить", "Оновити й перезапустити", "Update and restart"),
    "do_download": T("Скачать", "Завантажити", "Download"),
    "do_page": T("Открыть страницу", "Відкрити сторінку", "Open the page"),
    "later": T("Позже", "Пізніше", "Later"),
    "rolled_back": T("Версия {v} не запустилась, поэтому вернулась прежняя — {old}.",
                     "Версія {v} не запустилася, тому повернулася попередня — {old}.",
                     "Version {v} did not start, so the previous one, {old}, is back."),
    "install": T("Обновить до {v}", "Оновити до {v}", "Update to {v}"),
    "download": T("Скачать версию {v}", "Завантажити версію {v}", "Download version {v}"),
    "page": T("Вышла версия {v}…", "Вийшла версія {v}…", "Version {v} is out…"),
    "retry": T("Ещё раз попробовать версию {v}", "Ще раз спробувати версію {v}", "Try version {v} again"),
    "recording": T("Сейчас идёт запись — обновлю, когда она закончится.", "Зараз триває запис — оновлю, коли він "
                   "закінчиться.", "Recording is in progress. Update after it ends."),
    "notes": T("Собирается конспект урока — попробуйте через минуту.", "Складається конспект уроку — спробуйте за "
               "хвилину.", "Lecture notes are being built. Try again in a minute."),
    "sending": T("Лекция отправляется в группу — попробуйте позже.", "Лекція надсилається до групи — спробуйте "
                 "пізніше.", "A lecture is being sent to the group. Try again later."),
    "lesson": T("Скоро или уже идёт урок по расписанию — обновите после него.", "Незабаром або вже йде урок за "
                "розкладом — оновіть після нього.", "A scheduled lesson is close or in progress. Update after it."),
    "setup": T("Сейчас скачивается или подбирается модель — попробуйте, когда закончится.", "Зараз завантажується або "
               "добирається модель — спробуйте, коли закінчиться.",
               "A speech model is being downloaded or tested. Try again when it's done."),
    "bank": T("Сейчас готовятся ответы банка — попробуйте, когда закончится.", "Зараз готуються відповіді банку — "
              "спробуйте, коли закінчиться.", "Answer bank answers are being prepared. Try again when they're done."),
    "nothing": T("Обновление уже не нужно.", "Оновлення вже не потрібне.", "Nothing to install any more."),
}


def _text(key: str, **values) -> str:
    return tr(TEXTS[key]).format(**values)


class UpdateLink(QObject):
    changed = Signal()  # пересобрать меню трея

    def __init__(self, get_config: Callable[[], dict], busy: Callable[[], str], healthy: Callable[[], bool],
                 notify: Callable[[str], None], quit_app: Callable[[], None], updater: Updater | None = None,
                 card=None, in_meeting: Callable[[], bool] = lambda: False,
                 occupied: Callable[[], bool] = lambda: False):
        """card — окошко ElectronCard с предложением обновиться; без него — уведомление Windows. in_meeting — открыта ли
        встреча: поверх неё окошко не показываем, даже если запись не идёт. occupied — на его месте уже другой вопрос."""
        super().__init__()
        self._card, self._in_meeting, self._config = card, in_meeting, get_config
        self._occupied = occupied
        if card is not None:
            card.clicked.connect(self._on_card)
            self.changed.connect(self._tell)  # скачалось — говорим сразу, а не через минуту
        self._healthy, self._notify, self._quit = healthy, notify, quit_app

        def lessons() -> list[dict]:
            section = get_config()["schedule"]
            return section["lessons"] if section["enabled"] else []

        self.updater = updater or Updater(
            __version__, managed_root(), busy=busy, lessons=lessons,
            auto=lambda: get_config().get("updates", {}).get("auto", True), on_change=self.changed.emit)
        self._good = 0
        self._told = ""
        self._health = QTimer(self, interval=1000)
        self._health.timeout.connect(self._check_health)
        self._health.start()
        self._notice = QTimer(self, interval=NOTICE_MS)
        self._notice.timeout.connect(self._tell)

    def stop(self) -> None:
        self._health.stop()
        self._notice.stop()
        self.updater.stop()

    def _check_health(self) -> None:
        self._good = self._good + 1 if self._healthy() else 0
        if self._good < HEALTHY_TICKS:
            return
        self._health.stop()
        try:
            self.updater.confirm()
            if failure := self.updater.take_failure():
                self._notify(_text("rolled_back", v=failure["version"], old=__version__))
        except (OSError, launcher.LaunchError, KeyError):
            log.exception("Обновление: не удалось подтвердить запуск")
        self.updater.start()
        self._notice.start()

    def _tell(self) -> None:
        """Один раз за запуск о каждой версии — и не во время урока."""
        state = self.updater.state()
        version = state["pending"] or (state["latest"] if state["available"] and not state["bad"] else "")
        key = "ready" if state["pending"] else "found"
        if self._card is not None and self._card.opened:
            if state["blocked"] or self._in_meeting():  # началась пара — убираем с экрана и предложим после неё
                self._card.close()
                self._told = ""
            return
        if not version or self._told == key + version or state["blocked"]:
            return
        if key == "found" and state["managed"] and state["stage"] in ("downloading", "paused"):
            return  # скажем, когда скачается
        if self._card is None:
            self._notify(_text(key, v=version))
        elif self._in_meeting() or self._occupied():
            return
        else:
            action = "install" if state["pending"] else \
                "page" if not state["managed"] or state["error"] == "launcher" else "download"
            text = {"install": "card_ready", "page": "card_page", "download": "card_found"}[action]
            self._card.open(
                _text("title", v=version), _text(text),
                [{"value": "later", "label": _text("later"), "primary": False},
                 {"value": action, "label": _text("do_" + action), "primary": True}],
                _text("later"), self._config()["overlay"])
        self._told = key + version

    def _on_card(self, value: str) -> None:
        if value == "install":
            self.install()
        elif value == "download":
            self.updater.check_now(download_too=True)
        elif value == "page":
            webbrowser.open(self.updater.state()["url"])

    def add_menu(self, menu: QMenu) -> None:
        state = self.updater.state()
        version = state["pending"] or state["latest"]
        if state["pending"]:
            menu.addAction(_text("install", v=version), self.install)
        elif not state["available"]:
            return
        elif not state["managed"] or state["error"] == "launcher":
            menu.addAction(_text("page", v=version), lambda: webbrowser.open(state["url"]))
        elif state["bad"]:
            menu.addAction(_text("retry", v=version), lambda: self.updater.retry_bad(version))
        elif state["stage"] != "downloading":
            menu.addAction(_text("download", v=version), lambda: self.updater.check_now(download_too=True))

    def install(self) -> None:
        if reason := self.updater.install_now():
            self._notify(_text(reason))
            self._told = ""  # сейчас нельзя — предложим ещё раз, когда будет можно
        else:
            self._quit()
