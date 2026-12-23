"""Общее для моделей ИИ: инструкции, файлы контекста, выбор сервиса (Gemini или Claude), ключи и проверка ключа.

Клиент сервиса умеет две вещи — check_question(transcript) и answer(request, screenshot) — и знает свои модели:
так конвейеру всё равно, кто именно отвечает. В конце ответа answer() отдаёт объект Usage (сколько токенов ушло).
"""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from . import context_files, group_notes
from .config import MODEL_LANGUAGE_NAMES, active_preset, visible_presets
from .context_files import TEXT, ContextFile, estimate_tokens
from .retrieval import FragmentIndex, format_fragments
from .usage import Usage

MATH_RULE = "Формулы пиши в LaTeX: $...$ внутри строки, $$...$$ отдельной строкой. Простые числа — обычным текстом."
PROVIDER_NAMES = {"gemini": "Gemini", "claude": "Claude"}
# Переменные окружения с ключом, если в настройках он не задан
KEY_ENV = {"gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"), "claude": ("ANTHROPIC_API_KEY",)}
KEY_PREFIX = {"gemini": "AIza", "claude": "sk-ant-"}
QUESTION_MARK = "Вопрос:"  # так конвейер подписывает вопрос в запросе — по нему ищем фрагменты в первую очередь

UsageCallback = Callable[[Usage], None]

# Эти правила — не в редактируемых инструкциях: они описывают то, что программа присылает и ждёт в ответ
LECTURE_RULES = """\
Расшифровка — ход занятия или разговора до этого момента. Реплика, на которую нужно ответить, отмечена «>>>»; строки \
после неё прозвучали позже и могут уточнять вопрос.
- Сначала пойми по ходу занятия, что именно спрашивают: формулировка могла потерять, о чём речь («а це що таке?»), \
или исказиться при распознавании. Подставляй подходящее по теме и похожее по звучанию.
- Понимай термины так, как их ввели на этом занятии: используй те же определения, классификации и примеры, а не \
бытовое значение слова.
- Если идёт задача или пример, восстанови полное условие из предыдущих реплик.
- Первая строка — точный короткий ответ, который можно сразу произнести. Молча проверь, что остальной текст ей не \
противоречит.
- Скриншот учитывай, только если он относится к вопросу. Нужного чертежа или условия не видно — скажи это прямо и \
не угадывай."""

CHECK_RULES = """\
До последней реплики дан ход занятия. Сначала определи topic — о чём речь прямо сейчас, одной строкой.
kind — что за реплика отмечена «>>>» (если выше сказано «is_question = true», это kind = content, иначе — другой kind):
- content — вопрос или задание по содержанию занятия либо разговора, на которые слушатель мог бы ответить: \
определение, пример, разбор слова или задачи, следующий шаг решения. Сюда же короткие вопросы, понятные только по \
ходу занятия: «що ще?», «а це що?», «чому три?», «в чому сутність?».
- organizational — посещаемость, оценки, сдача и оформление работ, что и как сделать в контрольной или тесте, варианты, \
сроки, ссылки, доступ, связь, личные дела. Даже если упомянут предмет: «завдання 11 робити чи ні?» — organizational.
- rhetorical — говорящий сам отвечает в этой же реплике либо комментирует свои действия («що я маю тут будувати? \
Я маю відкласти…», «чому ми на це звертаємо увагу?»), проверяет внимание («пам'ятаєте?») или диктует.
- unfinished — вопрос начат, но фраза оборвалась на середине, или это вступление («можна питання задати?»).
- none — не вопрос, шум, обрывок без смысла.
question — для content и organizational: полная самодостаточная формулировка на языке оригинала. Замени «це», «їх», \
«тут», «цей термін» на то, о чём речь; если спрашивают о части слова, выражения или классификации — назови их. \
Собери условие, продиктованное по частям, исправь явные ошибки распознавания по теме. Не отвечай на вопрос. Для \
остальных kind — пустая строка."""


