"""Банк ответов: разбор файла с вопросами, поиск по номеру и по тексту, генерация, хранение и ответ без модели."""

import base64
import copy
import io
import json
import threading
import zipfile

import pytest

from smart_overlay import answer_bank, pipeline
from smart_overlay.answer_bank import AnswerBank, BankItem, bare_number, lookup, match, number_references
from smart_overlay.bank_generator import BankJobs
from smart_overlay.config import DEFAULTS, ConfigStore, new_preset
from smart_overlay.history import HistoryStore
from smart_overlay.i18n import set_language
from smart_overlay.pipeline import Events, Pipeline
from smart_overlay.settings_server import SettingsServer
from smart_overlay.usage import Usage, UsageStore

PRESET = "Укр Мова"


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    set_language("ru")
    monkeypatch.setattr(answer_bank, "BANK_DIR", tmp_path / "banks")
    answer_bank._cache.clear()
    return tmp_path / "banks"


def _bank(*questions: str, answered: bool = True) -> AnswerBank:
    return AnswerBank(PRESET, [BankItem(i + 1, q, f"Відповідь {i + 1}" if answered else "")
                               for i, q in enumerate(questions)])


UA_BANK = (
    "Що таке фонетика?",
    "Що таке фонема і чим вона відрізняється від звуку?",
    "Які є стилі сучасної української літературної мови?",
    "Назвіть основні реквізити ділового документа.",
    "Що вивчає морфологія?",
)


# ---------- разбор файла с вопросами ----------

def _parse(text: str) -> list[tuple[int, str]]:
    return [(item.number, item.question) for item in answer_bank.parse_text(text)]


def test_numbered_formats_keep_their_numbers():
    text = """Питання до семінару
1. Що таке фонетика?
2) Що таке фонема?
Вопрос 3: Что такое морфема?
Питання 4. Які є стилі мови?
Q5 What is a phoneme?
№6 Що таке склад?
**7.** Назвіть реквізити документа."""
    assert _parse(text) == [
        (1, "Що таке фонетика?"), (2, "Що таке фонема?"), (3, "Что такое морфема?"), (4, "Які є стилі мови?"),
        (5, "What is a phoneme?"), (6, "Що таке склад?"), (7, "Назвіть реквізити документа."),
    ]


def test_text_on_the_next_line_and_continuations():
    text = "Питання 3:\nЩо таке фонема?\nНаведіть приклади.\n\nПитання 5\nЩо вивчає морфологія?"
    assert _parse(text) == [(3, "Що таке фонема?\nНаведіть приклади."), (5, "Що вивчає морфологія?")]


def test_plain_lines_are_numbered_in_order_and_a_title_is_skipped():
    text = "Вопросы к экзамену\n\n- Что такое фонетика?\n• Что изучает морфология?\nКакие бывают стили речи?\n"
    assert _parse(text) == [(1, "Что такое фонетика?"), (2, "Что изучает морфология?"),
                            (3, "Какие бывают стили речи?")]


def test_decimals_and_dates_are_not_numbers():
    text = "1. Скільки важить 1.5 кг цукру?\n2. Що сталося 24.08.1991?"
    assert _parse(text) == [(1, "Скільки важить 1.5 кг цукру?"), (2, "Що сталося 24.08.1991?")]


def test_repeated_numbers_are_renumbered():
    text = "Тема 1\n1. Перше?\n2. Друге?\nТема 2\n1. Третє?\n2. Четверте?"
    assert [n for n, _ in _parse(text)] == [1, 2, 3, 4]


def _docx(paragraphs: list[tuple[str, bool]]) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    numbering = '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="4"/></w:numPr></w:pPr>'
    body = "".join(f"<w:p>{numbering if listed else ''}<w:r><w:t>{text}</w:t></w:r></w:p>" for text, listed in paragraphs)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>')
    return buffer.getvalue()


