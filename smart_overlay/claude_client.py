"""Запросы к Claude (Anthropic API): проверка «это вопрос?» и потоковый ответ со скриншотом и файлами пресета.

Что сделано ради скорости:
- соединение с сервером держится между запросами (не тратим время на TLS при каждом вопросе);
- инструкции и файлы пресета кэшируются на стороне Anthropic (prompt caching): повторно они не обрабатываются,
  и первые слова ответа приходят быстрее. Кэш прогревается заранее, при создании клиента;
- глубина размышлений по умолчанию низкая, а для claude-opus-5-5 есть быстрый режим.
"""

import base64
import copy
import logging
import time
from collections.abc import Iterator

import anthropic
import httpx2

from .context_files import PDF, TEXT, ContextFile
from .i18n import msg
from .llm import ContextPack, QuestionCheck, UsageCallback, build_instructions, check_result, resolve_api_key
from .usage import Usage

log = logging.getLogger(__name__)

KEEPALIVE_S = 120
ANSWER_MAX_TOKENS = 32000
CHECK_MAX_TOKENS = 2000
# Кэш на час: вопросы на созвоне или паре идут с паузами больше пяти минут, а файлы пресета большие
CACHE = {"type": "ephemeral", "ttl": "1h"}
# Если модель откажется отвечать по соображениям безопасности, сервер сам переспросит подходящую модель
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1"}
FAST_MODELS = {"claude-opus-5-5"}
# Режим «авто»: модель по сложности вопроса
AUTO_MODELS = {"easy": "claude-haiku-5-5", "medium": "claude-sonnet-5-5", "hard": "claude-opus-5-5"}


def _client(api_key: str) -> anthropic.Anthropic:
    limits = httpx2.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=KEEPALIVE_S)
    return anthropic.Anthropic(api_key=api_key, http_client=anthropic.DefaultHttpxClient(limits=limits))


def ping(api_key: str, model: str) -> str:
    """Короткий запрос для проверки ключа и названия модели из окна настроек."""
    with _client(api_key) as client:
        response = client.messages.create(
            model=model, max_tokens=256, output_config={"effort": "low"},
            messages=[{"role": "user", "content": "Ответь одним словом: ок"}],
        )
    return "".join(block.text for block in response.content if block.type == "text").strip()


def _b64(data: bytes) -> str:
    return base64.standard_b64encode(data).decode("ascii")


def _file_blocks(files: list[ContextFile]) -> list[dict]:
    blocks = []
    for file in files:
        if file.mime == TEXT:
            source = {"type": "text", "media_type": "text/plain", "data": file.text}
            blocks.append({"type": "document", "source": source, "title": file.name})
        elif file.mime == PDF:
            source = {"type": "base64", "media_type": PDF, "data": _b64(file.data)}
            blocks.append({"type": "document", "source": source, "title": file.name})
        else:
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": file.mime, "data": _b64(file.data)}})
    if blocks:
        blocks[-1] = {**blocks[-1], "cache_control": CACHE}  # всё до этого места кэшируется
    return blocks


def _usage(model: str, usage, fast: bool = False) -> Usage:
    return Usage("claude", model, input=usage.input_tokens or 0, output=usage.output_tokens or 0,
                 cache_read=usage.cache_read_input_tokens or 0, cache_write=usage.cache_creation_input_tokens or 0,
                 fast=fast)


