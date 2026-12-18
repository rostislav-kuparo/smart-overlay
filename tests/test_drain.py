"""После «Стоп» распознаётся всё, что успели сказать: начатая фраза, очередь распознавания — потом сигнал drained."""

import copy
import threading
import time

import numpy as np
import pytest

from smart_overlay import pipeline
from smart_overlay.config import DEFAULTS
from smart_overlay.history import HistoryStore
from smart_overlay.pipeline import Events, Pipeline


class FakeTranscriber:
    quality = (-0.2, 0.01)

    def __init__(self):
        self.gate = threading.Event()

    def transcribe(self, audio, hotwords=""):
        self.gate.wait(5)
        return f"фраза {int(audio[0])}"


class FakeCapture:
    def __init__(self, device):
        pass

    def start(self):
        pass

    def read(self, timeout):
        time.sleep(0.01)

    def close(self):
        pass


class FakeSegmenter:
    """Фразы кладёт тест; last — начатая, которую ещё не договорили."""

    last_onset = 0.0
    ready: list = []
    last = None

    def __init__(self, *args):
        pass

    def flush_if_idle(self):
        return self.ready.pop(0) if self.ready else None

    def flush(self):
        phrase, type(self).last = self.last, None
        return phrase

    def reset(self):
        type(self).last = None


def audio(number: int) -> np.ndarray:
    return np.full(16000, number, dtype=np.float32)


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "LoopbackCapture", FakeCapture)
    monkeypatch.setattr(pipeline, "PhraseSegmenter", FakeSegmenter)
    monkeypatch.setattr(pipeline, "SileroVAD", lambda: None)
    monkeypatch.setattr(pipeline, "FLUSH_DELAY_S", 0.05)
    FakeSegmenter.ready, FakeSegmenter.last = [], None
    history = HistoryStore(tmp_path / "history.sqlite3", tmp_path / "shots")
    cfg = copy.deepcopy(DEFAULTS)
    cfg["detector"]["auto_answer"] = False
    runner = Pipeline(cfg, Events(), history)
    transcriber = FakeTranscriber()
    monkeypatch.setattr(runner, "_load_transcriber", lambda: transcriber)
    monkeypatch.setattr(runner, "_warm_up_ai", lambda: None)
    log = []

    class Signal:
        """Вместо сигналов Qt: без цикла событий они из чужого потока не дошли бы."""

        def __init__(self, record):
            self.emit = record

    class Recorder:
        phrase = Signal(lambda *args: log.append(args))
        drained = Signal(log.append)

        def __getattr__(self, name):
            return Signal(lambda *args: None)

    runner._events = Recorder()
    runner.made = lambda: replacement(cfg, runner, history, monkeypatch)
    runner.log, runner.transcriber = log, transcriber
    yield runner
    transcriber.gate.set()
    runner.stop()
    if runner._asr_thread:
        runner._asr_thread.join(5)
    history.close()


def replacement(cfg, runner, history, monkeypatch):
    """Конвейер с новыми настройками, которому передают очередь."""
    new = Pipeline(cfg, runner._events, history)
    new._events = runner._events
    monkeypatch.setattr(new, "_load_transcriber", lambda: runner.transcriber)
    monkeypatch.setattr(new, "_warm_up_ai", lambda: None)
    return new


def wait_for(condition, timeout=5.0):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "не дождались"
        time.sleep(0.01)


def test_drained_comes_after_the_queue_and_the_unfinished_phrase(runner):
    runner.start()
    FakeSegmenter.ready.extend([audio(1), audio(2)])
    FakeSegmenter.last = audio(3)
    wait_for(lambda: not FakeSegmenter.ready)
    asked = time.monotonic()
    runner.drain("урок")
    assert time.monotonic() - asked < 0.05  # не ждёт
    time.sleep(0.2)
    assert runner.log == []  # распознавание ещё занято
    runner.transcriber.gate.set()
    wait_for(lambda: "урок" in runner.log)
    assert [item if item == "урок" else item[0] for item in runner.log] == ["фраза 1", "фраза 2", "фраза 3", "урок"]
    _, start, end, quality = runner.log[2]
    assert quality == (-0.2, 0.01)
    assert abs(end - asked) < 0.3 and abs(end - start - 1) < 0.01  # оборванная фраза кончается в момент остановки


def test_nothing_to_wait_for(runner):
    runner.drain("до запуска")
    assert runner.log == ["до запуска"]
    runner.start()
    runner.set_paused(True)
    runner.drain("на паузе")
    wait_for(lambda: "на паузе" in runner.log)


def test_restart_hands_the_queue_over(runner):
    """Настройки распознавания сменили посреди урока: очередь и начатая фраза не теряются, порядок сохраняется."""
    runner.start()
    FakeSegmenter.ready.extend([audio(1), audio(2), audio(3)])
    wait_for(lambda: runner._recognizing and not FakeSegmenter.ready)
    wait_for(lambda: runner.pending("урок") == 3)
    FakeSegmenter.last = audio(4)
    new = runner.made()
    runner.stop(new)
    new.start()
    new.drain("урок")
    time.sleep(0.2)
    assert runner.log == []  # прежний ещё распознаёт первую фразу — новый его ждёт
    runner.transcriber.gate.set()
    try:
        wait_for(lambda: "урок" in runner.log)
        order = [item if item == "урок" else item[0] for item in runner.log]
        assert order == ["фраза 1", "фраза 2", "фраза 3", "фраза 4", "урок"] and new.pending("урок") == 0
    finally:
        new.stop()
        new._asr_thread.join(5)


def test_model_that_fails_to_load_lets_the_waiting_go(runner, monkeypatch):
    runner.start()
    FakeSegmenter.ready.extend([audio(1), audio(2)])
    wait_for(lambda: runner._recognizing and not FakeSegmenter.ready)
    runner.drain("урок")
    wait_for(lambda: any(getattr(i, "token", "") == "урок" for i in list(runner._phrases.queue)))
    new = runner.made()
    monkeypatch.setattr(new, "_load_transcriber", lambda: None)
    runner.stop(new)
    runner.transcriber.gate.set()
    new.start()
    wait_for(lambda: "урок" in runner.log)
    new.stop()


def test_stopped_pipeline_lets_the_waiting_go(runner):
    """Конвейер перезапустили (сменили настройки), пока урок ждал последних фраз."""
    runner.start()
    FakeSegmenter.ready.extend([audio(1), audio(2)])
    wait_for(lambda: not FakeSegmenter.ready)
    runner.drain("урок")
    time.sleep(0.2)
    runner._stop.set()
    runner.transcriber.gate.set()
    wait_for(lambda: "урок" in runner.log)
    runner.drain("после остановки")
    wait_for(lambda: "после остановки" in runner.log)
