"""Подключение обновления к программе: когда она занята, что запускает Планировщик, что не трогает пример."""

from types import SimpleNamespace

import pytest

from smart_overlay import app, autostart, pipeline
from smart_overlay.bank_generator import BankJobs
from smart_overlay.setup_flow import CHOOSE, RUNNING
from test_subject import ctl, qapp  # noqa: F401


@pytest.fixture
def idle(ctl):  # noqa: F811
    ctl.telegram.queue.snapshot.return_value = [{"state": "queued"}, {"state": "watching"}]
    ctl.fitting = SimpleNamespace(phase=CHOOSE)
    ctl.server = SimpleNamespace(banks=SimpleNamespace(busy=False))
    return ctl


def test_waiting_is_not_work(idle):
    assert idle._update_busy() == ""  # очередь без сети не должна запрещать обновление


def test_long_work_forbids_update(idle):
    idle.server.banks.busy = True
    assert idle._update_busy() == "bank"
    idle.pipeline.loading = True
    assert idle._update_busy() == "setup"
    idle.pipeline.loading, idle.fitting.phase = False, RUNNING
    assert idle._update_busy() == "setup"
    idle.telegram.queue.snapshot.return_value = [{"state": "sending"}]
    assert idle._update_busy() == "sending"
    idle._finishing["x"] = object()
    assert idle._update_busy() == "notes"
    idle.lessons.current = object()
    assert idle._update_busy() == "recording"


def test_recording_and_its_last_phrases_forbid_update(idle):
    idle.start_lecture()
    assert idle._update_busy() == "recording"
    idle.pipeline.left = 5
    idle.stop_lecture()
    assert idle._update_busy() == "notes"


def test_model_loading_is_visible_but_not_forever(monkeypatch):
    item = pipeline.Pipeline.__new__(pipeline.Pipeline)
    item._loading_since = None
    seen = []
    monkeypatch.setattr(pipeline.Pipeline, "_load_first_working", lambda self: seen.append(self.loading))
    assert not item.loading
    item._load_next()
    assert seen == [True] and not item.loading
    item._loading_since = pipeline.time.monotonic() - pipeline.LOADING_LIMIT_S - 1
    assert not item.loading


def test_bank_is_busy_only_while_generating():
    jobs = BankJobs(dict)
    assert not jobs.busy
    jobs._jobs["p"] = SimpleNamespace(running=True)
    assert jobs.busy


def test_scheduler_starts_the_permanent_launcher(monkeypatch):
    monkeypatch.delenv("SMART_OVERLAY_BOOT", raising=False)
    assert autostart.launch_command()[1] == "-m smart_overlay --background"
    monkeypatch.setenv("SMART_OVERLAY_BOOT", "C:\\Мои программы\\boot")
    command, arguments, folder = autostart.launch_command()
    assert command == "C:\\Мои программы\\boot\\pythonw.exe" and folder == "C:\\Мои программы"
    assert arguments == '"C:\\Мои программы\\boot\\launcher.py" --background'


def test_demo_never_touches_the_scheduled_task(idle, monkeypatch):
    threads = []
    monkeypatch.setattr(app.threading, "Thread", lambda **options: threads.append(options) or SimpleNamespace(start=list))
    idle._demo = True
    idle._update_autostart(idle.store.get())
    assert threads == []
    idle._demo = False
    idle._update_autostart(idle.store.get())
    assert len(threads) == 1
