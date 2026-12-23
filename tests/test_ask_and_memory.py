"""«Спросить сейчас» со списком предложений, память лекции, отбор вопросов по предмету, запрет второй копии."""

import copy
import subprocess
import sys
import threading
import time
from collections import deque
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import Qt

from smart_overlay import __main__ as entry
from smart_overlay import config, single_instance
from smart_overlay import pipeline as pipeline_module
from smart_overlay.app import Controller
from smart_overlay.config import DEFAULTS
from smart_overlay.history import HistoryStore
from smart_overlay.llm import Aside, Question, QuestionCheck, Repeat, Request, Unfinished, check_result
from smart_overlay.pipeline import Events, Pipeline
from smart_overlay.usage import UsageStore

DIRECT = Qt.ConnectionType.DirectConnection


class Fake:
    provider = "gemini"
    answer_model = check_model = "gemini-x"

    def __init__(self, provider="gemini"):
        self.provider = provider
        self.requests, self.seen, self.replies = [], [], []

    def check_question(self, transcript):
        self.seen.append(transcript)
        return self.replies.pop(0) if self.replies else None

    def answer(self, request, screenshot):
        self.requests.append(request)
        yield ""  # модель думает
        yield "**Відповідь** коротко\n"
        yield "далі"


@pytest.fixture
def run(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["screenshot"]["enabled"] = False
    cfg["ai"]["provider"] = "gemini"
    cfg["detector"].update(early_answer="never", rhetorical_wait_ms=0)
    history = HistoryStore(tmp_path / "history.sqlite3", tmp_path / "shots")
    runner = Pipeline(cfg, Events(), history, UsageStore(None))
    runner.fake = runner._clients["gemini"] = Fake()
    yield runner
    runner.stop()
    history.close()


def say(runner, *phrases, ago=0.0):
    """Фразы, распознанные ago секунд назад (с шагом в секунду)."""
    now = time.monotonic() - ago
    for index, text in enumerate(phrases):
        runner._recent.append((now - (len(phrases) - index), text))


def candidate(runner, text, reply=None):
    runner.fake.replies.append(reply if reply is not None else Question.of(text, "easy"))
    lines = runner._remember(text)
    runner._on_candidate(lines, time.monotonic(), None, runner._recent[-1][0])


# ---------- список предложений ----------

def test_sentences_newest_first_split_and_joined(run):
    say(run, "Перша думка. Що таке термін?", "А який особливий зміст", "вона мала в Україні?", "Так.")
    items = run.recent_sentences()
    assert [i["text"] for i in items] == ["А який особливий зміст вона мала в Україні?", "Що таке термін?", "Перша думка."]
    assert [i["question"] for i in items] == [True, True, False]


def test_sentences_are_limited(run):
    say(run, *[f"Речення номер {i}." for i in range(30)])
    items = run.recent_sentences()
    assert len(items) == pipeline_module.PICK_LIMIT and items[0]["text"] == "Речення номер 29."


def test_picked_sentence_is_marked_and_keeps_what_was_said_after(run):
    say(run, "Говоримо про метанол.", "Що таке ан? Подумайте.", "Це про насичені вуглеводні.")
    item = next(i for i in run.recent_sentences() if i["text"] == "Що таке ан?")
    run.ask_sentence(item["moment"], item["text"]).result()
    request = run.fake.requests[0]
    assert ">>> Що таке ан? Подумайте." in request and "— Це про насичені вуглеводні." in request
    assert request.endswith("Вопрос: Що таке ан?") and "сам выбрал" in request
    assert next(i for i in run.recent_sentences() if i["text"] == "Що таке ан?")["answered"]
    event = run._history.events()[0]
    assert event["kind"] == "manual" and event["status"] == "answered" and event["answer"].startswith("**Відповідь**")


# ---------- память лекции ----------

def test_claude_gets_less_of_the_lecture_than_gemini(run):
    claude = run._clients["claude"] = Fake("claude")
    say(run, "Давня схема класифікації.", ago=1500)
    say(run, *["Проміжна фраза."] * 3, ago=800)
    say(run, "Остання фраза.")
    run._answer("Скільки груп?", kind="manual")
    run._answer("Скільки груп?", kind="manual", service="claude")
    assert "Давня схема" in run.fake.requests[0]
    assert "Давня схема" not in claude.requests[0] and "Остання фраза" in claude.requests[0]


def test_memory_stops_at_a_long_break(run):
    say(run, "Інша пара.", ago=1200)
    say(run, "Нова пара.")
    assert run._recent_lines(3600) == ["Нова пара."]


def test_memory_survives_restart(run, tmp_path):
    run._history.add_phrase("Метанол складається з трьох елементів.")
    run._history.session = "другий запуск"
    again = Pipeline(run._cfg, Events(), run._history, UsageStore(None))
    again._restore_speech()
    assert again._recent_lines(600) == ["Метанол складається з трьох елементів."]
    successor = Pipeline(run._cfg, Events(), run._history, UsageStore(None))
    again._remember_question("Що таке метанол?")
    again.stop(successor)
    again._remember("Остання фраза прежнього конвеєра.")
    assert successor._recent_lines(600)[-1] == "Остання фраза прежнього конвеєра."
    assert successor._recent_questions()[0] == ["Що таке метанол?"]
    successor.stop()


def test_fragments_are_searched_by_the_question_not_the_whole_talk(run):
    request = run._build_request("Що таке метанол?", ["Довга розмова про погоду."] * 20 + ["Метанол, прошу."], "Метанол, прошу.")
    assert isinstance(request, Request) and request.query.count("Що таке метанол?") == 3
    assert request.query.count("погоду") == 2


def test_previous_answers_are_shown_to_the_next_one(run):
    say(run, "Фраза.")
    run._answer("Що таке мет?", kind="manual")
    run._answer("Що таке ан?", kind="manual")
    assert "* Що таке мет? — **Відповідь** коротко" in run.fake.requests[1]


# ---------- отбор вопросов ----------

def check(kind, **fields):
    return check_result(QuestionCheck(**{"topic": "т", "subject": "", "kind": kind, "question": "Що це?",
                                         "repeats_recent": False, "difficulty": "easy", **fields}))


def test_check_result_kinds():
    assert type(check("content")) is Question and type(check("content", repeats_recent=True)) is Repeat
    assert type(check("organizational")) is Aside and type(check("unfinished", question="")) is Unfinished
    assert check("rhetorical") is None and check("none") is None and check("content", question=" ") is None


def test_organizational_question_is_not_answered(run):
    candidate(run, "Коли здавати контрольну?", Aside.of("Коли здавати контрольну?", "easy"))
    assert not run.fake.requests
    assert run._history.events()[0]["status"] == "organizational"
    assert run._history.events("rejected")


def test_unfinished_question_waits_for_its_end(run):
    run.fake.replies = [Unfinished.of("…", ""), Question.of("Які особливості мала перебудова в Україні?", "medium")]
    lines = run._remember("А які особливості мала")
    heard_at = run._recent[-1][0]
    timer = threading.Timer(0.3, run._remember, ["перебудова в Україні"])
    timer.start()
    run._on_candidate(lines, time.monotonic(), None, heard_at)
    assert ">>> А які особливості мала перебудова в Україні" in run.fake.seen[1]
    assert run.fake.requests


def test_unfinished_question_without_end_is_dropped(run, monkeypatch):
    monkeypatch.setattr(pipeline_module, "UNFINISHED_WAIT_S", 0.1)
    candidate(run, "Можна питання?", Unfinished.of("…", ""))
    assert not run.fake.requests and run._history.events()[0]["status"] == "not_question"


def test_repeat_without_recent_questions_is_answered(run):
    candidate(run, "Скільки груп буде?", Repeat.of("Скільки груп буде?", "easy"))
    assert run.fake.requests


def test_subject_hint_after_several_questions_in_a_row(run):
    ids = [preset("Укр Мова"), preset("Хімія")]
    run._cfg["presets"] = {"active": ids[0]["id"], "items": ids}
    hints = []
    run._events.subject_hint.connect(hints.append, DIRECT)
    for subject in ("Хімія", "Укр Мова", "Хімія", "Хімія"):
        run._note_subject(Question.of("?", "", subject))
    assert not hints
    run._note_subject(Question.of("?", "", "Хімія"))
    assert hints == [ids[1]["id"]]


def preset(name):
    return {"id": name + "-id", "name": name, "context": "", "files": [], "hidden": False}


def test_two_halves_of_one_question_give_one_answer(run):
    assert run._claim_question("Які особливості мала перебудова?")
    assert not run._claim_question("Які особливості мала перебудова")
    run.fake.replies = [Unfinished.of("…", ""), Question.of("Які риси мала перебудова в Україні?", "medium"),
                        Repeat.of("Які риси мала перебудова в Україні?", "medium")]
    lines = run._remember("А які особливості мала")
    heard_at = run._recent[-1][0]
    run._remember("перебудова в Україні?")
    run._recent_questions = lambda after=0: ([], 0) if not after and len(run.fake.seen) == 0 else (["Перебудова?"], 1)
    run._on_candidate(lines, time.monotonic(), None, heard_at)
    assert ">>> А які особливості мала перебудова в Україні?" in run.fake.seen[2]  # сверка — по целому вопросу
    assert not run.fake.requests


def test_long_continuation_is_waited_for(run, monkeypatch):
    monkeypatch.setattr(pipeline_module, "UNFINISHED_WAIT_S", 0.2)
    ended_at = time.monotonic()
    heard_at = run._remember("Можна питання?") and run._recent[-1][0]
    run._last_onset = ended_at + 0.1  # уже говорят дальше, но фраза ещё не распознана
    threading.Timer(0.6, run._remember, ["Чому складні слова мають три групи"]).start()
    assert run._next_phrases(heard_at, 0.2, ended_at) == ["Чому складні слова мають три групи"]


def test_reask_to_claude_keeps_its_limit(run):
    claude = run._clients["claude"] = Fake("claude")
    say(run, "Давня схема.", ago=1300)
    say(run, *["Проміжна фраза."] * 3, ago=700)
    say(run, "Скільки груп?")
    numbers = []
    run._events.question.connect(lambda number, *rest: numbers.append(number), DIRECT)
    run._answer("Скільки груп?", kind="manual", heard="Скільки груп?")
    run.reask(numbers[0], "claude").result()
    assert "Давня схема" in run.fake.requests[0] and "Давня схема" not in claude.requests[0]
    assert ">>> Скільки груп?" in claude.requests[0]


def test_new_hotkey_yields_to_the_users_own(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[hotkeys]\npause = "Ctrl+Alt+Z"\n', encoding="utf-8")
    cfg = config.load_config(path)
    assert cfg["hotkeys"]["reopen"] == "" and not config.validate({"answers": {"width": 600}}, cfg)[1]
    path.write_text('[hotkeys]\npause = "ctrl+alt+p"\n', encoding="utf-8")
    assert config.load_config(path)["hotkeys"]["reopen"] == "ctrl+alt+z"


# ---------- окна: закрытие, возврат, список по клавише ----------

@pytest.fixture
def ctl():
    c = Controller.__new__(Controller)
    super(Controller, c).__init__()
    c.pipeline, c.overlay, c._tray_rebuild, c.store = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    c.store.get.return_value = copy.deepcopy(DEFAULTS)
    c.runtime = {"overlay_visible": True, "move_mode": False}
    c.answers, c._closed_answers, c._ask_items = {}, deque(maxlen=3), None
    c.pipeline.recent_sentences.return_value = [
        {"moment": 5.0, "text": "Що таке термін?", "time": "12:00", "question": True, "answered": False}]
    return c


def test_closing_a_window_stops_the_answer_and_it_can_be_reopened(ctl, monkeypatch):
    stopped = []
    monkeypatch.setattr("smart_overlay.app.cancel_answer", stopped.append)
    window = MagicMock()
    window.snapshot.return_value = {"id": 7, "finished": False, "text": "пів", "ending": None, "place": (1, 2, 520, 0),
                                    "fields": {"service": "claude", "strings": {}, "other": ("gemini", "Gemini")}}
    ctl.answers[7] = window
    ctl._on_answer_closed(7)
    assert stopped == [7] and not ctl.answers
    ctl.overlay.set_closed_answers.assert_called_with(1)

    made = []
    ctl.pipeline.renew_answer.return_value = 8
    ctl._answer_window = lambda number, fields: made.append((number, fields)) or MagicMock()
    ctl.reopen_answer()
    assert made[0][0] == 8 and made[0][1]["other"] == ("claude", "Claude")  # оборванный — ответить заново той же моделью
    assert 8 in ctl.answers and not ctl._closed_answers
    ctl.reopen_answer()  # больше нечего возвращать
    assert len(made) == 1


def test_hotkey_opens_the_list_then_answers_the_last_question(ctl):
    ctl.ask_by_hotkey()
    assert ctl._ask_items and not ctl.pipeline.ask_now.called
    ctl.ask_by_hotkey()
    assert ctl._ask_items is None and ctl.pipeline.ask_now.call_count == 1
    ctl.runtime["overlay_visible"] = False
    ctl.ask_by_hotkey()
    assert ctl.pipeline.ask_now.call_count == 2 and ctl._ask_items is None


def test_picking_a_sentence(ctl):
    ctl.toggle_ask()
    ctl._on_ask_picked("0")
    ctl.pipeline.ask_sentence.assert_called_once_with(5.0, "Що таке термін?")
    ctl._on_ask_picked("0")  # список уже закрыт — запоздалый клик ничего не делает
    ctl.toggle_ask()
    ctl._on_ask_picked("99")
    assert ctl.pipeline.ask_sentence.call_count == 1


# ---------- вторая копия ----------

@pytest.mark.skipif(sys.platform != "win32", reason="замок — объект Windows")
def test_second_copy_does_not_start(monkeypatch):
    name = f"Local\\SmartOverlay-test-{time.time_ns()}"
    code = ("import sys; from smart_overlay.single_instance import take_lock; print(take_lock(sys.argv[1]), flush=True); "
            "sys.stdin.readline()")
    first = subprocess.Popen([sys.executable, "-c", code, name], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert first.stdout.readline().strip() == "True"
        monkeypatch.setattr(single_instance, "_lock_handle", None)
        assert not single_instance.take_lock(name)
        first.kill()  # даже убитый процесс замок отпускает (python из venv — обёртка: сам он завершается чуть позже)
        first.wait()
        deadline = time.monotonic() + 5
        while not (taken := single_instance.take_lock(name)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert taken
        single_instance.release_lock()
        assert single_instance._lock_handle is None
    finally:
        first.kill()


def test_start_waits_for_the_first_copy_to_answer(monkeypatch):
    answers = iter([False, False, True])
    monkeypatch.setattr(entry, "signal_running_instance", lambda open_settings: next(answers))
    monkeypatch.setattr(entry, "take_lock", lambda: False)
    monkeypatch.setattr(entry.time, "sleep", lambda seconds: None)
    assert entry.another_copy_works(True)
