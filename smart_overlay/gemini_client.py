"""Запросы к Gemini: проверка «это вопрос?» и потоковый ответ со скриншотом и файлами пресета."""

import logging
from collections.abc import Iterator

import httpx
from google import genai
from google.genai import types

from .context_files import TEXT, ContextFile
from .i18n import msg
from .llm import ContextPack, QuestionCheck, UsageCallback, build_instructions, check_result, resolve_api_key
from .usage import Usage

log = logging.getLogger(__name__)

# Соединение с сервером живёт между запросами: без этого каждая проверка вопроса заново открывает TLS (~80 мс)
KEEPALIVE_S = 120
# Простоявшее соединение Windows иногда обрывает («WinError 10053»): тогда один раз повторяем запрос на новом
NETWORK_ERRORS = (httpx.TransportError,)


def _thinking(level: str) -> types.ThinkingConfig | None:
    return types.ThinkingConfig(thinking_level=level.upper()) if level else None


def ping(api_key: str, model: str) -> str:
    """Короткий запрос для проверки ключа и названия модели из окна настроек."""
    # Клиент обязательно держим в переменной: временный genai.Client() сборщик мусора закрывает сразу после
    # обращения к .models, и запрос падает с «Cannot send a request, as the client has been closed».
    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(model=model, contents="Ответь одним словом: ок")
    finally:
        client.close()
    return (response.text or "").strip()


def _file_parts(files: list[ContextFile]) -> list:
    """Файлы идут первыми и в одном и том же виде — так Gemini может переиспользовать их обработку между запросами."""
    parts = []
    for file in files:
        if file.mime == TEXT:
            parts.append(f"Файл «{file.name}»:\n{file.text}")
        else:
            parts.append(f"Файл «{file.name}»:")
            parts.append(types.Part.from_bytes(data=file.data, mime_type=file.mime))
    return parts


def _usage(model: str, metadata) -> Usage | None:
    if metadata is None:
        return None
    cached = metadata.cached_content_token_count or 0
    output = (metadata.candidates_token_count or 0) + (metadata.thoughts_token_count or 0)
    return Usage("gemini", model, input=(metadata.prompt_token_count or 0) - cached, output=output, cache_read=cached)


class GeminiClient:
    label = "Gemini"
    provider = "gemini"

    def __init__(self, cfg: dict, pack: ContextPack | None = None, on_usage: UsageCallback | None = None):
        gemini = cfg["gemini"]
        api_key = resolve_api_key(cfg, "gemini")
        if not api_key:
            raise RuntimeError(msg("error.no_key"))
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(client_args={"limits": httpx.Limits(keepalive_expiry=KEEPALIVE_S)}),
        )
        self._pack = pack or ContextPack()
        self._on_usage = on_usage or (lambda usage: None)
        answer_instruction, check_instruction = build_instructions(cfg, self._pack)
        self._files = _file_parts(self._pack.whole)
        self.check_model = gemini["check_model"]
        self._check_config = types.GenerateContentConfig(
            system_instruction=check_instruction,
            response_mime_type="application/json",
            response_schema=QuestionCheck,
            thinking_config=_thinking(gemini["check_thinking"]),
        )
        self.answer_model = gemini["answer_model"]
        self._answer_config = types.GenerateContentConfig(
            system_instruction=answer_instruction,
            thinking_config=_thinking(gemini["answer_thinking"]),
        )

    def warm_up(self) -> None:
        """Gemini сам кэширует повторяющееся начало запроса — заранее ничего делать не нужно."""

    def check_question(self, transcript: str) -> str | None:
        """Возвращает полную формулировку вопроса или None, если последняя реплика — не вопрос."""
        for attempt in range(2):
            try:
                response = self._client.models.generate_content(
                    model=self.check_model, contents=transcript, config=self._check_config
                )
                break
            except NETWORK_ERRORS as e:
                if attempt:
                    raise
                log.info("Соединение с Gemini оборвалось при проверке (%s) — повторяю", e)
        if (usage := _usage(self.check_model, response.usage_metadata)) is not None:
            self._on_usage(usage)
        return check_result(response.parsed)

    def answer(self, request: str, screenshot_jpeg: bytes | None) -> Iterator[str | Usage]:
        contents: list = [*self._files]
        if fragments := self._pack.fragments_for(request):
            contents.append(fragments)
        if screenshot_jpeg:
            contents.append(types.Part.from_bytes(data=screenshot_jpeg, mime_type="image/jpeg"))
        contents.append(request)
        metadata = None
        written = False
        for attempt in range(2):
            stream = self._client.models.generate_content_stream(
                model=self.answer_model, contents=contents, config=self._answer_config
            )
            try:
                for chunk in stream:
                    metadata = chunk.usage_metadata or metadata
                    if chunk.text:
                        written = True
                        yield chunk.text
                    else:
                        yield ""  # модель ещё думает: если окно закрыли, прервать её можно уже здесь
                break
            except NETWORK_ERRORS as e:
                if written or attempt:  # часть ответа уже показана — повтор её задублировал бы
                    raise
                log.info("Соединение с Gemini оборвалось до ответа (%s) — повторяю", e)
            finally:
                stream.close()  # ответ остановили — обрываем соединение, чтобы модель не писала дальше
        if (usage := _usage(self.answer_model, metadata)) is not None:
            self._on_usage(usage)
            yield usage