def test_word_auto_numbered_list_keeps_numbers_and_skips_the_title():
    data = _docx([("Питання до заняття", False), ("Що таке фонетика", True), ("Що таке фонема", True),
                  ("Що вивчає морфологія", True)])
    items = answer_bank.parse_questions("питання.docx", data)
    assert [(i.number, i.question) for i in items] == [
        (1, "Що таке фонетика"), (2, "Що таке фонема"), (3, "Що вивчає морфологія")]


def test_json_lists():
    data = json.dumps({"questions": [{"id": 10, "question": "Що таке фонема?"}, {"id": 12, "питання": "Що таке склад?"}]},
                      ensure_ascii=False).encode()
    assert [(i.number, i.question) for i in answer_bank.parse_questions("bank.json", data)] == [
        (10, "Що таке фонема?"), (12, "Що таке склад?")]
    data = json.dumps(["1. Перше питання?", "2. Друге питання?"], ensure_ascii=False).encode()
    assert [i.number for i in answer_bank.parse_questions("q.json", data)] == [1, 2]


def test_unsupported_files():
    with pytest.raises(ValueError, match="текстовый"):
        answer_bank.parse_questions("lecture.pdf", b"%PDF-1.7")
    with pytest.raises(ValueError):
        answer_bank.parse_questions("empty.txt", b"   \n  ")


def test_new_questions_keep_existing_answers():
    bank = _bank("Що таке фонема?", "Що таке склад?")
    bank.items[1].edited = True
    merged = answer_bank.merge_questions(bank, answer_bank.parse_text("1. Що таке склад?\n2. Що таке наголос?"), "new.txt")
    assert [(i.number, i.answer, i.edited) for i in merged.items] == [(1, "Відповідь 2", True), (2, "", False)]
    assert merged.source == "new.txt"


# ---------- номера ----------

@pytest.mark.parametrize("text, number", [
    ("Вопрос 3", 3), ("вопрос номер три", 3), ("третий вопрос", 3), ("Ответьте на третий вопрос.", 3),
    ("питання номер три", 3), ("третє питання", 3), ("Перейдемо до третього питання", 3), ("питання 3", 3),
    ("Питання під номером п'ять", 5), ("питання номер пять", 5), ("п'яте питання", 5), ("друге питання", 2),
    ("двадцять п'яте питання", 25), ("двадцать первый вопрос", 21), ("question 3", 3), ("Q3", 3),
    ("the third question", 3), ("question number twelve", 12), ("3-й вопрос", 3), ("3rd question", 3),
    ("Питання сьоме: що таке склад", 7), ("номер четыре", 4), ("вопрос №4", 4), ("вопрос 4", 4),
])
def test_number_references(text, number):
    assert number_references(text)[0] == number


@pytest.mark.parametrize("text", [
    "У меня есть вопрос. Три дня назад всё работало",
    "вопрос три года назад решили",
    "у нас 2 вопроса",
    "5 питань на сьогодні",
    "другой вопрос — про стили",
    "это хороший вопрос",
    "номер телефона",
])
def test_not_number_references(text):
    assert number_references(text) == []


def test_bare_numbers():
    assert [bare_number(t) for t in ("3", "третий", "п'ять", "Третє", "три кота", "")] == [3, 3, 5, 3, None, None]


def test_lookup_by_number_only_among_ready_answers():
    bank = _bank(*UA_BANK)
    bank.items[3].answer = ""
    assert lookup(bank, "питання номер три").number == 3
    assert lookup(bank, "Третє питання, будь ласка").number == 3
    assert lookup(bank, "вопрос 4") is None  # ответа ещё нет
    assert lookup(bank, "питання 9") is None  # такого вопроса нет
    assert lookup(bank, "3", bare_numbers=True).number == 3
    assert lookup(bank, "3") is None
    assert lookup(None, "питання 3") is None


# ---------- текст вопроса ----------

