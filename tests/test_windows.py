"""Распознавание на процессоре: склейка фраз в окна, порядок и время фраз, «Стоп», отказ модели посреди урока, роли."""

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from smart_overlay import autosetup, pipeline
from smart_overlay.autosetup import Rung, SetupFile, Speed
from smart_overlay.pipeline import Pipeline
from smart_overlay.transcriber import Transcriber
from tests.test_drain import FakeSegmenter, runner, wait_for  # noqa: F401 — фикстура

CPU = Rung("large-v3-turbo", "cpu", "int8", 1)
GPU = Rung("large-v3-turbo", "cuda", "float16", 5)


def audio(number: int, seconds: float = 1) -> np.ndarray:
    return np.full(int(16000 * seconds), number, dtype=np.float32)


class Joined:
    """Распознаватель, который помнит, какими окнами ему давали фразы."""

    def __init__(self, fail=0):
        self.windows, self.fail = [], fail
        self.quality = (-0.3, 0.02)
        self.gate = threading.Event()
        self.gate.set()

    def transcribe_joined(self, phrases, hotwords=""):
        self.gate.wait(5)
        if self.fail:
            self.fail -= 1
            raise RuntimeError("CUDA failed with error out of memory")
        self.windows.append([int(p[0]) for p in phrases])
        return [(f"фраза {int(p[0])}", (-0.1 * int(p[0]), 0.0)) for p in phrases]

    def transcribe(self, phrase, hotwords=""):
        return self.transcribe_joined([phrase])[0][0]


@pytest.fixture
def cpu(runner, monkeypatch):  # noqa: F811
    runner.rung = CPU
    runner.recording = True
    runner.transcriber.gate.set()
    joined = runner.joined = Joined()
    monkeypatch.setattr(runner, "_load_transcriber", lambda: joined)
    monkeypatch.setattr(runner, "refresh_status", lambda: None)
    return runner


def texts(runner):  # noqa: F811
    return [item if isinstance(item, str) else item[0] for item in runner.log]


def put(runner, *phrases, ago=0.0):  # noqa: F811
    now = time.monotonic()
    for phrase in phrases:
        runner._phrases.put((phrase, now - ago))


# ---------- окна ----------

def test_phrases_wait_for_a_full_window_while_recording(cpu):
    put(cpu, *[audio(n, 6) for n in range(1, 4)])  # 6 + 6,5 + 6,5 = 19 с — ещё не окно
    cpu.start()
    time.sleep(0.3)
    assert cpu.log == [] and cpu.pending("урок") == 3  # ждут в очереди: их видят и «Стоп», и перезапуск
    put(cpu, audio(4, 6))  # 25,5 с: четвёртая уже не влезает
    wait_for(lambda: len(cpu.log) == 3)
    assert cpu.joined.windows == [[1, 2, 3]] and cpu.pending("урок") == 1
    put(cpu, audio(5, 16))  # 22,5 с — хватит
    wait_for(lambda: len(cpu.log) == 5)
    assert texts(cpu) == [f"фраза {n}" for n in range(1, 6)]


def test_each_phrase_keeps_its_own_time_and_confidence(cpu):
    now = time.monotonic()
    cpu._phrases.put((audio(1, 8), now - 14))
    cpu._phrases.put((audio(2, 13), now))
    cpu.start()
    wait_for(lambda: len(cpu.log) == 2)
    pause = cpu._cfg["audio"]["min_silence_ms"] / 1000
    (_, start1, end1, quality1), (_, start2, end2, quality2) = cpu.log
    assert (end1, start1) == pytest.approx((now - 14 - pause, now - 22 - pause))
    assert (end2, start2) == pytest.approx((now - pause, now - 13 - pause))
    assert quality1[0] == pytest.approx(-0.1) and quality2[0] == pytest.approx(-0.2)