class QuestionCheck(BaseModel):
    topic: str  # о чём сейчас речь: поле первое, чтобы модель сначала разобралась в этом, а потом решала остальное
    subject: str  # предмет из списка пользователя, к которому относится занятие; пусто — ни к одному или неясно
    kind: Literal["content", "organizational", "rhetorical", "unfinished", "none"]
    question: str
    repeats_recent: bool  # тот же вопрос, что недавно уже задавали (повтор или переформулировка)
    difficulty: Literal["easy", "medium", "hard"]  # по ней Claude в режиме «авто» выбирает модель


class Question(str):
    """Формулировка вопроса от модели проверки и то, насколько он сложный."""

    level = ""
    subject = ""  # предмет, к которому модель отнесла занятие

    @classmethod
    def of(cls, text: str, level: str, subject: str = "") -> "Question":
        question = cls(text)
        question.level = level
        question.subject = subject
        return question


class Repeat(Question):
    """Вопрос, который модель проверки сочла повтором недавнего: отвечать на него ещё раз не нужно."""


class Aside(Question):
    """Вопрос не по содержанию: посещаемость, оценки, сдача работ. Сами не отвечаем, но выбрать его вручную можно."""


class Unfinished(Question):
    """Фраза оборвалась на середине или это вступление («можна питання?»): сам вопрос — в следующей."""


class Request(str):
    """Запрос на ответ. query — по каким словам искать фрагменты в материалах: сам вопрос и пара реплик перед ним.
    Искать по всей лекции нельзя: случайные слова разговора вытесняют нужные."""

    query = ""

    @classmethod
    def of(cls, text: str, query: str) -> "Request":
        request = cls(text)
        request.query = query
        return request


HARD = re.compile(
    r"[=∫√∑∏^]|обчисл|вычисл|порахуй|посчитай|довед(и|іть)|докаж|розв.?яж|реши(те)?\b|інтеграл|интеграл|похідн|производн"
    r"|рівнянн|уравнени|матриц|нерівн|неравенств|алгоритм|напиши(те|іть)? (код|програм|програму|функц|запит|запрос)"
    r"|\b(prove|solve|derive|compute|calculate|integral|derivative|equation|algorithm|write (a |the )?(code|program|function))",
    re.I)
EASY = re.compile(
    r"^\W*((а|і|и|ну|так|отже|итак|so|and)\s+)*(що (таке|означає)|что (такое|значит)|хто|кто|коли|когда|де|где|скільки"
    r"|сколько|як (називається|звати)|как (называется|зовут)|в якому році|в каком году|what (is|are|does)|who|when|where)\b",
    re.I)


def guess_level(question: str | None, screenshot: bool = False) -> str:
    """Сложность вопроса, которого модель проверки не видела (задан кнопкой или набран): easy | medium | hard."""
    if not question:
        return "hard" if screenshot else "medium"  # «помоги с тем, что на экране» — чаще всего задача
    if HARD.search(question):
        return "hard"
    return "easy" if EASY.search(question) and len(question.split()) <= 9 else "medium"


def check_result(result) -> str | None:
    """Ответ модели проверки → Question, Repeat, Aside, Unfinished или None (не вопрос или риторический)."""
    if not isinstance(result, QuestionCheck):
        return None
    text = result.question.strip()
    if result.kind == "unfinished":
        return Unfinished.of(text or "…", "")
    if result.kind not in ("content", "organizational") or not text:
        return None
    kind = Aside if result.kind == "organizational" else Repeat if result.repeats_recent else Question
    return kind.of(text, result.difficulty, result.subject.strip())


@dataclass
class ContextPack:
    """Файлы активного пресета: какие уходят целиком, а по каким ищутся подходящие фрагменты."""

    whole: list[ContextFile] = field(default_factory=list)
    index: FragmentIndex | None = None
    searched: list[str] = field(default_factory=list)  # имена файлов, по которым ищем фрагменты
    budget_tokens: int = 0

    @property
    def names(self) -> list[str]:
        return [f.name for f in self.whole] + self.searched

    def fragments_for(self, request: str) -> str:
        if self.index is None:
            return ""
        query = getattr(request, "query", "")
        if not query:
            question = request.rpartition(QUESTION_MARK)[2]
            query = f"{request}\n{question}\n{question}"  # слова самого вопроса важнее слов из расшифровки
        return format_fragments(self.index.search(query, self.budget_tokens))