@pytest.mark.parametrize("text, number", [
    ("Що таке фонетика?", 1),
    ("Скажіть, будь ласка, що таке фонетика", 1),
    ("Так, добре, а що таке фонема і чим вона відрізняється від звуку", 2),
    ("Чим фонема відрізняється від звуку?", 2),
    ("Які стилі сучасної української літературної мови ви знаєте?", 3),
    ("Назвіть реквізити ділового документа", 4),
    ("Що вивчає морфологія", 5),
])
def test_text_hits(text, number):
    hit = match(_bank(*UA_BANK), text)
    assert hit is not None and hit.by == "text" and hit.item.number == number


@pytest.mark.parametrize("text", [
    "Що таке морфема?",  # другого вопроса нет в банке
    "Фонетика вивчає звуки, а тепер скажіть, що таке синтаксис і навіщо він потрібен",
    "Які документи ви знаєте?",
    "Що таке?",
    "Розкажіть про свої враження від заняття",
])
def test_text_near_misses(text):
    assert match(_bank(*UA_BANK), text) is None


def test_two_similar_questions_are_not_guessed():
    bank = _bank("Що таке реквізити документа?", "Що таке реквізити наказу?")
    assert match(bank, "Що таке реквізити?") is None
    assert lookup(bank, "Що таке реквізити наказу").number == 2


def test_spoken_question_text_wins_over_a_mentioned_number():
    hit = match(_bank(*UA_BANK), "Третє питання: що таке фонема і чим вона відрізняється від звуку?")
    assert hit.by == "text" and hit.item.number == 2


# ---------- хранение ----------

def test_storage_round_trip_rename_and_active_bank(storage):
    answer_bank.save_bank(_bank(*UA_BANK))
    assert answer_bank.load_bank(PRESET).items[2].question == UA_BANK[2]
    cfg = copy.deepcopy(DEFAULTS)
    cfg["presets"]["items"] = [{"id": PRESET, "name": "Мова", "context": "", "files": []}]
    cfg["presets"]["active"] = PRESET
    assert len(answer_bank.active_bank(cfg).ready) == 5
    cfg["presets"]["active"] = ""
    assert answer_bank.active_bank(cfg) is None


def test_bank_stored_by_name_moves_to_the_preset_id():
    answer_bank.save_bank(_bank(*UA_BANK))  # раньше ключом было название пресета
    preset = new_preset(PRESET)
    answer_bank.migrate_banks([preset, new_preset("Інше")])
    assert answer_bank.load_bank(PRESET).items == []
    moved = answer_bank.load_bank(preset["id"])
    assert moved.preset == preset["id"] and len(moved.items) == 5
    answer_bank.migrate_banks([{**preset, "name": "Українська мова"}])  # переименовали — банк на месте
    assert len(answer_bank.load_bank(preset["id"]).items) == 5


def test_unreadable_old_bank_is_kept():
    preset = new_preset(PRESET)
    old = answer_bank.bank_path(PRESET)
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("{сломан", encoding="utf-8")
    answer_bank.migrate_banks([preset])
    assert old.exists() and not answer_bank.bank_path(preset["id"]).exists()


# ---------- генерация ----------

class FakeClient:
    answer_model = "fake-model"
    provider = "claude"

    def __init__(self, on_usage, fail: bool = False, gate: threading.Event | None = None):
        self.on_usage = on_usage
        self.fail = fail
        self.gate = gate
        self.requests: list[str] = []

    def answer(self, request, screenshot):
        self.requests.append(request)
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail:
            raise RuntimeError("нет сети")
        question = request.rpartition("Вопрос: ")[2]
        yield "Відповідь на: "
        yield question
        usage = Usage("claude", "claude-haiku-5-5", input=1000, output=200)
        self.on_usage(usage)
        yield usage


def _cfg() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["presets"]["items"] = [{"id": PRESET, "name": PRESET, "context": "Семінар з української мови", "files": []}]
    return cfg


