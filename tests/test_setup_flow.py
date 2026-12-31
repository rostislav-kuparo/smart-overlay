"""Экран первого запуска и «Подобрать заново»: ход подбора, согласие, пропуск, повторный запуск, запись посреди подбора."""

import json
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import MagicMock

import pytest

from smart_overlay import app as app_module
from smart_overlay import autosetup, hardware, i18n, models, pipeline, setup_flow
from smart_overlay.app import Controller
from smart_overlay.autosetup import Rung, SetupFile, Speed
from smart_overlay.config import ConfigStore
from smart_overlay.settings_server import SettingsServer
from smart_overlay.setup_flow import CHOOSE, DONE, FAILED, PROPOSED, RUNNING, SetupFlow
from tests.test_autosetup import NVIDIA, PC, Machine, downloads, names, nothing_cached  # noqa: F401 — фикстуры
from tests.test_journal import events
from tests.test_subject import FakePipeline, ctl, qapp, spin  # noqa: F401 — фикстуры

WEAK = hardware.Hardware(cpu="Celeron", cores=2, fast_cores=2, avx2=False, ram_gb=3.9, disk_free_gb=20)


@pytest.fixture
def flow(qapp, tmp_path, downloads):  # noqa: F811
    """make(hw, speeds, fresh=True) → SetupFlow с записью всего, что он просит у программы."""
    i18n.set_language("ru")

    def make(hw, fresh=True, **machine):
        store = ConfigStore(tmp_path / "config.toml")
        setup = SetupFile(tmp_path / "setup.json")
        if fresh:
            setup.update(state="new")
        else:  # настроенный ПК с Whisper; польского TinyASR не знает
            store.update(lambda cfg: (cfg["whisper"].update(model="large-v3-turbo"),
                                      cfg["language"].update(speech="pl")) and None)
        log = []
        f = SetupFlow(store, setup, recording=lambda: f.is_recording, hold=lambda: log.append("hold"),
                      release=lambda after: log.append("release"), apply=lambda old, new: log.append("apply"),
                      detect=lambda: hw, make=Machine(**machine).make)
        f.is_recording, f.log, f.store = False, log, store
        f.whisper = lambda: store.get()["whisper"]
        f.wait = lambda: spin(qapp, lambda: f.phase != RUNNING)
        return f

    yield make
    i18n.set_language("ru")


# ---------- первый запуск ----------

def test_first_run_picks_tests_and_applies(flow):
    f = flow(PC, speeds={"turbo cpu int8": (9, 10)})
    page = f.state()
    assert page["phase"] == CHOOSE and page["fresh"] and page["speech"] == "uk"
    assert [r["id"] for r in page["roles"] if r["recommended"]] == ["full"]
    assert any("39 МБ" in line for line in page["roles"][0]["text"])
    f.start("full", "pl")
    f.wait()
    assert f.phase == DONE and f.whisper() == {
        "role": "speech", "model": "large-v3-turbo", "device": "cpu", "compute_type": "int8", "beam_size": 1,
        "terms": "", "live": True}
    assert f.store.get()["language"]["speech"] == "pl"
    assert f.log[-1] == "release" and f.log.count("release") >= 1
    assert (f.setup.state, f.setup.speed) == ("done", Speed(9, 10))
    result = f.state()["result"]
    assert "large-v3-turbo" in result["title"] and any("10 с" in line for line in result["text"])


def test_first_run_without_a_gpu_picks_tiny(flow):
    f = flow(PC)
    assert [r["id"] for r in f.state()["roles"]] == ["full", "slides", "receive"]  # запасная была бы только хуже
    f.start("full", "uk")
    f.wait()
    assert f.phase == DONE and Rung.of(f.store.get()) == autosetup.TINY_RUNG
    result = f.state()["result"]
    assert result["title"] == "TinyASR · процессор"
    assert not any("выключены" in line for line in result["text"])  # отвечает и во время записи


