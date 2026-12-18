"""Банк ответов: вопросы к занятию загружают заранее, ответы на них готовятся один раз и показываются мгновенно.

Что здесь есть:
- parse_questions() — список вопросов из файла (txt, md, docx, json): «1.», «1)», «Вопрос 3», «Питання 3:», «Q3»,
  просто строки. Номер из файла сохраняется, а если его нет — вопросы нумеруются по порядку;
- lookup(bank, text) — какой вопрос банка имеется в виду: по номеру («вопрос 3», «третий вопрос», «питання номер
  три», «question 3») или по тексту самого вопроса. Чистая функция: ей пользуются и конвейер (речь), и ручной чат;
- хранение: банк каждого пресета лежит в LOCAL_DIR/answer_banks/<хеш id пресета>.json.

Ошибиться и показать ответ на другой вопрос хуже, чем спросить модель, поэтому поиск по тексту осторожный: сходство
должно быть высоким, а второй по сходству вопрос — заметно дальше первого.
"""

import hashlib
import json
import logging
import math
import re
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .config import LOCAL_DIR, active_preset
from .context_files import IMAGES, MAX_FILE_BYTES, extract_text
from .i18n import msg
from .retrieval import STOP_WORDS, _stem

log = logging.getLogger(__name__)

BANK_DIR = LOCAL_DIR / "answer_banks"
MAX_QUESTIONS = 500
MAX_QUESTION_CHARS = 2000

# ---------- данные ----------


@dataclass
class BankItem:
    number: int
    question: str
    answer: str = ""
    model: str = ""  # какая модель написала ответ (пусто — ещё не готов)
    edited: bool = False  # ответ поправлен вручную
    error: str = ""  # почему не удалось сгенерировать
    updated: float = 0.0


@dataclass
class AnswerBank:
    preset: str  # id пресета
    items: list[BankItem] = field(default_factory=list)
    source: str = ""  # имя файла, из которого взяли вопросы

    def item(self, number: int) -> BankItem | None:
        return next((item for item in self.items if item.number == number), None)

    @property
    def ready(self) -> list[BankItem]:
        """Вопросы, на которые ответ уже есть: искать имеет смысл только среди них."""
        return [item for item in self.items if item.answer.strip()]

    def to_json(self) -> dict:
        return {"version": 1, "preset": self.preset, "source": self.source, "items": [asdict(i) for i in self.items]}

    @classmethod
    def from_json(cls, data: dict) -> "AnswerBank":
        keys = BankItem.__dataclass_fields__
        items = [BankItem(**{k: v for k, v in raw.items() if k in keys}) for raw in data.get("items", [])
                 if isinstance(raw, dict) and isinstance(raw.get("number"), int)]
        return cls(str(data.get("preset", "")), items, str(data.get("source", "")))


# ---------- разбор файла с вопросами ----------

_LABEL = r"(?:вопрос|питання|question|q|№|номер|задание|завдання|task)"
# «Вопрос 3», «Питання №3:», «Q3.», «№ 3)», «Question 3 —» — номер с подписью; текст может быть и на следующей строке
_LABELED = re.compile(rf"^{_LABEL}\s*(?:№|no\.?|n)?\s*(\d{{1,4}})(?:\s*[.):\-–—]+\s*|\s+|$)(.*)$", re.IGNORECASE)
# «3.», «3)» — после точки или скобки обязателен пробел: «1.5 кг» и даты номерами не считаются
_NUMBERED = re.compile(r"^(\d{1,4})\s*[.)](?:\s+|$)(.*)$")
_DECOR = re.compile(r"^[\s#>*_•·▪●◦\-–—]+")  # маркеры списков и разметка Markdown в начале строки
_JSON_TEXT_KEYS = ("question", "q", "text", "питання", "вопрос", "title", "prompt")
_JSON_NUMBER_KEYS = ("number", "num", "n", "no", "id", "номер")


def _clean(line: str) -> str:
    line = line.replace("**", "").replace("__", "").strip()
    return _DECOR.sub("", line).strip()


def _numbered(line: str) -> tuple[int, str] | None:
    for pattern in (_LABELED, _NUMBERED):
        if found := pattern.match(line):
            return int(found.group(1)), found.group(2).strip()
    return None


