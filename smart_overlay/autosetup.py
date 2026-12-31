"""Подбор модели распознавания под ПК: таблица, проверка скорости, запасные варианты, память о сделанном выборе.

Ступень (Rung) — модель, где её считать и с какой точностью. ladder() даёт список ступеней от лучшей к худшей: первая
выбирается по таблице, следующие нужны, если она не запустилась или не успевает за речью. Пороги — из
docs/autosetup-notes.md. Модели Whisper base и tiny не выбираются никогда: украинский они распознают слишком плохо.

Что выбрано и почему — в setup.json рядом с настройками (SetupFile). Выбор, сделанный здесь, отличается от выбора
человека тем, что записан там: настройки, которые поменяли руками, программа сама не трогает, только предлагает.
"""

import json
import logging
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import hardware, models
from .config import APP_DIR
from .hardware import Hardware
from .models import SMALL, TINY, TINY_LANGUAGES, TURBO

log = logging.getLogger(__name__)

SETUP_PATH = APP_DIR / "setup.json"

# Роли: что делает этот ПК (config: whisper.role)
SPEECH, SLIDES, RECEIVE = "speech", "slides", "receive"

# Сколько МБ видеопамяти должно быть свободно. Модель занимает меньше, но память нужна ещё Teams, браузеру и игре
VRAM_NEED = {
    (TURBO, "float16"): 3500, (TURBO, "int8_float16"): 2000, (TURBO, "int8_float32"): 2500,
    (SMALL, "int8_float16"): 1200, (SMALL, "int8_float32"): 1200,
}
VRAM_USED = {(TURBO, "float16"): 2250, (TURBO, "int8_float16"): 1240, (TURBO, "int8_float32"): 1400,
             (SMALL, "float16"): 840, (SMALL, "int8_float16"): 500}  # сколько занимает сама модель (замер)
VRAM_UNKNOWN_TYPES = ("int8_float16", "int8_float32")  # сколько свободно — неизвестно: берём экономные
# Процессор: ядер и ГБ памяти. Часть памяти забирает встроенная видеокарта, поэтому «12 ГБ» — это 11 с чем-то
TURBO_CPU = (6, 11.0)
SMALL_CPU = (4, 7.0)
TINY_CPU = (2, 3.5)
QUICK_DOWNLOAD_MB = 100  # такую модель можно скачать и посреди урока
DISK_SPARE_MB = 1024  # столько места оставляем на диске после скачивания

# Тест скорости: отвечать успеваем, если фраза в 5 с распознаётся за 2,5 с; вести конспект — если 25 с речи за 12,5 с
SHORT_S, LONG_S = 5, 25
ANSWERS_LIMIT_S, NOTES_LIMIT_S = 2.5, 12.5

PRECISIONS = ("float16", "int8_float16", "int8_float32")  # от точной и прожорливой к экономным


@dataclass(frozen=True)
class Rung:
    model: str
    device: str
    compute_type: str
    beam_size: int

    @classmethod
    def of(cls, cfg: dict) -> "Rung":
        w = cfg["whisper"]
        if w["model"] == TINY:  # видеокарту и точность в настройках она не использует
            return cls(TINY, "cpu", "int8", w["beam_size"])
        return cls(w["model"], w["device"], w["compute_type"], w["beam_size"])

    def put(self, cfg: dict) -> None:
        cfg["whisper"].update(asdict(self))

    @property
    def full(self) -> bool:
        """Полная роль; small — запасная: он ошибается примерно в каждом третьем слове."""
        return self.model != SMALL

    @property
    def joins(self) -> bool:
        """Whisper на процессоре: фразы склеиваются в окна, и отвечать на вопросы во время записи некогда."""
        return self.device == "cpu" and self.model != TINY

    def __str__(self) -> str:
        return f"{self.model} · {self.device} · {self.compute_type}"


def _cuda(model: str, compute_type: str) -> Rung:
    return Rung(model, "cuda", compute_type, 5)


def _cpu(model: str) -> Rung:
    return Rung(model, "cpu", "int8", 1)


TINY_RUNG = Rung(TINY, "cpu", "int8", 4)


# ---------- таблица ----------

