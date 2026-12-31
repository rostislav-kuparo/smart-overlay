"""Окно ответа на Electron со стороны Python: какие команды уходят в Electron и какие сигналы приходят обратно."""

from smart_overlay import electron_ui


class FakeHost:
    def __init__(self):
        self.sent: list[dict] = []
        self.forgotten: list[int] = []

    def send(self, message: dict) -> None:
        self.sent.append(message)

    def forget(self, answer_id: int) -> None:
        self.forgotten.append(answer_id)


def make_window(monkeypatch, other=("claude", "Claude")):
    monkeypatch.setattr(electron_ui, "to_physical", lambda x, y: (x * 2, y * 2))
    monkeypatch.setattr(electron_ui, "from_physical", lambda x, y: (x // 2, y // 2))
    host = FakeHost()
    window = electron_ui.ElectronAnswer(host, 7, {
        "question": "Что такое поток?", "meta": "12:00 · пресет", "other": other, "strings": {"copy": "Копировать"},
        "style": {"font_size": 11, "opacity": 1.0, "exclude_from_capture": True}, "max_ratio": 0.6,
    })
    return host, window


def test_open_sends_physical_position_and_reask_name(monkeypatch):
    host, window = make_window(monkeypatch)
    window.place(100, 50, 600, 0)
    window.show()
    opened = host.sent[0]
    assert opened["type"] == "open" and opened["id"] == 7
    assert (opened["x"], opened["y"], opened["width"], opened["height"]) == (200, 100, 600, 0)
    assert opened["reask"] == "Claude"


def test_signals_from_electron(monkeypatch):
    host, window = make_window(monkeypatch)
    got = []
    window.moved.connect(lambda x, y: got.append(("moved", x, y)))
    window.resized.connect(lambda x, y, w, h: got.append(("resized", x, y, w, h)))
    window.reask_requested.connect(lambda number, name: got.append(("reask", number, name)))
    window.closed.connect(lambda number: got.append(("closed", number)))
    window.handle({"type": "moved", "id": 7, "x": 400, "y": 200})
    window.handle({"type": "resized", "id": 7, "x": 400, "y": 200, "width": 500, "height": 300})
    window.handle({"type": "reask", "id": 7})
    window.handle({"type": "closed", "id": 7})
    window.handle({"type": "closed", "id": 7})  # второй раз — уже ничего
    assert got == [("moved", 200, 100), ("resized", 200, 100, 500, 300), ("reask", 7, "claude"), ("closed", 7)]
    assert host.forgotten == [7]


def test_closed_window_sends_nothing_more(monkeypatch):
    host, window = make_window(monkeypatch, other=None)
    window.show()
    window.close()
    window.append("ещё текст")
    assert [m["type"] for m in host.sent] == ["open", "close"]
    assert host.sent[0]["reask"] is None


def test_closed_window_comes_back_with_its_text_place_and_color(monkeypatch):
    host, window = make_window(monkeypatch)
    window._fields["color"] = 3
    window.place(100, 50, 600, 0)
    window.show()
    window.append("первая ")
    window.append("половина")
    window.handle({"type": "moved", "id": 7, "x": 400, "y": 200})
    window.handle({"type": "closed", "id": 7})
    saved = window.snapshot()
    assert saved["text"] == "первая половина" and not saved["finished"]

    again = electron_ui.ElectronAnswer(host, 8, saved["fields"])
    again.place(*saved["place"])
    host.sent.clear()
    again.restore(saved)
    opened, text, end = host.sent
    assert (opened["id"], opened["x"], opened["y"], opened["color"], opened["restored"]) == (8, 400, 200, 3, True)
    assert text["text"] == "первая половина"
    assert end["type"] == "finish" and end["stopped"] is True
    assert not again.snapshot()["finished"]  # закрыли и вернули ещё раз — ответ всё так же оборван


def test_finished_and_failed_answers_come_back_as_they_were(monkeypatch):
    for end, expected in (("finish", {"type": "finish", "usage": "10 ток.", "stopped": False}),
                          ("fail", {"type": "fail", "error": "10 ток."})):
        host, window = make_window(monkeypatch)
        window.append("ответ")
        getattr(window, end)("10 ток.")
        saved = window.snapshot()
        host.sent.clear()
        electron_ui.ElectronAnswer(host, 8, saved["fields"]).restore(saved)
        assert host.sent[-1] == {**expected, "id": 8}


def test_open_windows_get_different_colors():
    used, last = [], -1
    for _ in range(electron_ui.ANSWER_COLORS):
        last = electron_ui.free_color(used, last)
        used.append(last)
    assert sorted(used) == list(range(electron_ui.ANSWER_COLORS))
    used.remove(2)
    assert electron_ui.free_color(used, last) == 2  # освободился только этот


# ---------- панель инструментов, трей, стекло ----------

import pytest  # noqa: E402
from PySide6.QtCore import QObject, Signal  # noqa: E402


class EventHost(FakeHost):
    """Хост с сигналом событий, как у ElectronHost."""

    class _Signals(QObject):
        event = Signal(dict)

    def __init__(self):
        super().__init__()
        self._signals = self._Signals()
        self.event = self._signals.event


@pytest.fixture
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


OVERLAY_CFG = {"x": 10, "y": 20, "position": "custom", "margin": 24, "click_through": False,
               "collapsed": False, "font_size": 11, "opacity": 0.9, "exclude_from_capture": True, "translucent": True, "bar_width": 500,
               "drawer_height": 0}


def test_status_sends_state_once_per_loop_and_routes_buttons(qapp, monkeypatch):
    monkeypatch.setattr(electron_ui, "to_physical", lambda x, y: (x * 2, y * 2))
    monkeypatch.setattr(electron_ui, "from_physical", lambda x, y: (x // 2, y // 2))
    host = EventHost()
    status = electron_ui.ElectronStatus(host, OVERLAY_CFG, {"pause": "Пауза"})
    status.set_status("Слушаю", "ok")
    status.set_provider("Claude")
    status.set_preset("Укр Мова")
    qapp.processEvents()
    states = [m for m in host.sent if m["type"] == "status"]
    assert len(states) == 1  # три изменения — одна отправка
    state = states[0]["state"]
    assert (state["text"], state["kind"], state["provider"], state["preset"]) == ("Слушаю", "ok", "Claude", "Укр Мова")
    assert state["place"] == {"position": "custom", "x": 20, "y": 40, "margin": 24}
    assert state["size"] == {"width": 500, "height": 0}

    clicks = []
    status.resized.connect(lambda w, h: clicks.append(("resized", w, h)))
    status.glass_clicked.connect(lambda: clicks.append("glass"))
    status.settings_clicked.connect(lambda: clicks.append("settings"))
    status.moved.connect(lambda x, y: clicks.append(("moved", x, y)))
    host.event.emit({"type": "status_action", "action": "glass"})
    host.event.emit({"type": "status_action", "action": "settings"})
    host.event.emit({"type": "status_action", "action": "rm -rf"})  # неизвестное — ничего
    host.event.emit({"type": "status_moved", "x": 100, "y": 60})
    host.event.emit({"type": "status_bounds", "x": 100, "y": 60, "width": 400, "height": 80})
    host.event.emit({"type": "status_resized", "width": 620, "height": 300})
    assert clicks == ["glass", "settings", ("moved", 50, 30), ("resized", 620, 300)]
    assert status.frameGeometry().left() == 50 and status.frameGeometry().top() == 30


def test_tray_menu_serialized_and_clicks_trigger_actions(qapp):
    from PySide6.QtGui import QActionGroup
    from PySide6.QtWidgets import QMenu
    host = EventHost()
    tray = electron_ui.ElectronTray(host, electron_ui.Path("icon.ico"))
    menu = QMenu()
    fired = []
    menu.addAction("Настройки…", lambda: fired.append("settings"))
    menu.addSeparator()
    listen = menu.addAction("Слушать")
    listen.setCheckable(True)
    listen.setChecked(True)
    listen.triggered.connect(lambda on: fired.append(("listen", on)))
    presets = menu.addMenu("Пресет")
    group = QActionGroup(presets)
    for name in ("A", "B"):
        action = presets.addAction(name)
        action.setCheckable(True)
        action.setActionGroup(group)
        action.triggered.connect(lambda _=False, n=name: fired.append(("preset", n)))
    tray.setContextMenu(menu)
    items = host.sent[-1]["items"]
    assert items[0] == {"id": 0, "label": "Настройки…", "enabled": True}
    assert items[1] == {"type": "separator"}
    assert items[2]["type"] == "checkbox" and items[2]["checked"] is True
    assert [i["type"] for i in items[3]["submenu"]] == ["radio", "radio"]
    host.event.emit({"type": "tray_click", "id": 0})
    host.event.emit({"type": "tray_click", "id": 1})
    host.event.emit({"type": "tray_click", "id": 3})
    host.event.emit({"type": "tray_click", "id": 99})  # нет такого — ничего
    assert fired == ["settings", ("listen", False), ("preset", "B")]


def test_glass_marks_are_sent_in_physical_pixels():
    from smart_overlay import glass
    host = FakeHost()
    window = electron_ui.ElectronGlass(host, "Сканирую…")
    monitor = glass.Monitor(index=2, left=3840, top=705, width=1920, height=1080)
    mark = glass.Mark(kind="blank", answer="вода", box=(4000, 800, 4100, 830), dot=(4002, 815), text_at=(4010, 815),
                      color="#ff00ff", outline="#000000")
    window.show_scanning(monitor)
    window.show_marks(monitor, [mark], "Найдено 1")
    assert window.has_marks
    sent = host.sent[-1]
    assert sent["action"] == "marks" and sent["monitor"] == {"left": 3840, "top": 705, "width": 1920, "height": 1080}
    assert sent["marks"][0]["dot"] == [4002, 815] and sent["marks"][0]["answer"] == "вода"
    window.clear()
    assert not window.has_marks and host.sent[-1] == {"type": "glass", "action": "clear"}