def test_tiny_is_the_default_on_a_gpu_pc_too(flow):
    f = flow(NVIDIA)
    assert [r["id"] for r in f.state()["roles"]] == ["full", "slides", "receive"]
    f.start("full", "uk")
    f.wait()
    assert f.whisper()["model"] == "tinyasr"


def test_too_slow_pc_gets_the_smaller_model_and_then_slides(flow):
    f = flow(PC, speeds={"turbo cpu int8": (9, 13)})
    f.start("full", "pl")
    f.wait()
    assert f.whisper()["model"] == "small" and [a["ok"] for a in f.state()["attempts"]] == [False, True]


def test_pc_that_cannot_recognise_speech(flow):
    f = flow(WEAK)
    assert [(r["id"], r["enabled"]) for r in f.state()["roles"]] == [
        ("full", False), ("backup", False), ("slides", True), ("receive", True)]
    assert [r["id"] for r in f.state()["roles"] if r["recommended"]] == ["slides"]
    f.start("slides")
    assert f.phase == DONE and f.whisper()["role"] == "slides" and f.setup.state == "done"
    f.state()


def test_test_that_fails_everywhere_leaves_slides(flow):
    f = flow(PC, speeds={"turbo cpu int8": (9, 99), "small cpu int8": (9, 99)})
    f.start("full", "pl")
    f.wait()
    assert f.whisper()["role"] == "slides" and "не успевает" in " ".join(f.state()["result"]["text"])


def test_backup_role_never_takes_the_large_model(flow, downloads):  # noqa: F811
    f = flow(NVIDIA)
    f.start("backup", "pl")
    f.wait()
    assert f.whisper()["model"] == "small" and downloads[0] == ["small"]


def test_skip_uses_the_table_and_second_launch_asks_nothing(flow):
    f = flow(NVIDIA)
    f.skip("pl")
    assert f.phase == DONE and names([Rung.of(f.store.get())]) == ["turbo cuda float16"]
    assert "release" in f.log and f.setup.state == "skipped" and not f.fresh
    assert "не проверена" in " ".join(f.state()["result"]["text"])
    again = flow(NVIDIA, fresh=False)
    assert not again.fresh and again.setup.rung == Rung.of(again.store.get())
    f.skip()  # второй раз пропускать нечего
    assert f.setup.state == "skipped"


def test_no_network_then_retry(flow, downloads):  # noqa: F811
    downloads[1]["large-v3-turbo"] = downloads[1]["small"] = 1
    f = flow(PC)
    f.start("full", "pl")
    f.wait()
    assert f.phase == FAILED and f.fresh and f.state()["result"]["title"] == "Модель не скачалась"
    assert "release" not in f.log
    downloads[1].clear()
    f.start("full", "pl")
    f.wait()
    assert f.phase == DONE and f.whisper()["device"] == "cpu"


def test_recording_interrupts_the_first_setup(flow, monkeypatch):
    gate = threading.Event()
    f = flow(NVIDIA)
    monkeypatch.setattr(f, "_make", lambda *args: gate.wait(5) and Machine().make(*args))
    f.start("full", "uk")
    spin(_app(), lambda: f._progress["step"] == "load")
    f.interrupt()
    assert f.phase == DONE and f.setup.state == "skipped" and "release" in f.log
    gate.set()
    f._thread.join(5)
    _app().processEvents()
    assert f.phase == DONE and f.setup.state == "skipped"  # запоздавший итог ничего не меняет


def _app():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance()


# ---------- уже настроенный ПК ----------

def test_refit_changes_nothing_without_consent(flow):
    f = flow(PC, fresh=False, speeds={"turbo cpu int8": (9, 10)})
    before = dict(f.whisper())
    f.start("full", "pl")
    f.wait()
    assert f.phase == PROPOSED and f.whisper() == before and f.log == ["hold", "release"]
    assert f.state()["current"] == "large-v3-turbo · видеокарта · float16"
    f._act("keep", {})
    assert f.phase == CHOOSE and f.whisper() == before
    f.start("full", "pl")
    f.wait()
    f.is_recording = True
    f._act("apply", {})  # урок начался, пока человек думал
    assert f.whisper() == before and f.phase == PROPOSED
    f.is_recording = False
    f._act("apply", {})
    assert f.phase == DONE and f.whisper()["device"] == "cpu" and f.log[-2:] == ["apply", "release"]