def user_names(cfg: dict) -> list[str]:
    return [name.strip() for name in cfg["detector"]["names"].split(",") if name.strip()]


def provider(cfg: dict) -> str:
    return cfg["ai"]["provider"] if cfg["ai"]["provider"] in PROVIDER_NAMES else "gemini"


def other_provider(name: str) -> str:
    return "claude" if name == "gemini" else "gemini"


def env_key(name: str) -> str:
    return next((os.environ[var] for var in KEY_ENV[name] if os.environ.get(var)), "")


def resolve_api_key(cfg: dict, name: str | None = None) -> str:
    name = name or provider(cfg)
    return cfg[name]["api_key"] or env_key(name)


def _context(cfg: dict, preset: dict) -> list[ContextFile]:
    """Файлы предмета и конспекты группы по нему. Свой урок, который уже есть в группе, дважды не прикладываем: в группе
    он собран со всех ПК и полнее."""
    files, shared = preset.get("files") or [], []
    if cfg["files"]["group_notes"] and preset.get("subject_id"):
        notes = group_notes.shared()
        shared = notes.files(preset["subject_id"])
        published = {r for n in notes.listing(preset["subject_id"]) for r in n["recordings"]}
        files = [f for f in files if not f.get("recording") or f["recording"] not in published]
    return (context_files.load(files) if files else []) + shared


def build_pack(cfg: dict, name: str = "") -> ContextPack:
    """Небольшие файлы уходят целиком (Claude их кэширует), по большим текстам ищутся подходящие фрагменты."""
    preset = active_preset(cfg)
    settings = cfg["files"]
    if not settings["enabled"]:  # выключено кнопкой 📚 — модель отвечает без файлов
        return ContextPack()
    files = _context(cfg, preset) if preset else []
    texts = [f for f in files if f.mime == TEXT]
    text_tokens = sum(estimate_tokens(f.text) for f in texts)
    limit_k = settings["whole_limit_k"]
    if name == "claude" and cfg["claude"]["auto_model"]:
        # Кэш у каждой модели свой: держать большие файлы сразу в трёх дороже, чем приложить подходящие куски
        limit_k = min(limit_k, settings["fragments_k"])
    search = settings["mode"] == "search" or (settings["mode"] == "auto" and text_tokens > limit_k * 1000)
    if not (search and texts):
        return ContextPack(whole=files)
    return ContextPack(
        whole=[f for f in files if f.mime != TEXT], index=FragmentIndex(texts), searched=[f.name for f in texts],
        budget_tokens=settings["fragments_k"] * 1000,
    )


def _subject_rule(cfg: dict) -> str:
    names = [p["name"] for p in visible_presets(cfg)]
    if len(names) < 2:
        return "\n\nsubject — всегда пустая строка."
    return ("\n\nsubject — к какому предмету относится то, о чём сейчас говорят: точное название из списка "
            + ", ".join(f"«{name}»" for name in names) + ". Решай по содержанию речи, а не по тому, какой предмет указан "
            "выше. Не подходит ни один или неясно — пустая строка.")