def _from_text(text: str) -> list[tuple[int | None, str]]:
    lines = [_clean(line) for line in text.splitlines()]
    lines = [line for line in lines if line]
    numbered = [_numbered(line) for line in lines]
    if sum(1 for n in numbered if n is not None) >= 2:
        # Нумерованный список: строки без номера — продолжение предыдущего вопроса, а до первого номера — заголовок
        items: list[list] = []
        for line, found in zip(lines, numbered):
            if found is not None:
                items.append([found[0], found[1]])
            elif items:
                items[-1][1] = f"{items[-1][1]}\n{line}".strip()
        return [(number, question) for number, question in items if question]
    # Просто строки: каждая — вопрос. Заголовок над вопросами со знаком «?» пропускаем.
    asked = [line.endswith("?") for line in lines]
    if lines and sum(asked) >= 0.6 * len(lines):
        lines = lines[asked.index(True):]
    return [(None, line) for line in lines]


def _from_json(data: bytes) -> list[tuple[int | None, str]] | None:
    try:
        root = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None
    if isinstance(root, dict):
        root = next((value for value in root.values() if isinstance(value, list)), None)
    if not isinstance(root, list):
        return None
    items: list[tuple[int | None, str]] = []
    for entry in root:
        number, question = None, ""
        if isinstance(entry, str):
            found = _numbered(_clean(entry))
            number, question = found if found else (None, _clean(entry))
        elif isinstance(entry, dict):
            lowered = {str(k).lower(): v for k, v in entry.items()}
            question = next((str(lowered[k]) for k in _JSON_TEXT_KEYS if isinstance(lowered.get(k), str)), "")
            raw = next((lowered[k] for k in _JSON_NUMBER_KEYS if k in lowered), None)
            if isinstance(raw, int) or (isinstance(raw, str) and raw.strip().isdigit()):
                number = int(raw)
        if question.strip():
            items.append((number, question.strip()))
    return items or None


def _number(items: list[tuple[int | None, str]]) -> list[BankItem]:
    """Номера из файла сохраняем, если они есть у всех вопросов и не повторяются; иначе — по порядку с 1."""
    numbers = [number for number, _ in items]
    keep = all(n is not None and n > 0 for n in numbers) and len(set(numbers)) == len(numbers)
    if not keep and any(n is not None for n in numbers):
        log.info("Номера вопросов в файле неполные или повторяются — нумерую по порядку")
    return [BankItem(number if keep else index + 1, question[:MAX_QUESTION_CHARS])
            for index, (number, question) in enumerate(items[:MAX_QUESTIONS])]


def parse_text(text: str) -> list[BankItem]:
    return _number(_from_text(text))