def test_generation_fills_missing_answers_and_records_usage():
    answer_bank.save_bank(_bank("Що таке фонема?", "Що таке склад?", answered=False))
    answer_bank.save_bank(AnswerBank(PRESET, [BankItem(1, "Що таке фонема?"), BankItem(2, "Що таке склад?", "Є")]))
    usage = UsageStore(None)
    seen = {}

    def factory(cfg, on_usage):
        seen["active"] = cfg["presets"]["active"]
        seen["client"] = FakeClient(on_usage)
        return seen["client"]

    jobs = BankJobs(_cfg, usage, factory)
    assert jobs.start(PRESET) == ""
    jobs.wait(PRESET, 5)
    bank = answer_bank.load_bank(PRESET)
    assert bank.items[0].answer == "Відповідь на: Що таке фонема?" and bank.items[0].model == "fake-model"
    assert bank.items[1].answer == "Є"  # уже был — не трогаем
    assert seen["active"] == PRESET  # инструкции и файлы — этого пресета
    assert len(seen["client"].requests) == 1
    state = jobs.state(PRESET)
    assert state["done"] == 1 and not state["running"] and state["cost"]
    assert usage.today("claude") > 0
    assert jobs.start(PRESET) != ""  # всё готово — нечего генерировать

    assert jobs.start(PRESET, [2]) == ""  # перегенерировать один вопрос
    jobs.wait(PRESET, 5)
    assert answer_bank.load_bank(PRESET).items[1].answer == "Відповідь на: Що таке склад?"

    edited = jobs.edit(PRESET, 1, "  Своя відповідь  ")
    assert edited.items[0].answer == "Своя відповідь" and edited.items[0].edited


def test_generation_stops_after_repeated_errors():
    answer_bank.save_bank(_bank(*UA_BANK, answered=False))
    jobs = BankJobs(_cfg, None, lambda cfg, on_usage: FakeClient(on_usage, fail=True))
    assert jobs.start(PRESET) == ""
    jobs.wait(PRESET, 5)
    state = jobs.state(PRESET)
    assert state["error"] and state["failed"] >= 3 and state["done"] == 0
    assert all(not item.answer for item in answer_bank.load_bank(PRESET).items)
    assert any(item.error for item in answer_bank.load_bank(PRESET).items)


def test_generation_can_be_cancelled():
    answer_bank.save_bank(_bank(*UA_BANK, answered=False))
    gate = threading.Event()
    jobs = BankJobs(_cfg, None, lambda cfg, on_usage: FakeClient(on_usage, gate=gate))
    assert jobs.start(PRESET) == ""
    assert jobs.start(PRESET) != ""  # уже идёт
    jobs.cancel(PRESET)
    gate.set()
    jobs.wait(PRESET, 5)
    assert jobs.state(PRESET)["cancelled"]
    assert all(not item.answer for item in answer_bank.load_bank(PRESET).items)


def test_settings_server_upload_and_edit(tmp_path):
    store = ConfigStore(tmp_path / "config.toml")
    store.update(lambda cfg: cfg["presets"].update(items=[{"id": PRESET, "name": PRESET, "context": "", "files": []}]))
    history = HistoryStore(tmp_path / "history.sqlite3", tmp_path / "shots")
    server = SettingsServer(store, history, lambda old, new: None, dict, lambda *a: None, lambda *a: None,
                            lambda *a: None, UsageStore(None))
    try:
        data = base64.b64encode("Питання 1. Що таке фонема?\nПитання 2. Що таке склад?".encode()).decode()
        code, reply = server.bank_action("questions", {"preset": PRESET, "name": "питання.txt", "data": data})
        assert reply["ok"] and [i["number"] for i in reply["bank"]["items"]] == [1, 2]
        code, reply = server.bank_action("answer", {"preset": PRESET, "number": 2, "answer": "Склад — це…"})
        assert reply["bank"]["items"][1]["answer"] == "Склад — це…"
        assert server.get_bank({"preset": [PRESET]})["bank"]["source"] == "питання.txt"
        code, reply = server.bank_action("questions", {"preset": "Чужий", "name": "a.txt", "data": data})
        assert not reply["ok"]
    finally:
        server._httpd.server_close()
        history.close()


# ---------- конвейер ----------

