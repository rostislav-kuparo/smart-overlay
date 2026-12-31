"""Детектор (украинский, имя), поиск фрагментов, JSON-расшифровки, дневной лимит Claude и «переспросить»."""

import copy
import json
import time

import pytest
from PySide6.QtCore import Qt

from smart_overlay import context_files
from smart_overlay.config import DEFAULTS
from smart_overlay.context_files import ContextFile
from smart_overlay.detector import looks_like_question, mentions_name, name_stems
from smart_overlay.history import HistoryStore
from smart_overlay.i18n import set_language
from smart_overlay.llm import ContextPack, Question, Repeat
from smart_overlay.pipeline import Events, LimitReached, Pipeline
from smart_overlay.retrieval import FragmentIndex
from smart_overlay.usage import Usage, UsageStore


@pytest.mark.parametrize("text", [
    "А що таке ускладнення",  # без знака вопроса, после «а»
    "Так, добре, а скажіть, будь ласка, що таке реквізити",
    "Чим ускладнюється речення",
    "Ну, по-перше, давайте напишемо, навіщо",
    "Хто знає",
    "Чи є у вас питання",
    "Так, а в якому році це було",
    "Хорошо, а как работает сборщик мусора",
    "Наведіть приклад",
])
def test_ukrainian_and_mid_phrase_questions(text):
    assert looks_like_question(text)


@pytest.mark.parametrize("text", [
    "Я бачу, що люди в цьому файлі є.",
    "Так, значить, дивіться, реферат складається зі вступу основної частини та заключної частини.",
    "Добре, все, народ, працюйте.",
    "Я думаю, що ви бачите, що в мене другий дельтаплан.",
    "Я думаю, что это хорошая идея.",
])
def test_ukrainian_statements(text):
    assert not looks_like_question(text)


def test_name_in_any_case():
    stems = name_stems(["Ростислав", "Ростик"])
    assert mentions_name("Так, Ростиславе, слухаю вас", stems)
    assert mentions_name("Ростислава, ви ж там головний", stems)  # так Whisper иногда пишет звательный падеж
    assert not mentions_name("Так, Євген, бачу", stems)
    assert not mentions_name("Так, Ростислав", [])


def test_fragments_find_the_right_lecture_part():
    filler = "Ребята, давайте відкриємо презентацію і подивимося на наступний слайд. " * 30
    lectures = [
        ContextFile("лекція 1.txt", "text/plain", (filler + "\nРеквізити – це складові частини документа. "
                                                   "Перший реквізит – це титульний аркуш.\n" + filler).encode()),
        ContextFile("лекція 2.txt", "text/plain", (filler + "\nТезовий план складається з двоскладних "
                                                   "поширених речень.\n" + filler).encode()),
    ]
    index = FragmentIndex(lectures)
    found = index.search("Вопрос: що таке реквізити документа?", budget_tokens=600)
    assert found and all(chunk.file == "лекція 1.txt" for chunk in found)
    assert any("титульний аркуш" in chunk.text for chunk in found)
    assert sum(len(c.text) for c in found) // 3 <= 600  # бюджет соблюдён

    pack = ContextPack(index=index, searched=["лекція 1.txt", "лекція 2.txt"], budget_tokens=600)
    assert "титульний аркуш" in pack.fragments_for("Расшифровка: …\n\nВопрос: що таке реквізити")


def test_whisper_json_becomes_plain_text(tmp_path, monkeypatch):
    monkeypatch.setattr(context_files, "CONTEXT_DIR", tmp_path)
    data = {"file": "lecture.m4a", "language": "uk", "duration": 928.7, "text": "Повний текст лекції. " * 120,
            "segments": [{"start": 4.3, "end": 16.36, "text": "Повний текст лекції.", "avg_logprob": -0.19},
                         {"start": 17.0, "end": 19.0, "text": "Окрема репліка студента?", "no_speech_prob": 0.1}]}
    record = context_files.store_upload("lecture.json", json.dumps(data, ensure_ascii=False).encode())
    text = context_files.load([record])[0].text
    assert record["mime"] == "text/plain" and record["tokens"] > 0
    assert "Окрема репліка студента?" in text
    assert text.count("Повний текст лекції.") == 120  # сегмент, повторяющий полный текст, выброшен
    assert "avg_logprob" not in text and "4.3" not in text and "lecture.m4a" not in text


@pytest.fixture
def pipeline(tmp_path):
    set_language("ru")
    cfg = copy.deepcopy(DEFAULTS)
    cfg["screenshot"]["enabled"] = False
    cfg["ai"]["provider"] = "claude"
    cfg["claude"]["daily_limit"] = 1.0
    history = HistoryStore(tmp_path / "history.sqlite3", tmp_path / "shots")
    runner = Pipeline(cfg, Events(), history, UsageStore(None))
    yield runner
    runner.stop()
    history.close()