def fits(rung: Rung, hw: Hardware) -> bool:
    """Запустится ли ступень на видеокарте прямо сейчас: точность поддержана, свободной видеопамяти хватает."""
    if rung.device != "cuda":
        return True
    if not hw.cuda or rung.compute_type not in hw.cuda_types:
        return False
    if hw.vram_free_mb is None:
        return rung.compute_type in VRAM_UNKNOWN_TYPES
    # Моделей, которых нет в таблице, сама программа не выбирает; medium и large-v3 берут больше turbo
    need = VRAM_NEED.get((rung.model, rung.compute_type), 4500 if rung.compute_type == "float16" else 3500)
    return hw.vram_free_mb >= need


def cpu_rungs(hw: Hardware, language: str = "uk") -> list[Rung]:
    """TinyASR — первая: точность как у turbo, а процессор занят в десятки раз меньше. Но языков у неё всего три."""
    if hw.avx2 is False:
        return []
    tiny = [TINY_RUNG] if language in TINY_LANGUAGES else []
    strength, ram = hw.strength, hw.ram_gb
    if strength is None or ram is None:
        return [*tiny, _cpu(SMALL)]  # о чём не узнали — решит тест скорости
    if strength >= TURBO_CPU[0] and ram >= TURBO_CPU[1]:
        return [*tiny, _cpu(TURBO), _cpu(SMALL)]
    if strength >= SMALL_CPU[0] and ram >= SMALL_CPU[1]:
        return [*tiny, _cpu(SMALL)]
    return tiny if strength >= TINY_CPU[0] and ram >= TINY_CPU[1] else []


def _enough_disk(rung: Rung, hw: Hardware) -> bool:
    need = models.to_download_mb(rung.model)
    return not need or hw.disk_free_gb is None or hw.disk_free_gb * 1024 >= need + DISK_SPARE_MB


def ladder(hw: Hardware, small_only: bool = False, struggled: tuple = (), language: str = "uk") -> list[Rung]:
    """Ступени для этого ПК от лучшей к худшей; пусто — распознавать на нём нечем (остаются слайды и отметки).

    small_only — человек выбрал запасную роль: только лёгкие модели. struggled — ступени, которые на этом ПК уже не успевали.
    """
    big = [_cuda(TURBO, p) for p in PRECISIONS]
    little = [_cuda(SMALL, p) for p in PRECISIONS[1:]]
    cpu = cpu_rungs(hw, language)
    rungs = [r for r in big if fits(r, hw)]
    if rungs:
        rungs += [r for r in cpu if r.full] + [r for r in little if fits(r, hw)]
    else:
        rungs = [r for r in little if fits(r, hw)] + [r for r in cpu if r.full]
    rungs += [r for r in cpu if not r.full]
    rungs.sort(key=lambda r: r != TINY_RUNG)  # TinyASR — первая и на ПК с видеокартой: слова на лету умеет только она
    return [r for r in rungs if not (small_only and r.full and r != TINY_RUNG) and r not in struggled and _enough_disk(r, hw)]


def load_plan(first: Rung, hw: Hardware, chosen: Rung | None = None, language: str = "uk") -> list[Rung]:
    """Что пробовать при загрузке модели, по порядку. first — из настроек, chosen — что программа подобрала сама.

    Выбор человека пробуем как есть. Свой — сверяем со свободной видеопамятью: если её заняла игра, берём точность
    экономнее (только на этот раз, настройки не меняются). Дальше — запасные: следующая точность той же модели, затем
    модель, подходящая процессору. Та же большая модель на процессоре отставала бы от речи на весь урок.
    """
    if first.model == TINY:
        plan = [first] if language in TINY_LANGUAGES else []
        plan += [r for r in ladder(hw, language=language) if r.model != TINY] or ([] if plan else [first])
        return plan
    if first.device == "cuda":
        lower = PRECISIONS[PRECISIONS.index(first.compute_type) + 1:] if first.compute_type in PRECISIONS else ()
        same = [Rung(first.model, "cuda", p, first.beam_size) for p in lower if not hw.cuda_types or p in hw.cuda_types]
        # Модель не влезла на видеокарту ни с какой точностью — small на ней ещё может
        small = [r for r in (_cuda(SMALL, p) for p in PRECISIONS[1:]) if fits(r, hw)] if first.model != SMALL else []
        # Скачанная модель важнее лучшей: урок уже мог начаться, и ждать 1,6 ГБ некогда
        cpu = sorted(cpu_rungs(hw, language), key=lambda r: models.to_download_mb(r.model) > QUICK_DOWNLOAD_MB)
        plan = [first, *same]
        if first == chosen:
            plan = [r for r in plan if fits(r, hw)]
        if cpu and cpu[0].full:  # хуже small распознавать незачем, если процессор тянет большую
            plan += [cpu[0], *small, *cpu[1:]]
        else:
            plan += small + cpu
    else:
        plan = [first] + [r for r in cpu_rungs(hw, language) if first.full and (r == TINY_RUNG or not r.full)]
    return [r for i, r in enumerate(plan) if r not in plan[:i] and (r == first or _enough_disk(r, hw))]


