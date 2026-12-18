"""Генерация банка ответов в фоне: ответы на вопросы пресета пишет та же модель, с теми же инструкциями и файлами
пресета, что и во время занятия. Только без расшифровки разговора и скриншота — их заранее нет.

Все изменения банка (новые вопросы, готовые ответы, правки вручную) идут через BankJobs под одной блокировкой:
окно настроек и генерация пишут в один и тот же файл.
"""

import copy
import logging
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

from . import answer_bank
from .answer_bank import AnswerBank, BankItem
from .config import find_preset
from .i18n import msg
from .llm import make_client, provider
from .usage import Usage, format_cost

log = logging.getLogger(__name__)

WORKERS = 2  # два вопроса сразу: заметно быстрее и не упирается в лимит запросов бесплатного Gemini
STOP_AFTER_FAILURES = 3  # столько ошибок подряд — дальше не пробуем (нет ключа, исчерпан лимит, нет сети)
REQUEST = (
    "Ответ готовится заранее, по списку вопросов к занятию (вопрос № {number}). Расшифровки разговора и скриншота "
    "нет — отвечай на сам вопрос.\n\nВопрос: {question}"
)


class _Job:
    def __init__(self, preset: str, numbers: list[int]):
        self.preset = preset
        self.numbers = numbers
        self.cancelled = threading.Event()
        self.running = True
        self.done = 0
        self.failed = 0
        self.failures_in_row = 0
        self.current: set[int] = set()
        self.cost = 0.0
        self.error = ""
        self.finished = threading.Event()

    def state(self) -> dict:
        return {"running": self.running, "total": len(self.numbers), "done": self.done, "failed": self.failed,
                "current": sorted(self.current), "cost": format_cost(self.cost) if self.cost else "",
                "error": self.error, "cancelled": self.cancelled.is_set()}