def test_stop_does_not_wait_for_a_full_window(cpu):
    cpu.start()
    wait_for(lambda: cpu._audio_thread is not None)
    put(cpu, audio(1), audio(2))
    FakeSegmenter.last = audio(3)
    cpu.drain("урок")
    wait_for(lambda: "урок" in cpu.log, timeout=3)
    assert texts(cpu) == ["фраза 1", "фраза 2", "фраза 3", "урок"]


def test_marker_splits_windows(cpu):
    put(cpu, audio(1), audio(2))
    cpu._phrases.put(pipeline._Drain("урок 1"))
    put(cpu, audio(3))
    cpu._phrases.put(pipeline._Drain("урок 2"))
    assert (cpu.pending("урок 1"), cpu.pending("урок 2")) == (2, 3)
    cpu.start()
    wait_for(lambda: "урок 2" in cpu.log)
    assert texts(cpu) == ["фраза 1", "фраза 2", "урок 1", "фраза 3", "урок 2"]
    assert cpu.joined.windows == [[1, 2], [3]]


def test_silence_after_a_phrase_does_not_hold_it_forever(cpu, monkeypatch):
    monkeypatch.setattr(pipeline, "WINDOW_WAIT_S", 0.5)
    put(cpu, audio(1))
    cpu.start()
    time.sleep(0.2)
    assert cpu.log == []
    wait_for(lambda: texts(cpu) == ["фраза 1"], timeout=3)


def test_without_recording_nobody_waits(cpu):
    cpu.recording = False
    cpu._setup = SimpleNamespace(speed_of=lambda rung: Speed(2, 8))  # успевает отвечать
    put(cpu, audio(1))
    cpu.start()
    wait_for(lambda: texts(cpu) == ["фраза 1"], timeout=2)
    cpu.joined.gate.clear()
    put(cpu, audio(2))
    wait_for(lambda: cpu._recognizing == 1)
    put(cpu, audio(3), audio(4))  # накопились, пока распознавалась вторая, — одним проходом
    assert cpu.pending("урок") == 3
    cpu.joined.gate.set()
    wait_for(lambda: len(cpu.log) == 4)
    assert cpu.joined.windows == [[1], [2], [3, 4]]


def test_long_phrase_goes_alone_and_gpu_never_joins(cpu):
    put(cpu, audio(1, 40), audio(2))
    assert cpu._window(cpu._phrases.queue) == 1
    cpu.rung = GPU
    put(cpu, audio(3), audio(4))
    assert cpu._window(cpu._phrases.queue) == 1


def test_restart_hands_over_a_window_that_was_not_ready(cpu, monkeypatch):
    put(cpu, audio(1), audio(2))
    cpu.start()
    wait_for(lambda: cpu._audio_thread is not None)
    new = Pipeline(cpu._cfg, cpu._events, cpu._history)
    new._events, new.rung, new.recording = cpu._events, CPU, True
    monkeypatch.setattr(new, "_load_transcriber", lambda: cpu.joined)
    monkeypatch.setattr(new, "_warm_up_ai", lambda: None)
    cpu.stop(new)
    new._phrases.put((audio(3), time.monotonic()))
    new._phrases.put(pipeline._Drain("урок"))
    new.start()
    try:
        wait_for(lambda: "урок" in cpu.log)
        assert texts(cpu) == ["фраза 1", "фраза 2", "фраза 3", "урок"]
    finally:
        new.stop()
        new._asr_thread.join(5)


# ---------- отказ модели ----------

def test_cuda_failure_in_the_middle_keeps_the_phrase(cpu, monkeypatch):
    cpu.rung = GPU
    cpu.joined.fail = 99
    small = Joined()

    def load_next():
        cpu.rung = Rung("small", "cpu", "int8", 1)
        return small

    monkeypatch.setattr(cpu, "_load_next", load_next)
    put(cpu, audio(1), audio(2))
    cpu._phrases.put(pipeline._Drain("урок"))
    cpu.start()
    wait_for(lambda: "урок" in cpu.log)
    assert texts(cpu) == ["фраза 1", "фраза 2", "урок"] and cpu.asr_device == "cpu"