def parse_questions(name: str, data: bytes) -> list[BankItem]:
    """Вопросы из присланного файла. ValueError с понятным текстом — если файл не подходит или вопросов нет."""
    suffix = Path(name).suffix.lower()
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(msg("error.file_too_big", mb=MAX_FILE_BYTES // (1024 * 1024)))
    if suffix == ".pdf" or data.startswith(b"%PDF-") or suffix in IMAGES:
        raise ValueError(msg("bank.need_text"))
    items = _from_json(data) if suffix == ".json" else None
    if items is None:
        items = _from_text(extract_text(name, data, list_numbers=True))
    if not items:
        raise ValueError(msg("bank.no_questions"))
    return _number(items)


def merge_questions(bank: AnswerBank, items: list[BankItem], source: str) -> AnswerBank:
    """Новый список вопросов; готовые ответы на те же вопросы (по тексту) сохраняются."""
    old = {_key(item.question): item for item in bank.items if item.answer}
    merged = []
    for item in items:
        if (previous := old.get(_key(item.question))) is not None:
            item = BankItem(item.number, item.question, previous.answer, previous.model, previous.edited,
                            "", previous.updated)
        merged.append(item)
    return AnswerBank(bank.preset, merged, source)


def _key(question: str) -> str:
    return " ".join(_WORDS.findall(_normal(question)))


# ---------- номера словами и цифрами ----------

_WORDS = re.compile(r"№|\d+[^\W\d_]*|[^\W\d_]+(?:'[^\W\d_]+)*", re.UNICODE)
_CLAUSES = re.compile(r"[.,!?;:…]+(?=\s|$)|[\n()«»\"—–]")


def _normal(text: str) -> str:
    return text.lower().replace("ё", "е").replace("’", "'").replace("ʼ", "'").replace("`", "'")


def _with_plain(words: dict[str, int]) -> dict[str, int]:
    """Распознавание иногда пишет украинские слова без апострофа: «пять» вместо «п'ять»."""
    return {**{w.replace("'", ""): n for w, n in words.items()}, **words}


CARDINALS = _with_plain({
    # русский
    "один": 1, "одна": 1, "одно": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6, "семь": 7,
    "восемь": 8, "девять": 9, "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13,
    "четырнадцать": 14, "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18,
    "девятнадцать": 19, "двадцать": 20, "тридцать": 30, "сорок": 40, "пятьдесят": 50, "шестьдесят": 60,
    "семьдесят": 70, "восемьдесят": 80, "девяносто": 90, "сто": 100,
    # украинский
    "одне": 1, "дві": 2, "чотири": 4, "п'ять": 5, "шість": 6, "сім": 7, "вісім": 8, "дев'ять": 9,
    "одинадцять": 11, "дванадцять": 12, "тринадцять": 13, "чотирнадцять": 14, "п'ятнадцять": 15,
    "шістнадцять": 16, "сімнадцять": 17, "вісімнадцять": 18, "дев'ятнадцять": 19, "двадцять": 20,
    "тридцять": 30, "п'ятдесят": 50, "шістдесят": 60, "сімдесят": 70, "вісімдесят": 80, "дев'яносто": 90,
    # английский
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100,
})
# Основы порядковых числительных: окончание меняется по родам и падежам («пятый», «пятого», «п'ятому», «п'ята»)
ORDINAL_STEMS = _with_plain({
    "перв": 1, "втор": 2, "четверт": 4, "пят": 5, "шест": 6, "седьм": 7, "восьм": 8, "девят": 9, "десят": 10,
    "одиннадцат": 11, "двенадцат": 12, "тринадцат": 13, "четырнадцат": 14, "пятнадцат": 15, "шестнадцат": 16,
    "семнадцат": 17, "восемнадцат": 18, "девятнадцат": 19, "двадцат": 20, "тридцат": 30, "сороков": 40,
    "пятидесят": 50, "шестидесят": 60, "семидесят": 70, "восьмидесят": 80, "девяност": 90, "сот": 100,
    "перш": 1, "п'ят": 5, "шост": 6, "сьом": 7, "дев'ят": 9, "одинадцят": 11, "дванадцят": 12,
    "тринадцят": 13, "чотирнадцят": 14, "п'ятнадцят": 15, "шістнадцят": 16, "сімнадцят": 17, "вісімнадцят": 18,
    "дев'ятнадцят": 19, "двадцят": 20, "тридцят": 30, "п'ятдесят": 50, "шістдесят": 60, "сімдесят": 70,
    "вісімдесят": 80, "дев'яност": 90,
})
ORDINAL_ENDINGS = {
    "ый", "ой", "ий", "ого", "ому", "ым", "им", "ім", "ом", "ая", "а", "ую", "у", "ое", "е", "ые", "і", "ых", "их",
    "ыми", "ими", "ей", "ої", "ою",
}
ORDINAL_WORDS = {
    **dict.fromkeys(("третий", "третьего", "третьему", "третьим", "третьем", "третья", "третьей", "третью", "третье",
                     "третьи", "третій", "третього", "третьому", "третім", "третя", "третьої", "третю", "третьою",
                     "третє", "треті"), 3),
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9,
    "tenth": 10, "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15,
    "sixteenth": 16, "seventeenth": 17, "eighteenth": 18, "nineteenth": 19, "twentieth": 20, "thirtieth": 30,
    "fortieth": 40, "fiftieth": 50, "sixtieth": 60, "seventieth": 70, "eightieth": 80, "ninetieth": 90,
    "hundredth": 100,
}
# «Другий» по-украински — «второй», а по-русски «другой вопрос» — это просто ещё один вопрос.
# Поэтому как номер 2 считаем только рядом с «питання».
UK_SECOND = {"другий", "другого", "другому", "другим", "другім", "друга", "другої", "другу", "другою", "друге", "другі"}
# «3-й», «3-є», «3rd»: окончание после цифры
DIGIT_SUFFIXES = {"й", "я", "е", "є", "ю", "ий", "ій", "ый", "ой", "го", "му", "ьего", "ого", "ому", "м", "им", "ім",
                  "ая", "ее", "th", "st", "nd", "rd"}
# Между «вопрос» и числом: «вопрос номер три», «питання під номером 5», «question number 3», «вопрос № 3»
NUMBER_FILLERS = {"номер", "номером", "номеру", "номера", "под", "під", "за", "number", "no", "№"}
NUMBER_ANCHORS = {"номер", "номером", "номеру", "№", "number"}  # «номер пять» — и без слова «вопрос»
# «Вопрос три года назад…»: после количественного числа — что именно считают, это не номер вопроса
COUNTED = ("год", "лет", "рок", "рік", "минут", "хвилин", "секунд", "час", "годин", "раз", "дн", "day", "year",
           "minute", "hour", "time", "недел", "тижн", "месяц", "місяц", "человек", "людин", "балл", "бал", "процент",
           "відсот", "страниц", "сторін", "слайд", "point", "page")


@dataclass(frozen=True)
class _Number:
    value: int
    start: int
    end: int  # индекс после последнего слова числа
    kind: str  # digit | ordinal | cardinal


def _word_value(word: str, second_ok: bool) -> tuple[int, bool] | None:
    """(значение, порядковое ли) для одного слова-числа."""
    if word in CARDINALS:
        return CARDINALS[word], False
    if word in ORDINAL_WORDS:
        return ORDINAL_WORDS[word], True
    if second_ok and word in UK_SECOND:
        return 2, True
    for stem, value in ORDINAL_STEMS.items():
        if word.startswith(stem) and word[len(stem):] in ORDINAL_ENDINGS:
            return value, True
    return None


def _parse_number(words: list[str], start: int, second_ok: bool) -> _Number | None:
    if start >= len(words):
        return None
    word = words[start]
    if found := re.fullmatch(r"(\d{1,4})([^\W\d_]*)", word):
        suffix = found.group(2)
        end = start + 1
        if not suffix and end < len(words) and words[end] in DIGIT_SUFFIXES:
            suffix, end = words[end], end + 1
        if suffix and suffix not in DIGIT_SUFFIXES:
            return None
        return _Number(int(found.group(1)), start, end, "ordinal" if suffix else "digit")
    total, last, index, ordinal = 0, None, start, False
    while index < len(words) and not ordinal:
        parsed = _word_value(words[index], second_ok)
        if parsed is None:
            break
        value, is_ordinal = parsed
        # «двадцать пятый», «сто двадцать», «twenty five»: каждое следующее слово — младший разряд
        if last is not None and not (last in (20, 30, 40, 50, 60, 70, 80, 90) and value < 10
                                     or last == 100 and value < 100):
            break
        total, last, ordinal = total + value, value, is_ordinal
        index += 1
    if last is None:
        return None
    return _Number(total, start, index, "ordinal" if ordinal else "cardinal")


def _anchor(word: str) -> str | None:
    if word.startswith("вопрос"):
        return "ru"
    if word.startswith("питан"):
        return "uk"
    if word.startswith("question") or word == "q":
        return "en"
    return "number" if word in NUMBER_ANCHORS else None


def number_references(text: str) -> list[int]:
    """Номера вопросов, на которые ссылается фраза: «вопрос 3», «третий вопрос», «питання номер три» → [3]."""
    found: list[int] = []
    for clause in _CLAUSES.split(_normal(text)):
        words = _WORDS.findall(clause)
        for index, word in enumerate(words):
            anchor = _anchor(word)
            if anchor is None:
                continue
            second_ok = anchor == "uk"
            # После слова: «вопрос 3», «питання номер три», «question number five», «вопрос третий»
            after = index + 1
            while after < len(words) and after - index <= 2 and words[after] in NUMBER_FILLERS:
                after += 1
            number = _parse_number(words, after, second_ok)
            if number is not None and not (
                number.kind == "cardinal" and number.end < len(words) and words[number.end].startswith(COUNTED)
            ):
                found.append(number.value)
                continue
            if anchor == "number":
                continue
            # Перед словом: «третий вопрос», «3-й вопрос», «третє питання», «third question». Просто «2 вопроса» —
            # это количество, поэтому цифра без окончания годится только перед «вопрос» в единственном числе.
            for start in range(max(0, index - 3), index):
                number = _parse_number(words, start, second_ok)
                if number is None or number.end != index:
                    continue
                if number.kind == "ordinal" or (number.kind == "digit" and word == "вопрос"):
                    found.append(number.value)
                break
    return found


def bare_number(text: str) -> int | None:
    """Текст — только число: «3», «третий», «п'ять». Для ручного чата, где «3» значит «вопрос 3»."""
    words = _WORDS.findall(_normal(text))
    number = _parse_number(words, 0, True) if words else None
    return number.value if number is not None and number.end == len(words) else None


# ---------- поиск по тексту вопроса ----------

# Слова, которые есть почти в любом вопросе и ничего не говорят о его теме
QUESTION_STOP_WORDS = {
    "такое", "таке", "такой", "такий", "такая", "така", "такие", "такі", "чем", "чим", "почему", "чому", "зачем",
    "навіщо", "какой", "какая", "какое", "какие", "який", "яка", "яке", "які", "скажите", "скажіть", "расскажите",
    "розкажіть", "объясните", "поясніть", "назовите", "назвіть", "перечислите", "перелічіть", "пожалуйста", "будь",
    "ласка", "вопрос", "вопросы", "питання", "question", "ответ", "відповідь", "answer", "можете", "можна", "можно",
    "please", "explain", "describe", "tell", "what", "why", "how", "наступне", "следующий", "следующее", "next",
    # служебные слова, которых нет в общем списке retrieval.STOP_WORDS
    "від", "вона", "воно", "вони", "він", "хто", "кто", "знає", "знаєте", "знаете", "знает", "тепер", "теперь",
    "добре", "хорошо", "ладно", "його", "нього", "неї", "них", "она", "оно", "они", "его", "него", "неё", "нее",
    "мені", "мене", "тебе", "вас", "нас", "нам", "вам", "через", "після", "после", "перед", "між", "между", "щоб",
    "або", "але", "цей", "цього", "цієї", "этого", "этой", "ваш", "ваша", "наш", "наша", "свій", "свой", "был",
    "была", "був", "була", "були", "бути", "быть", "your", "you", "are", "does", "the",
}
MIN_QUESTION_COVERAGE = 0.6  # какая доля (по весу) слов вопроса из банка прозвучала
MIN_TEXT_COVERAGE = 0.45  # какая доля услышанного относится к этому вопросу (иначе — длинная фраза о другом)
MIN_SCORE = 0.6
MIN_MARGIN = 0.12  # насколько лучший кандидат должен опережать второго
STRONG_SCORE = 0.85  # такое совпадение по тексту важнее упомянутого номера


def _terms(text: str) -> set[str]:
    """Значимые слова (с обрезанными окончаниями). Числа — не тема вопроса: «третє питання» ищется по номеру."""
    words = (w for w in _WORDS.findall(_normal(text))
             if len(w) > 2 and not w[0].isdigit() and w not in STOP_WORDS and w not in QUESTION_STOP_WORDS)
    return {_stem(w) for w in words if _word_value(w, True) is None}


@dataclass(frozen=True)
class BankHit:
    item: BankItem
    by: str  # number | text
    score: float = 1.0


def _text_hit(items: list[BankItem], text: str) -> BankHit | None:
    heard = _terms(text)
    if not heard or not items:
        return None
    questions = [_terms(item.question) for item in items]
    frequency = Counter(term for terms in questions for term in terms)
    n = len(items)
    idf = {term: math.log(1 + (n - df + 0.5) / (df + 0.5)) for term, df in frequency.items()}
    unknown = math.log(1 + (n + 0.5) / 0.5)  # слово, которого нет ни в одном вопросе банка
    weight = lambda term: idf.get(term, unknown)  # noqa: E731
    heard_weight = sum(weight(t) for t in heard)
    scored = []
    for item, terms in zip(items, questions):
        shared = terms & heard
        if not terms or len(shared) < min(2, len(terms)):
            continue
        covered = sum(weight(t) for t in shared)
        of_question, of_text = covered / sum(weight(t) for t in terms), covered / heard_weight
        if of_question < MIN_QUESTION_COVERAGE or of_text < MIN_TEXT_COVERAGE:
            continue
        # F2: полнота по вопросу банка важнее — услышанная фраза бывает длиннее из-за вступления
        scored.append((5 * of_question * of_text / (4 * of_question + of_text), item))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    if not scored or scored[0][0] < MIN_SCORE:
        return None
    if len(scored) > 1 and scored[0][0] - scored[1][0] < MIN_MARGIN:
        return None  # два похожих вопроса — не угадываем
    return BankHit(scored[0][1], "text", round(scored[0][0], 3))


def match(bank: AnswerBank | None, text: str, *, bare_numbers: bool = False) -> BankHit | None:
    """Как lookup(), но говорит, как нашли (по номеру или по тексту) и насколько уверенно."""
    if bank is None or not text or not text.strip():
        return None
    items = bank.ready
    if not items:
        return None
    by_text = _text_hit(items, text)
    if by_text is not None and by_text.score >= STRONG_SCORE:
        return by_text
    numbers = number_references(text)
    if bare_numbers and (bare := bare_number(text)) is not None:
        numbers.insert(0, bare)
    for number in numbers:
        item = next((i for i in items if i.number == number), None)
        if item is not None:
            return BankHit(item, "number")
    return by_text


def lookup(bank: AnswerBank | None, text: str, *, bare_numbers: bool = False) -> BankItem | None:
    """Вопрос из банка, о котором говорит text (фраза из речи или набранный текст), или None.

    Ищет только среди вопросов с готовым ответом:
    - по номеру: «вопрос 3», «третий вопрос», «питання номер три», «третє питання», «question 3», «Q3»;
    - по тексту вопроса — если почти все его значимые слова прозвучали, а другие вопросы банка заметно дальше.
    bare_numbers=True — текст из одного числа («3», «третий») тоже считается номером: удобно для ручного чата.
    Ответ — item.answer, номер — item.number.
    """
    hit = match(bank, text, bare_numbers=bare_numbers)
    return hit.item if hit is not None else None


# ---------- хранение ----------

_lock = threading.Lock()
_cache: dict[Path, tuple[int, AnswerBank]] = {}


def bank_path(preset_id: str) -> Path:
    digest = hashlib.sha256(preset_id.strip().casefold().encode("utf-8")).hexdigest()[:24]
    return BANK_DIR / f"{digest}.json"


def load_bank(preset_id: str) -> AnswerBank:
    """Банк пресета; пустой, если его ещё нет или файл испорчен."""
    path = bank_path(preset_id)
    try:
        return AnswerBank.from_json(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        pass
    except (OSError, ValueError, TypeError):
        log.exception("Не удалось прочитать банк ответов %s", path)
    return AnswerBank(preset_id)


def save_bank(bank: AnswerBank) -> None:
    path = bank_path(bank.preset)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(bank.to_json(), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def delete_bank(preset_id: str) -> None:
    bank_path(preset_id).unlink(missing_ok=True)


def migrate_banks(presets: list[dict]) -> None:
    """Раньше банк хранился по названию пресета — переносит такие банки на id (при запуске программы)."""
    for preset in presets:
        old, new = bank_path(preset["name"]), bank_path(preset["id"])
        if not old.exists() or new.exists():
            continue
        try:
            data = json.loads(old.read_text(encoding="utf-8"))
            save_bank(AnswerBank.from_json({**data, "preset": preset["id"]}))
            old.unlink()
        except (OSError, ValueError, TypeError):  # старый файл остаётся на месте — попробуем в следующий раз
            log.exception("Не удалось перенести банк ответов пресета «%s»", preset["name"])
        else:
            log.info("Банк ответов пресета «%s» теперь хранится по его id", preset["name"])


def active_bank(cfg: dict) -> AnswerBank | None:
    """Банк активного пресета (None — пресета нет или в банке нет готовых ответов).

    Читается с диска, только когда файл изменился: вызывать можно на каждую фразу.
    """
    preset = active_preset(cfg)
    if preset is None:
        return None
    path = bank_path(preset["id"])
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None
    with _lock:
        cached = _cache.get(path)
        if cached is None or cached[0] != mtime:
            cached = _cache[path] = (mtime, load_bank(preset["id"]))
    bank = cached[1]
    return bank if bank.ready else None


def now() -> float:
    return round(time.time(), 3)