class NoModel:
    answer_model = "must-not-be-used"
    check_model = "must-not-be-used"
    provider = "gemini"

    def __init__(self):
        self.calls = 0

    def check_question(self, transcript):
        self.calls += 1
        return None

    def answer(self, request, screenshot):
        self.calls += 1
        yield "ответ модели"


@pytest.fixture
def runner(tmp_path):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["screenshot"]["enabled"] = False
    cfg["presets"]["items"] = [{"id": PRESET, "name": PRESET, "context": "", "files": []}]
    cfg["presets"]["active"] = PRESET
    history = HistoryStore(tmp_path / "history.sqlite3", tmp_path / "shots")
    runner = Pipeline(cfg, Events(), history)
    runner.model = runner._clients["gemini"] = NoModel()
    runner.signals = []
    runner._events.question.connect(lambda *args: runner.signals.append(("question", *args)))
    runner._events.answer_chunk.connect(lambda *args: runner.signals.append(("chunk", *args)))
    runner._events.answer_done.connect(lambda *args: runner.signals.append(("done", *args)))
    runner.history = history
    answer_bank.save_bank(_bank(*UA_BANK))
    yield runner
    runner.stop()
    history.close()


def test_spoken_number_answers_from_the_bank_without_the_model(runner):
    heard = "Так, питання номер три"
    assert runner._is_candidate(heard, [])  # не вопрос по форме, но есть в банке
    runner._on_candidate(["Починаємо семінар", heard], None, None)
    assert runner.model.calls == 0
    kinds = [s[0] for s in runner.signals]
    assert kinds == ["question", "chunk", "done"]
    answer_id = runner.signals[0][1]
    assert runner.signals[0][2] == UA_BANK[2]
    assert runner.signals[1][1:] == (answer_id, "Відповідь 3")
    assert runner.signals[2][1:] == (answer_id, "Из банка ответов · вопрос 3")
    event = runner.history.events()[0]
    assert event["status"] == "answered" and event["answer"] == "Відповідь 3" and event["question"] == UA_BANK[2]
    assert runner.can_reask(answer_id)

    runner._on_candidate([heard], None, None)  # повтор через секунду — второе окно не нужно
    assert len(runner.signals) == 3 and runner.history.events()[0]["status"] == "repeat"


def test_typed_or_checked_question_text_hits_the_bank(runner):
    runner._answer("Чим фонема відрізняється від звуку?", kind="manual")
    assert runner.model.calls == 0 and runner.signals[2][2] == "Из банка ответов · вопрос 2"


def test_bank_miss_asks_the_model_as_before(runner):
    runner._answer("Що таке синтаксис?", kind="manual")
    assert runner.model.calls == 1
    assert [s[0] for s in runner.signals] == ["question", "chunk", "done"]
    assert runner.signals[1][2] == "ответ модели"


def test_asking_another_model_skips_the_bank(runner):
    runner._answer("питання 3", kind="reask", service="gemini")
    assert runner.model.calls == 1


def test_no_active_preset_means_no_bank(runner):
    runner._cfg = {**runner._cfg, "presets": {**runner._cfg["presets"], "active": ""}}
    runner._answer("питання 3", kind="manual")
    assert runner.model.calls == 1
    assert pipeline._running == {}


def test_typed_bare_number_in_chat_opens_the_bank_answer(runner):
    calls = []
    runner._workers.submit = lambda fn, *args, **kwargs: calls.append(1) or fn(*args, **kwargs)  # без потока
    runner.ask_text(" 3 ")
    assert calls and runner.model.calls == 0
    assert runner.signals[1][2] == "Відповідь 3"
    assert runner.history.events()[0]["kind"] == "manual"


def test_bare_number_in_speech_is_not_a_bank_reference(runner):
    runner._answer(None, kind="manual", context=["3"])
    assert runner.model.calls == 1


def test_chat_lists_ready_bank_questions(runner):
    assert [q["number"] for q in runner.bank_questions()] == [1, 2, 3, 4, 5]
    assert runner.ask_text("   ") is None