def build_instructions(cfg: dict, pack: ContextPack | None = None) -> tuple[str, str]:
    """Системные инструкции (ответ, проверка) с учётом пресета, его файлов, имени пользователя и языка ответа."""
    context = ""
    preset = active_preset(cfg)
    if preset and preset["context"]:
        context = (
            f"\n\nКонтекст задачи от пользователя (предмет «{preset['name']}»). "
            f"Учитывай его, чтобы быстрее понять, о чём идёт речь:\n{preset['context']}"
        )
    answer = f"{cfg['prompts']['answer']}\n{MATH_RULE}\n\n{LECTURE_RULES}{context}"
    if pack and pack.whole:
        answer += (
            "\n\nК запросу приложены файлы пользователя: " + ", ".join(f"«{f.name}»" for f in pack.whole)
            + ". Если вопрос связан с ними, опирайся на их содержание."
        )
    if pack and pack.searched:
        answer += (
            "\n\nУ пользователя есть материалы: " + ", ".join(f"«{name}»" for name in pack.searched)
            + ". Из них к запросу приложены только фрагменты, найденные по словам вопроса. Если они подходят — "
            "опирайся на них; если нет — отвечай по своим знаниям и не выдумывай, что «в материалах сказано». Это "
            "материалы прошлых занятий: если они расходятся с тем, что говорят сейчас, важнее сказанное сейчас."
        )
    language = cfg["language"]["answer"]
    if language in MODEL_LANGUAGE_NAMES:
        answer += (
            f"\n\nВАЖНО: всегда отвечай на языке «{MODEL_LANGUAGE_NAMES[language]}» — "
            "независимо от языка вопроса и расшифровки."
        )
    elif (spoken := cfg["language"]["speech"]) in MODEL_LANGUAGE_NAMES:
        answer += (
            f"\n\nЯзык ответа — язык вопроса. Занятие идёт на языке «{MODEL_LANGUAGE_NAMES[spoken]}»: если вопрос прозвучал "
            "на занятии или его язык неясен, отвечай на нём — эти инструкции и скриншот на другом языке ничего не меняют."
        )
    check = cfg["prompts"]["check"] + context + "\n\n" + CHECK_RULES + _subject_rule(cfg) + (
        "\n\nСтроки, начинающиеся с «+++», — то, что прозвучало сразу после реплики «>>>». Если в них говорящий сам "
        "отвечает на свой вопрос, раскрывает термин или просто продолжает рассказ — это риторический вопрос лектора: "
        "kind = rhetorical. Если он ждёт ответа от слушателей («хто скаже?», «ну?», обращение по имени) или продолжение "
        "только уточняет вопрос — это вопрос: учти уточнение в формулировке."
        "\n\nЕсли в начале сообщения есть список «Недавно уже ответили на вопросы» и последняя реплика задаёт тот же "
        "вопрос — дословный повтор или переформулировка того же по смыслу другими словами, — верни repeats_recent = "
        "true. Если это уточнение, другой аспект темы, другой термин или новый вопрос — repeats_recent = false. Тоже false, "
        "если вопрос задают снова с подсказкой или новым условием, просят проще или подробнее либо прошлый ответ не "
        "подошёл: тогда нужен новый ответ, а подсказку включи в формулировку. Без списка — всегда false."
        "\n\ndifficulty — насколько трудно дать верный ответ. easy: определение, факт, дата, имя, перевод слова. medium: "
        "объяснить, сравнить, привести примеры, рассуждение в пару шагов. hard: задача с вычислениями, доказательство, "
        "код, анализ в несколько шагов, редкая или спорная тема. Сомневаешься — выбирай сложнее. Не вопрос — easy."
    )
    if names := user_names(cfg):
        check += (
            "\n\nСлушателя (пользователя программы) зовут: " + ", ".join(f"«{n}»" for n in names)
            + ". Распознавание может написать имя с ошибкой. Если к нему обращаются по имени с вопросом или "
            "просьбой по существу — в этой реплике или в следующей после обращения — это вопрос к нему: kind = content."
        )
    return answer, check


def make_client(cfg: dict, name: str | None = None, on_usage: UsageCallback | None = None):
    """Клиент сервиса (по умолчанию — выбранного в настройках). Бросает RuntimeError, если нет ключа."""
    name = name or provider(cfg)
    pack = build_pack(cfg, name)
    if name == "claude":
        from .claude_client import ClaudeClient

        return ClaudeClient(cfg, pack, on_usage)
    from .gemini_client import GeminiClient

    return GeminiClient(cfg, pack, on_usage)


def ping(name: str, api_key: str, model: str) -> str:
    """Короткий запрос для проверки ключа и названия модели из окна настроек."""
    if name == "claude":
        from .claude_client import ping as claude_ping

        return claude_ping(api_key, model)
    from .gemini_client import ping as gemini_ping

    return gemini_ping(api_key, model)