def test_refit_that_confirms_the_current_model(flow):
    f = flow(NVIDIA, fresh=False)
    f.start("full", "pl")
    f.wait()
    assert f.phase == DONE and "apply" not in f.log and f.setup.rung == Rung.of(f.store.get())


def test_refit_is_refused_while_recording(flow):
    f = flow(NVIDIA, fresh=False)
    f.is_recording = True
    f.start("full", "pl")
    assert f.phase == CHOOSE and f.log == [] and f.state()["recording"]


def test_refit_can_be_cancelled(flow, monkeypatch):
    f = flow(PC, fresh=False)
    before = dict(f.whisper())
    monkeypatch.setattr(f, "_make", lambda *args: f.cancel() or Machine().make(*args))
    f.start("full", "pl")
    f.wait()
    assert f.phase == CHOOSE and f.whisper() == before and f.log == ["hold", "release"]


def test_memory_taken_by_our_own_model_counts_as_free(flow):
    from dataclasses import replace

    f = flow(replace(NVIDIA, vram_free_mb=1500), fresh=False)
    f._speech = "pl"
    assert [r["id"] for r in f.state()["roles"] if r["recommended"]] == ["backup"]
    f._used_vram = lambda: 2250
    assert [r["id"] for r in f.state()["roles"] if r["recommended"]] == ["full"]


# ---------- страница ----------

@pytest.mark.parametrize("language", ["ru", "uk", "en"])
def test_every_state_has_texts(flow, language):
    from dataclasses import replace

    pcs = [PC, NVIDIA, WEAK, hardware.Hardware(), replace(NVIDIA, cublas=False), replace(NVIDIA, vram_free_mb=2500),
           replace(NVIDIA, vram_free_mb=1500), replace(NVIDIA, vram_free_mb=100, cores=2, fast_cores=2),
           replace(NVIDIA, disk_free_gb=0.1), replace(PC, other_gpus=("AMD Radeon",))]
    for hw in pcs:
        f = flow(hw)
        i18n.set_language(language)
        assert json.dumps(f.state(), ensure_ascii=False)
    f = flow(PC)
    i18n.set_language(language)
    f.phase = RUNNING
    for step in ("prepare", "download", "load", "test"):
        f._progress = {"step": step, "rung": None if step == "prepare" else Rung("small", "cpu", "int8", 1), "part": 0.5}
        assert f.state()["progress"]["text"]
    f.phase = DONE
    f._outcome = autosetup.Outcome([autosetup.Attempt(Rung("small", "cpu", "int8", 1), Speed(1, 2), failure, "сбой")
                                    for failure in ("", "slow", "load", "download", "test")])
    assert len({a["text"] for a in f.state()["attempts"]}) == 5
    for rung in (None, Rung("small", "cpu", "int8", 1), Rung("large-v3-turbo", "cpu", "int8", 1), autosetup.TINY_RUNG):
        for speed in (None, Speed(9, 9)):
            f._proposal = (rung, speed)
            assert f.state()["result"]["text"]