def test_one_off_failure_is_retried_phrase_by_phrase(cpu):
    cpu.joined.fail = 1
    put(cpu, audio(1), audio(2))
    cpu._phrases.put(pipeline._Drain("урок"))
    cpu.start()
    wait_for(lambda: "урок" in cpu.log)
    assert texts(cpu) == ["фраза 1", "фраза 2", "урок"] and cpu.rung == CPU


def test_nothing_left_to_run_releases_the_waiting(cpu, monkeypatch):
    cpu.rung = GPU
    cpu.joined.fail = 99
    monkeypatch.setattr(cpu, "_load_next", lambda: None)
    put(cpu, audio(1), audio(2))
    cpu._phrases.put(pipeline._Drain("урок"))
    cpu.start()
    wait_for(lambda: "урок" in cpu.log)
    assert cpu.rung is None and cpu.answers_blocked() == "role" and cpu.asr_model == ""


def test_loading_walks_down_the_plan(runner, monkeypatch, tmp_path):  # noqa: F811
    """float16 не влезла, cuBLAS пропала — дальше модель для процессора, а не та же большая."""
    tried = []
    errors = {"float16": "out of memory", "int8_float16": "Library cublas64_12.dll is not found or cannot be loaded"}

    def make(model, device, compute_type, language, beam_size, cpu_threads):
        tried.append((model, device, compute_type, beam_size))
        if device == "cuda":
            raise RuntimeError(errors[compute_type])
        return "готово"

    from smart_overlay.hardware import Hardware
    hw = Hardware(gpu="RTX", cuda_types=("float16", "int8_float16", "int8_float32"), cublas=True, vram_free_mb=6000,
                  cores=4, fast_cores=4, ram_gb=8, avx2=True)
    monkeypatch.undo()
    monkeypatch.setattr(pipeline.hardware, "detect", lambda: hw)
    monkeypatch.setattr(pipeline.models, "ensure_in_background", lambda *args: True)
    monkeypatch.setattr(pipeline.models, "ensure", lambda model: model)
    monkeypatch.setattr(pipeline, "Transcriber", make)
    runner._cfg["whisper"]["model"] = "large-v3-turbo"
    runner._cfg["language"]["speech"] = "pl"
    runner._setup = SetupFile(tmp_path / "setup.json")
    assert runner._load_transcriber() == "готово"
    assert tried == [("large-v3-turbo", "cuda", "float16", 5), ("large-v3-turbo", "cuda", "int8_float16", 5),
                     ("small", "cpu", "int8", 1)]
    assert (runner.asr_model, runner.asr_device) == ("small", "cpu")
    assert runner._cfg["whisper"]["model"] == "large-v3-turbo"  # настройки человека остались его


# ---------- ответы и отставание ----------

def test_answers_are_blocked_only_where_they_must_be(cpu):
    assert cpu.answers_blocked() == "recording"
    cpu.recording = False
    assert cpu.answers_blocked() == "slow"
    cpu.rung = Rung("small", "cpu", "int8", 1)
    assert cpu.answers_blocked() == ""
    cpu.rung, cpu.recording = GPU, True
    assert cpu.answers_blocked() == ""
    cpu._setup = SimpleNamespace(speed_of=lambda rung: Speed(4, 9))
    assert cpu.answers_blocked() == "slow"


def test_backlog_is_reported_and_remembered(cpu, tmp_path, monkeypatch):
    cpu._setup = SetupFile(tmp_path / "setup.json")
    said = []
    monkeypatch.setattr(cpu, "_status", lambda text, kind: said.append(kind))
    put(cpu, audio(1), ago=200)
    cpu._check_backlog()
    cpu._check_backlog()
    assert said == ["busy", "busy"] and cpu._setup.struggled == (CPU,)
    cpu._phrases.get()
    cpu._check_backlog()
    assert not cpu._behind and cpu.backlog() == 0