class ClaudeClient:
    label = "Claude"
    provider = "claude"

    def __init__(self, cfg: dict, pack: ContextPack | None = None, on_usage: UsageCallback | None = None):
        claude = cfg["claude"]
        api_key = resolve_api_key(cfg, "claude")
        if not api_key:
            raise RuntimeError(msg("error.no_key"))
        self._client = _client(api_key)
        self._pack = pack or ContextPack()
        self._on_usage = on_usage or (lambda usage: None)
        answer_instruction, check_instruction = build_instructions(cfg, self._pack)
        self._files = _file_blocks(self._pack.whole)
        self.auto = claude["auto_model"]
        self.answer_model = AUTO_MODELS["hard"] if self.auto else claude["answer_model"]
        self.check_model = claude["check_model"]
        self._check_params = {
            "model": self.check_model,
            "max_tokens": CHECK_MAX_TOKENS,
            "system": [{"type": "text", "text": check_instruction, "cache_control": {"type": "ephemeral"}}],
            "output_config": {"effort": claude["check_effort"]},
        }
        # Одинаковые для прогрева кэша и для настоящих запросов: иначе прогретый кэш не совпадёт с запросом
        self._answer_params = {
            "model": self.answer_model,
            "max_tokens": ANSWER_MAX_TOKENS,
            "system": [{"type": "text", "text": answer_instruction, "cache_control": CACHE}],
            "output_config": {"effort": claude["answer_effort"]},
        }
        self._fast_wanted = claude["fast_mode"]
        self._fast = self._fast_wanted and self.answer_model in FAST_MODELS

    def for_level(self, level: str) -> "ClaudeClient":
        """Тот же клиент с моделью под сложность вопроса; без режима «авто» — он сам."""
        model = AUTO_MODELS.get(level, AUTO_MODELS["medium"])
        if not self.auto or model == self.answer_model:
            return self
        client = copy.copy(self)  # соединение, файлы и инструкции общие
        client.answer_model = model
        client._answer_params = {**self._answer_params, "model": model}
        client._fast = self._fast_wanted and model in FAST_MODELS
        return client

    def warm_up(self) -> None:
        """Прогревает кэш инструкций и файлов (запрос без ответа, max_tokens=0) и заодно открывает соединение."""
        started = time.monotonic()
        if self.auto:  # какая модель понадобится, ещё неизвестно, а кэш у каждой свой: только открываем соединение
            self._client.models.list(limit=1)
            log.info("Соединение с Claude открыто за %.2f c", time.monotonic() - started)
            return
        params = {**self._answer_params, "max_tokens": 0}
        if self._fast:
            params["speed"] = "fast"  # режим скорости тоже входит в ключ кэша
        response = self._client.messages.create(
            **params, messages=[{"role": "user", "content": [*self._files, {"type": "text", "text": "warmup"}]}]
        )
        log.info("Кэш Claude прогрет за %.2f c: записано %s, прочитано %s токенов", time.monotonic() - started,
                 response.usage.cache_creation_input_tokens, response.usage.cache_read_input_tokens)
        self._on_usage(_usage(self.answer_model, response.usage, self._fast))

    def check_question(self, transcript: str) -> str | None:
        """Возвращает полную формулировку вопроса или None, если последняя реплика — не вопрос."""
        response = self._client.messages.parse(
            **self._check_params, messages=[{"role": "user", "content": transcript}], output_format=QuestionCheck
        )
        self._on_usage(_usage(self.check_model, response.usage))
        return None if response.stop_reason == "refusal" else check_result(response.parsed_output)

    def _open(self, messages: list[dict], fast: bool):
        params = {**self._answer_params, "messages": messages}
        if fast:
            params["speed"] = "fast"
        if self.answer_model in FALLBACK_MODELS:
            return self._client.beta.messages.stream(**params, betas=[FALLBACK_BETA], fallbacks="default")
        return self._client.messages.stream(**params)

    def answer(self, request: str, screenshot_jpeg: bytes | None) -> Iterator[str | Usage]:
        content = [*self._files]  # кэшируются вместе с инструкциями
        if fragments := self._pack.fragments_for(request):  # у каждого вопроса свои — после кэшируемой части
            content.append({"type": "text", "text": fragments})
        if screenshot_jpeg:
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                         "data": _b64(screenshot_jpeg)}})
        content.append({"type": "text", "text": request})
        messages = [{"role": "user", "content": content}]
        fast = self._fast
        written = False
        while True:
            try:
                # Выход из with (в том числе когда ответ остановили) закрывает соединение — модель перестаёт писать
                with self._open(messages, fast) as stream:
                    try:
                        for event in stream:
                            if event.type == "text":
                                written = True
                                yield event.text
                            else:
                                yield ""  # модель ещё думает: если окно закрыли, прервать её можно уже здесь
                        final = stream.get_final_message()
                    except GeneratorExit:
                        # Ответ остановили: ввод уже оплачен — учитываем, сколько успело уйти
                        try:
                            snapshot = stream.current_message_snapshot
                        except Exception:  # noqa: BLE001 — сервер не успел ничего прислать
                            snapshot = None
                        if snapshot is not None:
                            self._on_usage(_usage(snapshot.model or self.answer_model, snapshot.usage, fast))
                        raise
                break
            except anthropic.RateLimitError:
                if not fast or written:
                    raise
                # У быстрого режима свой лимит запросов: исчерпали — отвечаем в обычном
                log.info("Лимит быстрого режима Claude — отвечаю в обычном")
                fast = False
        usage = _usage(final.model or self.answer_model, final.usage, fast)
        self._on_usage(usage)
        if final.stop_reason == "refusal":
            raise RuntimeError(msg("error.refusal"))
        yield usage