class Fake:
    def __init__(self, provider, answer_model):
        self.provider, self.answer_model, self.check_model = provider, answer_model, answer_model
        self.requests = []

    def check_question(self, transcript):
        return transcript.splitlines()[-1].removeprefix(">>> ")

    def answer(self, request, screenshot):
        self.requests.append(request)
        yield f"ответ {self.provider}"
        yield Usage(self.provider, self.answer_model, input=1000, output=100)


def test_claude_daily_limit_switches_to_gemini(pipeline):
    claude, gemini = Fake("claude", "claude-opus-5-5"), Fake("gemini", "gemini-x")
    pipeline._clients.update(claude=claude, gemini=gemini)
    pipeline._usage.add(Usage("claude", "claude-opus-5-5", output=60_000))  # ≈ $1.20 — больше лимита
    pipeline._cfg["gemini"]["api_key"] = "key"
    opened = []
    pipeline._events.question.connect(lambda *args: opened.append(args))
    pipeline._answer("Вопрос?", kind="manual")
    assert gemini.requests and not claude.requests
    assert "лимит Claude" in opened[0][2] and opened[0][3] == "gemini"

    pipeline._cfg["gemini"]["api_key"] = ""  # без ключа Gemini подменить некем — честная ошибка
    with pytest.raises(LimitReached):
        pipeline._choose_provider(None)


def test_reask_with_the_other_model_and_usage_is_counted(pipeline):
    claude, gemini = Fake("claude", "claude-opus-5-5"), Fake("gemini", "gemini-x")
    pipeline._clients.update(claude=claude, gemini=gemini)
    pipeline._cfg["ai"]["provider"] = "gemini"
    ids, done = [], []
    direct = Qt.ConnectionType.DirectConnection  # сигналы из рабочего потока без цикла событий Qt
    pipeline._events.question.connect(lambda answer_id, *rest: ids.append(answer_id), direct)
    pipeline._events.answer_done.connect(lambda answer_id, usage: done.append(usage), direct)
    pipeline._answer("Що таке реквізити?", kind="manual", context=["Що таке реквізити?"])
    pipeline.reask(ids[0], "claude").result()
    assert claude.requests == gemini.requests  # тот же вопрос с тем же контекстом
    assert "вывод 100 ток." in done[0] and "$" not in done[0]  # у Gemini цены нет
    assert "≈ $" in done[1]


def test_addressed_by_name_makes_next_phrase_a_candidate(pipeline):
    names = ["Ростислав"]
    assert pipeline._is_candidate("Так, Ростиславе.", names)
    assert pipeline._is_candidate("Ну там у нас ще демонстрація", names)  # следующая фраза после обращения
    pipeline._addressed_until = time.monotonic() - 1
    assert not pipeline._is_candidate("Ну там у нас ще демонстрація", names)


def test_gemini_checks_while_claude_answers(pipeline):
    claude, gemini = Fake("claude", "claude-opus-5-5"), Fake("gemini", "gemini-flash-lite")
    checks = []
    gemini.check_question = lambda transcript: checks.append(transcript) or "Що таке реквізити?"
    pipeline._clients.update(claude=claude, gemini=gemini)
    pipeline._cfg["gemini"]["api_key"] = "key"
    pipeline._cfg["detector"]["early_answer"] = "never"
    pipeline._on_candidate(["Що таке реквізити"], time.monotonic(), None)
    assert checks and claude.requests and not gemini.requests  # проверил Gemini, ответил Claude
    pipeline._cfg["detector"]["check_by"] = "same"
    assert pipeline._checker(claude) is claude


def _rhetorical_setup(pipeline):
    gemini = Fake("gemini", "gemini-x")
    seen = []

    def check(transcript):
        seen.append(transcript)
        if "+++ Семантичне поле – це" in transcript:
            return None  # с продолжением видно, что лектор ответил сам
        return transcript.splitlines()[-1].removeprefix(">>> ")

    gemini.check_question = check
    pipeline._clients["gemini"] = gemini
    pipeline._cfg["ai"]["provider"] = "gemini"
    pipeline._cfg["detector"]["early_answer"] = "never"
    return gemini, seen


def test_rhetorical_question_is_dropped_when_speaker_continues(pipeline):
    gemini, seen = _rhetorical_setup(pipeline)
    ended_at = time.monotonic()
    lines = pipeline._remember("Що таке семантичне поле")
    heard_at = pipeline._recent[-1][0]
    pipeline._last_onset = ended_at + 0.3  # лектор заговорил почти сразу
    pipeline._remember("Семантичне поле – це сукупність слів, об'єднаних спільним значенням.")
    pipeline._on_candidate(lines, ended_at, None, heard_at)
    assert len(seen) == 2 and "+++" in seen[1]
    assert not gemini.requests  # не ответили
    assert pipeline._history.events()[0]["status"] == "not_question"