def test_tiny_takes_phrases_one_by_one_and_answers_while_recording(cpu):
    cpu.rung = autosetup.TINY_RUNG
    assert cpu.answers_blocked() == ""  # запись идёт, а отвечать можно
    put(cpu, audio(1), audio(2))
    cpu._cfg["whisper"]["terms"] = "Потебня; фразеологізм"
    hints = []
    take = cpu.joined.transcribe
    cpu.joined.transcribe = lambda phrase, hotwords="": hints.append(hotwords) or take(phrase)
    cpu.start()
    wait_for(lambda: len(cpu.joined.windows) == 2)
    assert cpu.joined.windows == [[1], [2]]
    assert "Потебня" in hints[0] and "фразеологізм" in hints[0]


# ---------- роли без речи ----------

@pytest.mark.parametrize("role", [autosetup.SLIDES, autosetup.RECEIVE])
def test_roles_without_speech_load_nothing(runner, monkeypatch, role):  # noqa: F811
    runner.role, runner.rung = role, None
    monkeypatch.setattr(runner, "_load_transcriber", lambda: pytest.fail("модель не нужна"))
    runner.start()
    wait_for(lambda: runner._listening)
    runner.drain("урок")
    wait_for(lambda: "урок" in runner.log)
    assert runner._audio_thread is None and (runner.asr_model, runner.asr_device) == ("", "")
    assert runner._idle_status()[1] == "ok" and runner.answers_blocked() == "role"


# ---------- разбор окна на фразы ----------

def fake_whisper(*segments):
    """Transcriber без модели: segments — списки (слово, начало, конец)."""
    transcriber = Transcriber.__new__(Transcriber)
    transcriber._language, transcriber._beam_size, transcriber.quality = "uk", 1, None
    taken = []

    def transcribe(audio, **options):
        transcriber.options = options

        def run():
            for words in segments:
                taken.append(1)
                yield SimpleNamespace(avg_logprob=-0.2, no_speech_prob=0.0, text="".join(w[0] for w in words),
                                      words=[SimpleNamespace(word=w, start=a, end=b) for w, a, b in words])

        return run(), None

    transcriber._model, transcriber.taken = SimpleNamespace(transcribe=transcribe), taken
    return transcriber


def test_words_return_to_their_phrases():
    whisper = fake_whisper([(" Перша", 0.1, 0.9), (" фраза.", 0.9, 2.2), (" Друга", 2.3, 3.0), (" фраза.", 3.0, 4.4)],
                           [(" Дякую за перегляд!", 4.6, 5.0)])
    result = whisper.transcribe_joined([audio(1, 2), audio(1, 2), audio(1, 2)])
    assert [text for text, _ in result] == ["Перша фраза.", "Друга фраза.", ""]
    assert result[0][1] == (-0.2, 0.0) and result[2][1] is None


def test_first_word_that_starts_before_the_pause():
    """Так размечает turbo: слово после паузы «начинается» в конце предыдущего."""
    whisper = fake_whisper([(" поиска.", 1.2, 2.0), (" Высота", 2.0, 2.8), (" дерева", 2.8, 3.2)])
    assert [t for t, _ in whisper.transcribe_joined([audio(1, 2), audio(1, 2)])] == ["поиска.", "Высота дерева"]


def test_second_pass_over_silence_is_not_requested():
    whisper = fake_whisper([(" Раз", 0.1, 1.0), (" два", 2.6, 4.4)], [(" Субтитри", 4.6, 5.0)])
    whisper.transcribe_joined([audio(1, 2), audio(1, 2)])
    assert whisper.taken == [1] and whisper.options["word_timestamps"]
    whisper = fake_whisper([(" Раз", 0.1, 1.0)], [(" два", 7.0, 9.0)])  # Whisper бросил окно на середине
    assert [t for t, _ in whisper.transcribe_joined([audio(1, 5), audio(1, 5)])] == ["Раз", "два"]


def test_empty_window():
    assert fake_whisper().transcribe_joined([audio(1), audio(1)]) == [("", None), ("", None)]
