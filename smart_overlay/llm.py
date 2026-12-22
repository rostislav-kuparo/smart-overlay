"""Общее для моделей ИИ: инструкции, файлы контекста, выбор сервиса (Gemini или Claude), ключи и проверка ключа.

Клиент сервиса умеет две вещи — check_question(transcript) и answer(request, screenshot) — и знает свои модели:
так конвейеру всё равно, кто именно отвечает. В конце ответа answer() отдаёт объект Usage (сколько токенов ушло).
"""

import os
from collections.abc import Callable
from dataclasses import dataclass, field

from pydantic import BaseModel

from . import context_files
from .config import MODEL_LANGUAGE_NAMES, active_preset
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


class QuestionCheck(BaseModel):
    is_question: bool
    question: str
    repeats_recent: bool  # тот же вопрос, что недавно уже задавали (повтор или переформулировка)


class Repeat(str):
    """Вопрос, который модель проверки сочла повтором недавнего: отвечать на него ещё раз не нужно."""


def check_result(result) -> str | None:
    """Ответ модели проверки → формулировка вопроса, Repeat(формулировка) или None (не вопрос)."""
    if not isinstance(result, QuestionCheck) or not result.is_question or not result.question.strip():
        return None
    question = result.question.strip()
    return Repeat(question) if result.repeats_recent else question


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


def build_pack(cfg: dict) -> ContextPack:
    """Небольшие файлы уходят целиком (Claude их кэширует), по большим текстам ищутся подходящие фрагменты."""
    preset = active_preset(cfg)
    settings = cfg["files"]
    if not settings["enabled"]:  # выключено кнопкой 📚 — модель отвечает без файлов
        return ContextPack()
    files = context_files.load(preset["files"]) if preset and preset.get("files") else []
    texts = [f for f in files if f.mime == TEXT]
    text_tokens = sum(estimate_tokens(f.text) for f in texts)
    search = settings["mode"] == "search" or (
        settings["mode"] == "auto" and text_tokens > settings["whole_limit_k"] * 1000
    )
    if not (search and texts):
        return ContextPack(whole=files)
    return ContextPack(
        whole=[f for f in files if f.mime != TEXT], index=FragmentIndex(texts), searched=[f.name for f in texts],
        budget_tokens=settings["fragments_k"] * 1000,
    )


def build_instructions(cfg: dict, pack: ContextPack | None = None) -> tuple[str, str]:
    """Системные инструкции (ответ, проверка) с учётом пресета, его файлов, имени пользователя и языка ответа."""
    context = ""
    preset = active_preset(cfg)
    if preset and preset["context"]:
        context = (
            f"\n\nКонтекст задачи от пользователя (пресет «{preset['name']}»). "
            f"Учитывай его, чтобы быстрее понять, о чём идёт речь:\n{preset['context']}"
        )
    answer = f"{cfg['prompts']['answer']}\n{MATH_RULE}{context}"
    if pack and pack.whole:
        answer += (
            "\n\nК запросу приложены файлы пользователя: " + ", ".join(f"«{f.name}»" for f in pack.whole)
            + ". Если вопрос связан с ними, опирайся на их содержание."
        )
    if pack and pack.searched:
        answer += (
            "\n\nУ пользователя есть материалы: " + ", ".join(f"«{name}»" for name in pack.searched)
            + ". Из них к запросу приложены только фрагменты, найденные по словам вопроса. Если они подходят — "
            "опирайся на них; если нет — отвечай по своим знаниям и не выдумывай, что «в материалах сказано»."
        )
    language = cfg["language"]["answer"]
    if language in MODEL_LANGUAGE_NAMES:
        answer += (
            f"\n\nВАЖНО: всегда отвечай на языке «{MODEL_LANGUAGE_NAMES[language]}» — "
            "независимо от языка вопроса и расшифровки."
        )
    check = cfg["prompts"]["check"] + context + (
        "\n\nСтроки, начинающиеся с «+++», — то, что прозвучало сразу после реплики «>>>». Если в них говорящий сам "
        "отвечает на свой вопрос, раскрывает термин или просто продолжает рассказ — это риторический вопрос лектора: "
        "is_question = false. Если он ждёт ответа от слушателей («хто скаже?», «ну?», обращение по имени) — это вопрос."
        "\n\nЕсли в начале сообщения есть список «Недавно уже ответили на вопросы» и последняя реплика задаёт тот же "
        "вопрос — дословный повтор или переформулировка того же по смыслу другими словами, — верни repeats_recent = "
        "true. Если это уточнение, другой аспект темы или новый вопрос — repeats_recent = false. Без списка — всегда false."
    )
    if names := user_names(cfg):
        check += (
            "\n\nСлушателя (пользователя программы) зовут: " + ", ".join(f"«{n}»" for n in names)
            + ". Распознавание может написать имя с ошибкой. Если к нему обращаются по имени с вопросом или "
            "просьбой — в этой реплике или в следующей после обращения — это вопрос к нему: is_question = true."
        )
    return answer, check


def make_client(cfg: dict, name: str | None = None, on_usage: UsageCallback | None = None):
    """Клиент сервиса (по умолчанию — выбранного в настройках). Бросает RuntimeError, если нет ключа."""
    name = name or provider(cfg)
    pack = build_pack(cfg)
    if name == "claude":
        from .claude_client import ClaudeClient

        return ClaudeClient(cfg, pack, on_usage)
    from .gemini_client import GeminiClient

    return GeminiClient(cfg, pack, on_usage)


def ping(name: str, api_key: str, model: str, level: str = "") -> str:
    """Короткий запрос для проверки ключа и названия модели из окна настроек."""
    if name == "claude":
        from .claude_client import ping as claude_ping

        return claude_ping(api_key, model, level)
    from .gemini_client import ping as gemini_ping

    return gemini_ping(api_key, model, level)
