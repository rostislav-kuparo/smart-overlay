"""Обновление в интерфейсе: когда подтверждается запуск, что говорится человеку, что есть в меню."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QObject, Signal  # noqa: E402
from PySide6.QtWidgets import QApplication, QMenu  # noqa: E402

from smart_overlay import update_link  # noqa: E402
from smart_overlay.i18n import set_language  # noqa: E402


class FakeUpdater:
    def __init__(self):
        self.calls, self.failure, self.reason = [], None, ""
        self.info = {"managed": True, "version": "1.0.0", "latest": "", "available": False, "stage": "idle", "pending": "",
                     "progress": 0, "error": "", "bad": False, "blocked": "", "url": "https://example"}

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.calls.append(name)

    def take_failure(self):
        return self.failure

    def install_now(self):
        return self.reason

    def state(self):
        return self.info


@pytest.fixture
def made():
    app = QApplication.instance() or QApplication([])
    set_language("ru")
    updater, said, quits, healthy = FakeUpdater(), [], [], [False]
    link = update_link.UpdateLink(lambda: {}, lambda: "", lambda: healthy[0], said.append, lambda: quits.append(1), updater)
    link._health.stop()
    yield link, updater, said, quits, healthy
    link.stop()
    del app


def labels(link) -> list[str]:
    menu = QMenu()
    link.add_menu(menu)
    return [a.text() for a in menu.actions()]


def test_start_is_confirmed_only_after_windows_work_for_a_while(made):
    link, updater, said, _, healthy = made
    updater.failure = {"version": "1.1.0", "reason": "exit 1", "at": ""}
    for ok in [False] * 20 + [True] * 9 + [False] + [True] * 9:
        healthy[0] = ok
        link._check_health()
    assert updater.calls == []
    link._check_health()
    assert updater.calls == ["confirm", "start"]
    assert len(said) == 1 and "1.1.0" in said[0]


def test_menu_offers_what_is_possible(made):
    link, updater, *_ = made
    assert labels(link) == []
    updater.info.update(latest="1.1.0", available=True)
    assert labels(link) == ["Скачать версию 1.1.0"]
    updater.info.update(bad=True)
    assert labels(link) == ["Ещё раз попробовать версию 1.1.0"]
    updater.info.update(bad=False, pending="1.1.0")
    assert labels(link) == ["Обновить до 1.1.0"]
    updater.info.update(pending="", managed=False)  # папка с git
    assert labels(link) == ["Вышла версия 1.1.0…"]


def test_notice_once_and_not_during_lesson(made):
    link, updater, said, *_ = made
    updater.info.update(latest="1.1.0", available=True, pending="1.1.0", blocked="lesson")
    link._tell()
    assert said == []
    updater.info["blocked"] = ""
    link._tell()
    link._tell()
    assert len(said) == 1


class FakeCard(QObject):
    clicked = Signal(str)

    def __init__(self):
        super().__init__()
        self.shown, self.opened = [], False

    def open(self, title, text, buttons, close, style):
        self.shown.append((title, text, [b["value"] for b in buttons]))
        self.opened = True

    def close(self):
        self.opened = False

    def press(self, value):
        self.close()
        self.clicked.emit(value)


@pytest.fixture
def carded(made):
    old, updater, said, quits, _ = made
    card, meeting = FakeCard(), [False]
    link = update_link.UpdateLink(lambda: {"overlay": {}}, lambda: "", lambda: True, said.append,
                                  lambda: quits.append(1), updater, card=card, in_meeting=lambda: meeting[0])
    link._health.stop()
    yield link, updater, said, quits, card, meeting
    link.stop()


def test_window_offers_the_downloaded_version_once(carded):
    link, updater, said, quits, card, _ = carded
    updater.info.update(latest="1.1.0", available=True, stage="downloading")
    link.changed.emit()
    assert not card.shown  # ещё качается
    updater.info.update(pending="1.1.0", stage="ready")
    link.changed.emit()
    title, text, buttons = card.shown[0]
    assert "1.1.0" in title and buttons == ["later", "install"] and not said
    card.press("later")
    link._tell()
    assert len(card.shown) == 1 and not quits
    card.clicked.emit("install")
    assert quits == [1]


def test_window_waits_for_the_end_of_the_class(carded):
    link, updater, _, _, card, meeting = carded
    updater.info.update(latest="1.1.0", available=True, pending="1.1.0")
    meeting[0] = True
    link._tell()
    assert not card.shown
    meeting[0] = False
    link._tell()
    assert card.opened
    updater.info["blocked"] = "recording"  # запись началась, пока окошко открыто
    link._tell()
    assert not card.opened
    updater.info["blocked"] = ""
    link._tell()
    assert len(card.shown) == 2


def test_window_when_it_cannot_install_itself(carded, monkeypatch):
    link, updater, said, _, card, _ = carded
    pages = []
    monkeypatch.setattr(update_link.webbrowser, "open", pages.append)
    updater.info.update(latest="1.1.0", available=True)
    link._tell()
    assert card.shown[-1][2] == ["later", "download"]
    card.press("download")
    assert "check_now" in updater.calls
    updater.info.update(latest="1.2.0", managed=False)
    link._tell()
    card.press("page")
    assert pages == ["https://example"]
    updater.info.update(managed=True, pending="1.2.0")
    updater.reason = "recording"
    link._tell()
    card.press("install")
    assert len(said) == 1
    link._tell()
    assert card.opened  # предложим снова, когда будет можно


@pytest.mark.parametrize("reason", ["recording", "notes", "sending", "setup", "bank", "lesson", "nothing"])
def test_button_explains_why_not_now(made, reason):
    link, updater, said, quits, _ = made
    updater.reason = reason
    link.install()
    assert len(said) == 1 and not quits
    updater.reason = ""
    link.install()
    assert quits == [1]


def test_card_waits_while_another_question_is_there(made):
    from unittest.mock import MagicMock

    link, updater, *_ = made
    busy = [True]
    link._card, link._occupied = MagicMock(opened=False), lambda: busy[0]
    link._config = lambda: {"overlay": {}}
    updater.info |= {"pending": "1.1.0"}
    link._tell()
    link._card.open.assert_not_called()
    busy[0] = False
    link._tell()
    link._card.open.assert_called_once()
