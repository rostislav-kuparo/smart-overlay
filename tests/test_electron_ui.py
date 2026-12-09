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
        "question": "Что такое поток?", "meta": "12:00 · пресет", "other": other, "strings": {"stop": "Стоп"},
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
    window.stop_requested.connect(lambda number: got.append(("stop", number)))
    window.closed.connect(lambda number: got.append(("closed", number)))
    window.handle({"type": "moved", "id": 7, "x": 400, "y": 200})
    window.handle({"type": "resized", "id": 7, "x": 400, "y": 200, "width": 500, "height": 300})
    window.handle({"type": "reask", "id": 7})
    window.handle({"type": "stop", "id": 7})
    window.handle({"type": "closed", "id": 7})
    window.handle({"type": "closed", "id": 7})  # второй раз — уже ничего
    assert got == [("moved", 200, 100), ("resized", 200, 100, 500, 300), ("reask", 7, "claude"), ("stop", 7),
                   ("closed", 7)]
    assert host.forgotten == [7]


def test_closed_window_sends_nothing_more(monkeypatch):
    host, window = make_window(monkeypatch, other=None)
    window.show()
    window.close()
    window.append("ещё текст")
    assert [m["type"] for m in host.sent] == ["open", "close"]
    assert host.sent[0]["reask"] is None
