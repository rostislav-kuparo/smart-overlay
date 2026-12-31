"""Слова на лету: строка в панели, вопрос закрывает фразу раньше паузы, проверка заранее, продолжение по первым словам."""

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from smart_overlay import pipeline as module
from smart_overlay.audio import FRAME, PhraseSegmenter
from smart_overlay.live import Ended, LiveSpeech
from smart_overlay.llm import Question
from tests.test_detection_and_cost import pipeline  # noqa: F401 — фикстура
from tests.test_drain import wait_for


class Vad:
    """Речь — там, где звук громкий."""

    def __call__(self, frames):
        return (np.abs(frames).max(axis=1) > 0.1).astype(np.float32)


def sound(frames, loud=True):
    return np.full(FRAME * frames, 0.5 if loud else 0.0, dtype=np.float32)


class Phrase:
    """Вместо tinyasr.LivePhrase: на каждый кусок — следующее слово, тишина — конец."""

    words = "що таке фонема?".split()

    def __init__(self):
        self.sure = self.maybe = self.tail = ""
        self.heard, self.closed = 0, False

    @property
    def text(self):
        return self.maybe

    def feed(self, audio):
        if np.abs(audio).max() > 0.1:
            self.heard += 1
            self.maybe = " ".join(self.words[:self.heard])
            return False
        return True

    def close(self):
        self.closed = True


def test_live_follows_the_phrase_and_cuts_only_in_silence():
    said, phrases = [], []
    live = LiveSpeech(lambda: phrases.append(Phrase()) or phrases[-1], lambda n, p, ended: said.append((n, p.text, ended)))
    segmenter = PhraseSegmenter(Vad(), 0.5, 700, 400, 25)
    for count in range(1, 4):
        assert segmenter.feed(sound(6)) == [] and not live.follow(segmenter, idle=False)
        wait_for(lambda: len(said) == count)
    live.cut(segmenter.serial)
    assert not live.follow(segmenter, idle=False)  # ещё говорят
    segmenter.feed(sound(8, loud=False))
    assert live.follow(segmenter, idle=False) and segmenter.quiet_s < 0.5
    assert segmenter.cut() is not None and segmenter.finished == segmenter.serial > 0 and not segmenter.frames
    wait_for(lambda: said[-1] == (segmenter.finished, "що таке фонема?", True))
    segmenter.feed(sound(6))
    live.follow(segmenter, idle=False)
    wait_for(lambda: len(phrases) == 2 and phrases[0].closed)
    live.stop()
    wait_for(lambda: phrases[1].closed)


def test_short_phrase_is_not_cut_and_dropped_one_is_noticed():
    segmenter = PhraseSegmenter(Vad(), 0.5, 700, 400, 25)
    segmenter.feed(sound(3))
    assert segmenter.cut() is None and segmenter.frames
    segmenter.feed(sound(30, loud=False))
    assert not segmenter.frames and segmenter.dropped == segmenter.serial > 0
    again = PhraseSegmenter(Vad(), 0.5, 700, 400, 25)  # распознавание перезапустили
    again.feed(sound(3))
    assert again.serial > segmenter.serial


def test_broken_live_does_not_stop_the_phrases():
    def broken():
        raise RuntimeError("сбой")

    live = LiveSpeech(broken, lambda *args: None)
    segmenter = PhraseSegmenter(Vad(), 0.5, 700, 400, 25)
    segmenter.feed(sound(6))
    live.follow(segmenter, idle=False)
    wait_for(lambda: live._broken)
    assert not live.follow(segmenter, idle=False)
    assert segmenter.feed(sound(40)) == [] and len(segmenter.feed(sound(40, loud=False))) == 1


class Checker:
    provider, check_model, answer_model, auto = "gemini", "проверка", "ответ", False

    def __init__(self):
        self.asked, self.gate = [], threading.Event()
        self.gate.set()

    def check_question(self, transcript):
        self.asked.append(transcript)
        self.gate.wait(5)
        return Question.of("Що таке фонема?", "easy")

    def answer(self, request, screenshot):
        yield "Найменша одиниця мови."


@pytest.fixture
def ready(pipeline, monkeypatch):  # noqa: F811
    checker = Checker()
    pipeline._cfg["ai"]["provider"] = "gemini"
    pipeline._cfg["detector"].update(early_answer="never", rhetorical_wait_ms=0, auto_answer=True, use_llm_check=True)
    monkeypatch.setattr(pipeline, "_get_ai", lambda name=None: checker)
    monkeypatch.setattr(pipeline, "_checker", lambda client: client)
    monkeypatch.setattr(pipeline, "_choose_provider", lambda requested: ("gemini", ""))
    monkeypatch.setattr(pipeline, "_grab_share", lambda: None)
    pipeline.rung = module.autosetup.TINY_RUNG
    pipeline.cuts = []
    pipeline._live = SimpleNamespace(cut=pipeline.cuts.append)
    pipeline.checker = checker
    return pipeline


def spoken(text, sure=""):
    return SimpleNamespace(sure=sure, maybe=text, tail="", text=f"{sure} {text}".strip())


def test_question_is_checked_before_the_phrase_ends(ready):
    shown = []
    ready._events.live.connect(lambda *args: shown.append(args))
    ready._live_heard(7, spoken("А що таке."), False)
    ready._live_heard(7, spoken("А що таке фонема?"), False)
    ready._live_heard(7, spoken("А що таке фонема?"), True)  # тот же текст второй раз не проверяем
    assert ready.cuts == [7]
    ready._on_candidate(ready._remember("А що таке фонема"), Ended(time.monotonic(), 0.3, 7), None)
    assert len(ready.checker.asked) == 1 and ready.checker.asked[0].endswith(">>> А що таке фонема?")
    assert shown[0] == (7, "", "А що таке")


def test_wrong_guess_is_checked_again(ready):
    ready._live_heard(7, spoken("Що таке фонема?"), False)
    ready._on_candidate(ready._remember("Що таке фонематичний слух у молодших школярів"), Ended(time.monotonic(), 0.3, 7), None)
    assert len(ready.checker.asked) == 2 and "школярів" in ready.checker.asked[1]


def test_check_of_the_next_phrase_is_kept(ready):
    ready._live_heard(8, spoken("Що таке морфема?"), False)
    ready._on_candidate(ready._remember("Що таке фонема"), Ended(time.monotonic(), 0.3, 7), None)
    assert ready._ahead[0] == 8


def test_statements_and_quiet_lessons_ask_nothing(ready):
    ready._live_heard(1, spoken("Сьогодні говоримо про фонетику."), True)
    ready.lecture_quiet = True
    ready._live_heard(2, spoken("Що таке фонема?"), True)
    assert not ready.checker.asked and not ready.cuts


def test_continuation_is_taken_from_live_words(ready):
    ready._cfg["detector"]["rhetorical_wait_ms"] = 300
    ready._remember("Що таке фонема?")
    heard_at, ended = ready._recent[-1][0], Ended(time.monotonic(), 0.3, 7)
    ready._last_onset = ended + 0.01  # заговорил снова
    ready._live_text = (8, "Отже, фонема — це найменша одиниця мови")
    started = time.monotonic()
    assert ready._continuation(ended, heard_at) == ["Отже, фонема — це найменша одиниця мови"]
    assert time.monotonic() - started < 0.5  # конца фразы не ждали
    ready._last_onset = 0
    assert ready._continuation(Ended(time.monotonic(), 0.3, 7), heard_at) == []  # тишина: ждут ответа
    assert time.monotonic() - started < 0.6