# ---------- скорость ----------

@dataclass(frozen=True)
class Speed:
    short: float  # секунд на фразу в SHORT_S
    long: float  # секунд на окно в LONG_S

    @property
    def answers(self) -> bool:
        return self.short <= ANSWERS_LIMIT_S

    @property
    def notes(self) -> bool:
        return self.long <= NOTES_LIMIT_S


def measure(transcriber, device: str) -> Speed:
    """Лучший из двух замеров: случайную помеху (антивирус, обновление) за медленный ПК не принимаем."""
    def best(seconds: float, limit: float, joined: bool) -> float:
        first = transcriber.measure(seconds, joined)
        if first <= limit / 2 or first > limit * 3:  # и так ясно
            return first
        return min(first, transcriber.measure(seconds, joined))

    joined = device == "cpu"
    transcriber.measure(1, joined)  # первый вызов после загрузки медленнее
    return Speed(round(best(SHORT_S, ANSWERS_LIMIT_S, False), 2), round(best(LONG_S, NOTES_LIMIT_S, joined), 2))


def make_transcriber(rung: Rung, hw: Hardware, language: str):
    if rung.model == TINY:
        from .tinyasr import TinyTranscriber

        return TinyTranscriber(models.ensure(TINY), language, rung.beam_size, hardware.threads(hw))
    from .transcriber import Transcriber

    return Transcriber(models.ensure(rung.model), rung.device, rung.compute_type, language, rung.beam_size,
                       cpu_threads=hardware.threads(hw))


def cuda_broken(error: BaseException) -> bool:
    """Нет библиотек CUDA или драйвера: другая точность не поможет."""
    text = str(error).lower()
    return any(s in text for s in ("cublas", "cudnn", "is not found or cannot be loaded", "driver", "no cuda"))


@dataclass
class Attempt:
    rung: Rung
    speed: Speed | None = None
    failure: str = ""  # download — не скачалась, load — не запустилась, slow — не успевает за речью
    error: str = ""


@dataclass
class Outcome:
    attempts: list[Attempt] = field(default_factory=list)
    cancelled: bool = False

    @property
    def best(self) -> Attempt | None:
        last = self.attempts[-1] if self.attempts else None
        return last if last is not None and not last.failure else None

    @property
    def offline(self) -> bool:
        """Не подобралось, потому что модель не скачалась: стоит попробовать ещё раз, а не отказываться от речи."""
        return self.best is None and any(a.failure == "download" for a in self.attempts)


def fit(hw: Hardware, rungs: list[Rung], language: str, progress: Callable[[str, Rung, float], None],
        cancelled: Callable[[], bool], make=make_transcriber) -> Outcome:
    """Пробует ступени сверху вниз, пока одна не запустится и не успеет за речью.

    progress(шаг, ступень, доля): download | load | test.
    """
    outcome = Outcome()
    no_cuda = offline = False
    for rung in rungs:
        if cancelled():
            break
        if no_cuda and rung.device == "cuda" or offline and models.to_download_mb(rung.model):
            continue
        attempt = Attempt(rung)
        transcriber = None
        step = "download"
        try:
            if not models.ensure_in_background(
                    rung.model, lambda done, total: progress("download", rung, done / total if total else 0.0), cancelled):
                break
            step = "load"
            progress("load", rung, 0.0)
            transcriber = make(rung, hw, language)
            if cancelled():
                break
            progress("test", rung, 0.0)
            attempt.speed = measure(transcriber, rung.device)
            if not attempt.speed.notes:
                attempt.failure = "slow"
        except Exception as e:  # noqa: BLE001 — любая неудача означает «эта ступень не подходит»
            log.warning("Подбор: %s — %s", rung, e, exc_info=True)
            attempt.failure, attempt.error = step, str(e)[:300]
            no_cuda = no_cuda or rung.device == "cuda" and cuda_broken(e)
            offline = offline or step == "download"
        finally:
            del transcriber  # освободить память до загрузки следующей
        log.info("Подбор: %s — %s %s", rung, attempt.speed, attempt.failure or "подходит")
        outcome.attempts.append(attempt)
        if not attempt.failure:
            return outcome
    outcome.cancelled = cancelled()
    return outcome