def test_question_followed_by_pause_is_answered(pipeline):
    gemini, seen = _rhetorical_setup(pipeline)
    pipeline._cfg["detector"]["rhetorical_wait_ms"] = 200
    lines = pipeline._remember("Що таке семантичне поле")
    pipeline._on_candidate(lines, time.monotonic(), None, pipeline._recent[-1][0])  # тишина после вопроса
    assert len(seen) == 1 and gemini.requests


def test_semantic_repeat_is_skipped(pipeline):
    gemini = Fake("gemini", "gemini-x")
    seen = []

    def check(transcript):
        seen.append(transcript)
        question = transcript.splitlines()[-1].removeprefix(">>> ")
        # модель проверки: «Чому тут ксеро» — то же, что недавний вопрос про ксерокс
        return Repeat(question) if "ксерокс" in transcript and "Чому тут ксеро" in question else question

    gemini.check_question = check
    pipeline._clients["gemini"] = gemini
    pipeline._cfg["ai"]["provider"] = "gemini"
    pipeline._cfg["detector"].update(early_answer="never", rhetorical_wait_ms=0)
    pipeline._on_candidate(pipeline._remember("Чому ксерокс називається ксерокс"), time.monotonic(), None)
    pipeline._on_candidate(pipeline._remember("Чому тут ксеро"), time.monotonic(), None)
    assert "Недавно уже ответили" in seen[1] and "* Чому ксерокс називається ксерокс" in seen[1]
    assert len(gemini.requests) == 1
    assert [e["status"] for e in pipeline._history.events()] == ["repeat", "answered"]


def test_question_confirmed_during_check_is_compared(pipeline):
    """Два почти одновременных кандидата: второй сверяется с первым, который подтвердился, пока шла его проверка."""
    gemini = Fake("gemini", "gemini-x")
    calls = []

    def check(transcript):
        calls.append(transcript)
        if len(calls) == 1:  # пока шла первая проверка, другой поток подтвердил похожий вопрос
            pipeline._remember_question("Чому слово називається саме ксерокс?")
            return "Чому тут ксеро?"
        return Repeat("Чому тут ксеро?")

    gemini.check_question = check
    pipeline._clients["gemini"] = gemini
    pipeline._cfg["ai"]["provider"] = "gemini"
    pipeline._cfg["detector"].update(early_answer="never", rhetorical_wait_ms=0)
    pipeline._on_candidate(pipeline._remember("Чому тут ксеро"), time.monotonic(), None)
    assert len(calls) == 2 and "* Чому слово називається саме ксерокс?" in calls[1]
    assert not gemini.requests


def test_context_toggle_drops_files(tmp_path, monkeypatch):
    monkeypatch.setattr(context_files, "CONTEXT_DIR", tmp_path)
    from smart_overlay.llm import build_pack
    cfg = copy.deepcopy(DEFAULTS)
    record = context_files.store_upload("лекція.txt", "Реквізити – це складові частини документа.".encode())
    cfg["presets"] = {"active": "Пара", "items": [{"id": "Пара", "name": "Пара", "context": "", "files": [record]}]}
    assert build_pack(cfg).names == ["лекція.txt"]
    cfg["files"]["enabled"] = False
    assert build_pack(cfg).names == []


class Auto(Fake):
    """Claude в режиме «авто»: for_level даёт клиента с моделью под вопрос."""
    auto = True

    def __init__(self):
        super().__init__("claude", "claude-opus-5-5")
        self.levels, self.check_level = [], "easy"

    def check_question(self, transcript):
        return Question.of(super().check_question(transcript), self.check_level)

    def for_level(self, level):
        self.levels.append(level)
        chosen = Fake("claude", {"easy": "claude-haiku-5-5", "hard": "claude-opus-5-5"}.get(level, "claude-sonnet-5-5"))
        chosen.requests = self.requests
        return chosen


def test_auto_model_is_chosen_by_the_check(pipeline):
    claude = Auto()
    pipeline._clients["claude"] = claude
    pipeline._cfg["detector"].update(early_answer="always", rhetorical_wait_ms=0, check_by="same")
    shown = []
    pipeline._events.question.connect(lambda *args: shown.append(args[2]))
    pipeline._on_candidate(pipeline._remember("Що таке реквізит"), time.monotonic(), None)
    claude.check_level = "hard"
    pipeline._on_candidate(pipeline._remember("Чому скасували Січ"), time.monotonic(), None)
    # Первый угадан по виду вопроса и не переспрашивается; второй оказался сложнее — отвечает модель посильнее
    assert claude.levels == ["easy", "medium", "hard"] and len(claude.requests) == 3
    assert shown == ["claude-haiku-5-5", "claude-opus-5-5"]  # в окне — модель, которая отвечала


def test_auto_model_for_a_typed_question(pipeline):
    claude = Auto()
    pipeline._clients["claude"] = claude
    pipeline._answer("Обчисліть інтеграл", kind="manual", grab=False)
    assert claude.levels == ["hard"]