def test_page_and_actions_over_http(flow, qapp, tmp_path):  # noqa: F811
    f = flow(PC)
    server = SettingsServer(store=f.store, history=MagicMock(version=0), on_changed=MagicMock(), get_status=dict,
                            on_control=MagicMock(), on_history_ask=MagicMock(), set_hotkeys_enabled=MagicMock())
    server.start()
    opened = []
    server.window_opener = lambda page, url: opened.append(page) or True

    def ask(path, body=None, token=server.token):
        request = urllib.request.Request(f"http://127.0.0.1:{server.port}{path}",
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"X-Token": token})
        with urllib.request.urlopen(request, timeout=5) as reply:
            return json.loads(reply.read())

    try:
        assert ask("/api/setup") == {"ok": False}  # подбора ещё нет
        server.fitting = f
        with urllib.request.urlopen(server.url("/setup"), timeout=5) as reply:
            assert b"/api/setup" in reply.read()
        assert ask("/api/setup")["phase"] == CHOOSE
        assert ask("/api/setup/open", {})["ok"] and opened == ["/setup"]
        for path, token in (("/api/setup/unknown", server.token), ("/api/setup/start", "чужой".encode().hex())):
            with pytest.raises(urllib.error.HTTPError):
                ask(path, {}, token)
        ask("/api/setup/language", {"value": "uk"})
        spin(qapp, lambda: i18n.get_language() == "uk")
        assert ask("/api/setup")["messages"]["su_start"] == "Завантажити й перевірити"
        ask("/api/setup/start", {"role": "full", "speech": "uk"})
        spin(qapp, lambda: f.phase == DONE)
        ask("/api/setup/opened", {})  # окно открыли ещё раз — уже настроенный ПК начинает с выбора
        spin(qapp, lambda: f.phase == CHOOSE)
    finally:
        server.stop()


# ---------- вместе с программой ----------

@pytest.fixture
def app(ctl, tmp_path, downloads, monkeypatch):  # noqa: F811
    """Controller с подбором: make(hw, state)."""
    monkeypatch.setattr(app_module, "Pipeline", FakePipeline)
    ctl.events = ctl.history = None

    def make(hw, state="", **machine):
        ctl.setup = SetupFile(tmp_path / "setup.json")
        if state:
            ctl.setup.update(state=state)
        ctl.fitting = SetupFlow(ctl.store, ctl.setup,
                                recording=lambda: ctl._lecture is not None or bool(ctl._draining),
                                hold=ctl._hold_pipeline, release=ctl._release_pipeline, apply=ctl._apply,
                                detect=lambda: hw, make=Machine(**machine).make)
        ctl._pipeline_held = state == "new"
        return ctl

    return make


def started(pipe):
    return any(call[0] in ("start", "start_after") for call in pipe.calls)


def test_first_run_starts_the_pipeline_even_when_defaults_fit(app, qapp):  # noqa: F811
    c = app(NVIDIA, "new")
    c.fitting.start("full", "ru")  # ровно то, что в настройках по умолчанию: перезапуска нет, а запуск нужен
    spin(qapp, lambda: c.fitting.phase == DONE)
    assert started(c.pipeline) and not c._pipeline_held


def test_settings_changed_during_setup_do_not_start_recognition(app, qapp):  # noqa: F811
    c = app(PC, "new")
    old, new = c.store.update(lambda cfg: cfg["language"].__setitem__("speech", "en"))
    c._apply(old, new)
    assert not started(c.pipeline)
    c.fitting.skip("uk")
    assert started(c.pipeline) and c.store.get()["whisper"]["device"] == "cpu"


def test_lecture_during_first_setup_goes_first(app, qapp):  # noqa: F811
    c = app(PC, "new")
    c.toggle_lecture()
    assert c._lecture is not None and started(c.pipeline) and c.setup.state == "skipped"


def test_refit_stops_and_restarts_recognition(app, qapp):  # noqa: F811
    c = app(PC)
    before = c.pipeline
    c.fitting.start("full", "ru")
    assert c.pipeline is not before and ("stop",) in before.calls and not started(c.pipeline)
    spin(qapp, lambda: c.fitting.phase == PROPOSED)
    assert started(c.pipeline) and c.store.get()["whisper"]["device"] == "cuda"
    held = c.pipeline
    c.fitting._act("apply", {})
    assert c.pipeline is not held and started(c.pipeline) and c.store.get()["whisper"]["device"] == "cpu"


def test_refit_waits_for_the_end_of_the_recording(app):
    c = app(PC)
    c.toggle_lecture()
    before = c.pipeline
    c.fitting.start("full", "ru")
    assert c.pipeline is before and c.fitting.phase == CHOOSE