# ---------- память о выборе ----------

class SetupFile:
    """setup.json. state: "" — программу настроили до появления подбора; new — первый запуск, ещё не настраивали;
    skipped — экран пропустили, модель взята по таблице без проверки; done — подобрана и проверена."""

    def __init__(self, path: Path | None = None):
        self._path = path or SETUP_PATH
        self._lock = threading.Lock()
        self._data = {"state": "", "rung": None, "speed": None, "hardware": None, "offered": [], "struggled": []}
        try:
            loaded = json.loads(self._path.read_text(encoding="utf-8"))
            self._data.update({k: v for k, v in loaded.items() if k in self._data})
            self.rung, self.speed, self.struggled  # noqa: B018 — проверить, что читается
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, AttributeError):
            log.exception("Не прочитать %s — считаю, что подбора не было", self._path)
            self._data.update(state="", rung=None, speed=None, offered=[], struggled=[])

    def update(self, **values) -> None:
        with self._lock:
            self._data.update(values)
            text = json.dumps(self._data, ensure_ascii=False, indent=1,
                              default=lambda o: asdict(o))
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".json.tmp")
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(self._path)
            except OSError:
                log.exception("Не записать %s", self._path)
            self._data = json.loads(text)

    @property
    def state(self) -> str:
        return self._data["state"]

    @property
    def rung(self) -> Rung | None:
        return Rung(**self._data["rung"]) if self._data["rung"] else None

    @property
    def speed(self) -> Speed | None:
        return Speed(**self._data["speed"]) if self._data["speed"] else None

    @property
    def struggled(self) -> tuple[Rung, ...]:
        """Ступени, не успевавшие за речью на настоящем уроке. Относятся к тому же железу: новое начинает заново."""
        return tuple(Rung(**r) for r in self._data["struggled"])

    def struggled_on(self, hw: Hardware) -> tuple[Rung, ...]:
        return self.struggled if self._data["hardware"] in (None, hw.fingerprint()) else ()

    def add_struggled(self, rung: Rung) -> None:
        if rung not in self.struggled:
            self.update(struggled=[*self.struggled, rung])

    def speed_of(self, rung: Rung) -> Speed | None:
        return self.speed if rung == self.rung else None

    def offer_once(self, reason: str, hw: Hardware) -> bool:
        """True — предложить: про это на этом железе ещё не говорили."""
        mark = json.dumps([reason, hw.fingerprint()], ensure_ascii=False)
        if mark in self._data["offered"]:
            return False
        self.update(offered=[*self._data["offered"], mark])
        return True


def answers_possible(rung: Rung, speed: Speed | None) -> bool:
    """Успеет ли распознавание за вопросом. Без замера: видеокарта — да, процессор — только с лёгкой моделью."""
    if speed is not None:
        return speed.answers
    return rung.device == "cuda" or rung.model in (SMALL, TINY)


def offer_reason(cfg: dict, hw: Hardware, setup: SetupFile) -> str:
    """Почему стоит предложить подбор на уже настроенном ПК; пусто — всё в порядке.

    Сколько видеопамяти свободно сейчас, не учитывается: это меняется само, и программа напоминала бы зря.
    """
    if cfg["whisper"]["role"] != SPEECH:
        return ""
    current = Rung.of(cfg)
    if current in setup.struggled_on(hw):
        return "slow"
    if current.model == TINY:
        return ""
    language = cfg["language"]["speech"]
    if current.device == "cuda" and not hw.cuda:
        return "no_cuda"
    if TINY_RUNG in ladder(hw, struggled=setup.struggled_on(hw), language=language):
        return "tiny"
    if current.device == "cuda":
        return ""
    if any(r.device == "cuda" for r in ladder(hw, struggled=setup.struggled_on(hw), language=language)[:1]):
        return "cuda"
    return "weak" if current.full and not any(r.model == TURBO for r in cpu_rungs(hw, language)) else ""
