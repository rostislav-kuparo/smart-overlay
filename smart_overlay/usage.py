"""Расход токенов и примерная стоимость запросов к ИИ, счётчик за день и дневной лимит для Claude.

Цены — за миллион токенов, примерные (на ноябрь 2026). Точные суммы — в консоли Anthropic; там же стоит задать
жёсткий месячный лимит расходов. Дневной лимит здесь — дополнительная страховка: когда оценка расходов за день
его достигает, программа отвечает через Gemini.
"""

import json
import logging
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from .config import APP_DIR

log = logging.getLogger(__name__)

USAGE_PATH = APP_DIR / "usage.json"
KEEP_DAYS = 60


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float

    @property
    def cache_write(self) -> float:
        return self.input * 2  # кэш на час стоит вдвое дороже обычного ввода


PRICES = {
    "claude-fable-5-2": Price(8.0, 40.0, 0.20),
    "claude-fable-5": Price(10.0, 50.0, 1.0),
    "claude-opus-5-6": Price(4.0, 20.0, 0.20),
    "claude-opus-5-5": Price(4.0, 20.0, 0.20),
    "claude-opus": Price(5.0, 25.0, 0.50),
    "claude-sonnet-5-6": Price(2.0, 10.0, 0.10),
    "claude-sonnet-5-5": Price(2.0, 10.0, 0.10),
    "claude-sonnet": Price(3.0, 15.0, 0.30),
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01),
    "claude-haiku": Price(1.0, 5.0, 0.10),
    "claude": Price(10.0, 50.0, 1.0),
}
FAST_MULTIPLIER = 2.0


def price_of(model: str) -> Price | None:
    """Цена модели, а незнакомой — цена её семейства с запасом: иначе дневной лимит перестал бы её считать."""
    while model:
        if model in PRICES:
            return PRICES[model]
        model = model.rpartition("-")[0]
    return None


@dataclass(frozen=True)
class Usage:
    """Токены одного запроса. input — без кэша, cache_read / cache_write — прочитано из кэша / записано в кэш."""

    provider: str
    model: str
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    fast: bool = False

    @property
    def total_input(self) -> int:
        return self.input + self.cache_read + self.cache_write

    @property
    def cost(self) -> float | None:
        """Примерная стоимость в долларах; None — цена неизвестна (например, бесплатный Gemini)."""
        price = price_of(self.model)
        if price is None:
            return None
        cost = (self.input * price.input + self.output * price.output + self.cache_read * price.cache_read
                + self.cache_write * price.cache_write) / 1_000_000
        return cost * (FAST_MULTIPLIER if self.fast else 1.0)


def format_tokens(count: int) -> str:
    return f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def format_cost(cost: float) -> str:
    return f"${cost:.3f}" if cost < 0.1 else f"${cost:.2f}"


class UsageStore:
    """Сумма расходов по дням и сервисам: {"2026-11-27": {"claude": 0.42}}. Переживает перезапуск программы."""

    def __init__(self, path: Path | None = USAGE_PATH):
        """path=None — считать только в памяти (для тестов)."""
        self._path = path
        self._lock = threading.Lock()
        self._days: dict[str, dict[str, float]] = {}
        if path is not None:
            try:
                self._days = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass

    def add(self, usage: Usage) -> None:
        cost = usage.cost
        if not cost:
            return
        today = date.today().isoformat()
        with self._lock:
            day = self._days.setdefault(today, {})
            day[usage.provider] = day.get(usage.provider, 0.0) + cost
            for old in sorted(self._days)[:-KEEP_DAYS]:
                del self._days[old]
            if self._path is None:
                return
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.write_text(json.dumps(self._days, indent=1), encoding="utf-8")
            except OSError:
                log.exception("Не удалось записать расходы")

    def today(self, provider: str) -> float:
        with self._lock:
            return self._days.get(date.today().isoformat(), {}).get(provider, 0.0)