class BankJobs:
    """preset во всех методах — id пресета."""

    def __init__(self, get_cfg: Callable[[], dict], usage=None, client_factory: Callable | None = None):
        """client_factory(cfg, on_usage) — для тестов; по умолчанию клиент выбранной в настройках модели."""
        self._get_cfg = get_cfg
        self._usage = usage
        self._client_factory = client_factory or (lambda cfg, on_usage: make_client(cfg, None, on_usage))
        self._lock = threading.RLock()
        self._jobs: dict[str, _Job] = {}

    # ---------- банк ----------

    def bank(self, preset: str) -> AnswerBank:
        with self._lock:
            return answer_bank.load_bank(preset)

    @property
    def busy(self) -> bool:
        return any(job.running for job in list(self._jobs.values()))

    def state(self, preset: str) -> dict | None:
        job = self._jobs.get(preset)
        return job.state() if job is not None else None

    def _change(self, preset: str, change: Callable[[AnswerBank], AnswerBank | None]) -> AnswerBank:
        with self._lock:
            bank = answer_bank.load_bank(preset)
            bank = change(bank) or bank
            answer_bank.save_bank(bank)
            return bank

    def set_questions(self, preset: str, items: list[BankItem], source: str) -> AnswerBank:
        return self._change(preset, lambda bank: answer_bank.merge_questions(bank, items, source))

    def edit(self, preset: str, number: int, answer: str) -> AnswerBank:
        def change(bank: AnswerBank) -> None:
            if (item := bank.item(number)) is None:
                raise KeyError(number)
            item.answer, item.edited, item.error, item.updated = answer.strip(), True, "", answer_bank.now()

        return self._change(preset, change)

    def remove(self, preset: str, number: int) -> AnswerBank:
        def change(bank: AnswerBank) -> None:
            bank.items = [item for item in bank.items if item.number != number]

        return self._change(preset, change)

    def clear(self, preset: str) -> None:
        self.cancel(preset)
        with self._lock:
            answer_bank.delete_bank(preset)

    # ---------- генерация ----------

    def start(self, preset: str, numbers: list[int] | None = None) -> str:
        """Запускает генерацию: numbers — какие вопросы (None — все без ответа). Пустая строка — запущено,
        иначе текст причины, почему нет."""
        with self._lock:
            job = self._jobs.get(preset)
            if job is not None and job.running:
                return msg("bank.running")
            bank = answer_bank.load_bank(preset)
            if not bank.items:
                return msg("bank.empty")
            if numbers is None:
                numbers = [item.number for item in bank.items if not item.answer.strip()]
            numbers = [n for n in numbers if bank.item(n) is not None]
            if not numbers:
                return msg("bank.nothing_to_do")
            cfg = self._preset_cfg(preset)
            if cfg is None:
                return msg("bank.no_preset")
            if error := self._limit_error(cfg):
                return error
            job = self._jobs[preset] = _Job(preset, numbers)
        threading.Thread(target=self._run, args=(job, cfg), name="bank", daemon=True).start()
        return ""

    def cancel(self, preset: str) -> None:
        if (job := self._jobs.get(preset)) is not None:
            job.cancelled.set()

    def wait(self, preset: str, timeout: float | None = None) -> None:
        """Для тестов: дождаться конца генерации."""
        job = self._jobs.get(preset)
        if job is not None:
            job.finished.wait(timeout)

    def _preset_cfg(self, preset: str) -> dict | None:
        """Настройки, в которых этот пресет активен: инструкции и файлы контекста берутся его."""
        cfg = self._get_cfg()
        if find_preset(cfg, preset) is None:
            return None
        cfg = {**cfg, "presets": {**cfg["presets"], "active": preset}}
        return copy.deepcopy(cfg)

    def _limit_error(self, cfg: dict) -> str:
        limit = cfg["claude"]["daily_limit"]
        if provider(cfg) != "claude" or not limit or self._usage is None:
            return ""
        spent = self._usage.today("claude")
        return msg("error.limit", spent=format_cost(spent), limit=format_cost(limit)) if spent >= limit else ""

    def _run(self, job: _Job, cfg: dict) -> None:
        def on_usage(usage: Usage) -> None:
            if self._usage is not None:
                self._usage.add(usage)
            job.cost += usage.cost or 0.0

        try:
            client = self._client_factory(cfg, on_usage)
        except Exception as e:
            log.exception("Банк ответов: модель недоступна")
            job.error = str(e)
        else:
            log.info("Банк ответов «%s»: генерирую %d ответов (%s)", job.preset, len(job.numbers),
                     getattr(client, "answer_model", ""))
            with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="bank") as pool:
                list(pool.map(lambda number: self._answer_one(job, cfg, client, number), job.numbers))
        finally:
            job.running = False
            job.current.clear()
            job.finished.set()
            log.info("Банк ответов «%s»: готово %d, ошибок %d%s", job.preset, job.done, job.failed,
                     ", остановлено" if job.cancelled.is_set() else "")

    def _answer_one(self, job: _Job, cfg: dict, client, number: int) -> None:
        if job.cancelled.is_set():
            return
        if error := self._limit_error(cfg):
            job.error = error
            job.cancelled.set()
            return
        item = self.bank(job.preset).item(number)
        if item is None:  # вопрос убрали, пока шла генерация
            return
        question = item.question
        job.current.add(number)
        parts: list[str] = []
        try:
            with closing(client.answer(REQUEST.format(number=number, question=question), None)) as stream:
                for chunk in stream:
                    if job.cancelled.is_set():
                        return  # выход из with обрывает соединение
                    if not isinstance(chunk, Usage):
                        parts.append(chunk)
            answer = "".join(parts).strip()
            if not answer:
                raise RuntimeError(msg("bank.empty_answer"))
        except Exception as e:
            log.exception("Банк ответов: ошибка на вопросе %d", number)
            job.failed += 1
            job.failures_in_row += 1
            self._store(job.preset, number, question, error=str(e)[:300])
            if job.failures_in_row >= STOP_AFTER_FAILURES:
                job.error = msg("bank.failed_many", error=str(e)[:300])
                job.cancelled.set()
            return
        finally:
            job.current.discard(number)
        job.failures_in_row = 0
        job.done += 1
        self._store(job.preset, number, question, answer=answer, model=getattr(client, "answer_model", ""))

    def _store(self, preset: str, number: int, question: str, *, answer: str = "", model: str = "",
               error: str = "") -> None:
        def change(bank: AnswerBank) -> None:
            item = bank.item(number)
            if item is None or item.question != question:
                return  # вопрос за это время заменили — ответ на старый не нужен
            if answer:
                item.answer, item.model, item.edited, item.error = answer, model, False, ""
                item.updated = answer_bank.now()
            else:
                item.error = error

        self._change(preset, change)