def test_configured_pc_is_only_told(app, qapp, monkeypatch):  # noqa: F811
    c = app(PC)
    c.store.update(lambda cfg: cfg["whisper"].update(model="large-v3-turbo"))
    told = []
    c.setup_offered.connect(told.append)
    c.setup_offered.connect(c._offer_setup)
    monkeypatch.setattr(app_module.hardware, "detect", lambda: PC)
    before = c.store.get()
    c._check_setup()
    spin(qapp, lambda: told == ["no_cuda"])
    c._check_setup()
    time.sleep(0.2)
    qapp.processEvents()
    assert told == ["no_cuda"] and c.store.get() is before
    assert "Подобрать заново" in c._tray.showMessage.call_args[0][1]


def test_slides_role_records_without_speech_or_key(app, qapp):  # noqa: F811
    c = app(WEAK)
    c.store.update(lambda cfg: cfg["whisper"].__setitem__("role", "slides"))
    c.pipeline.asr_model = c.pipeline.asr_device = ""
    c.pipeline.rung = None
    c.toggle_lecture()
    recorder = c._lecture
    start = events(recorder.folder)[0]
    assert (start["asr_model"], start["asr_device"]) == ("", "")
    assert time.monotonic() - c._speech_moment() < 1  # тишину не отличить: с урока раньше времени не выходим
    recorder.mark()
    c.toggle_lecture()
    c._on_drained(recorder.recording_id)
    spin(qapp, lambda: c.done)
    path, note, failed = c.done[0]
    assert path and not failed and not note  # пустой расшифровки в файлах пресета нет
    assert not any(p["files"] for p in c.store.get()["presets"]["items"])


def test_receive_role_records_nothing(app):
    c = app(WEAK)
    c.store.update(lambda cfg: cfg["whisper"].__setitem__("role", "receive"))
    c.toggle_lecture()
    assert c._lecture is None and "только получает" in c.status[0]


def test_answers_button_explains_itself(app, monkeypatch):
    c = app(PC)
    monkeypatch.setattr(type(c.pipeline), "answers_blocked", lambda self: "recording", raising=False)
    before = c.store.get()
    c.toggle_answers()
    assert c.store.get() is before and "процессор" in c.status[0] and not c._answers_on(before)


def test_windows_language():
    assert setup_flow.windows_language() in ("ru", "uk", "en")


def test_models_progress_and_cache(tmp_path, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(hardware, "models_dir", lambda: tmp_path)
    assert models.cached_path("small") is None and models.to_download_mb("small") == 486
    root = tmp_path / "models--Systran--faster-whisper-small"
    (root / "blobs").mkdir(parents=True)
    (root / "blobs" / "x.incomplete").write_bytes(b"0" * 2**20)
    assert models.downloaded_mb("small") == 1
    folder = root / "snapshots" / "abc"
    folder.mkdir(parents=True)
    (root / "refs").mkdir()
    (root / "refs" / "main").write_text("abc")
    for name in ("config.json", "tokenizer.json", "vocabulary.txt"):
        (folder / name).write_text("{}")
    assert models.cached_path("small") is None  # самой модели ещё нет
    (folder / "model.bin").write_bytes(b"0")
    assert models.cached_path("small") == folder and models.to_download_mb("small") == 0
    assert models.ensure("small") == str(folder) and models.ensure("свой/путь") == "свой/путь"


def test_download_can_be_cancelled_and_errors_come_back(monkeypatch):
    monkeypatch.undo()
    gate = threading.Event()
    monkeypatch.setattr(models, "cached_path", lambda model: None)
    monkeypatch.setattr(models, "ensure", lambda model: gate.wait(5))
    assert not models.ensure_in_background("small", lambda *a: None, lambda: True, 0.01)
    gate.set()
    monkeypatch.setattr(models, "ensure", lambda model: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        models.ensure_in_background("small", lambda *a: None, lambda: False, 0.01)


def test_controller_defaults_exist():
    assert Controller.setup is None and Controller._pipeline_held is False and pipeline.WINDOW_S < 30
