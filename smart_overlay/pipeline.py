"""Конвейер: звук → фразы → текст → вопрос → скриншот → модель ИИ (Gemini или Claude) → сигналы для оверлея.

Потоки:
- audio  — захват звука и нарезка на фразы (Silero VAD);
- asr    — распознавание фраз, поиск кандидатов в вопросы; на процессоре фразы склеиваются в окна (_take);
- ask-*  — проверка вопроса и потоковый ответ модели (несколько штук параллельно);
- early  — ответ, который начали готовить, пока идёт проверка вопроса;
- shot-* — скриншот, пока идёт проверка вопроса.

Все фразы и все срабатывания детектора (с итогом: ответ, остановлен, «не вопрос», повтор, ошибка) пишутся в историю.
"""

import itertools
import logging
import queue
import re
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from difflib import SequenceMatcher

from PySide6.QtCore import QObject, Signal

from . import answer_bank, autosetup, hardware, lecture, models
from .audio import LoopbackCapture, PhraseSegmenter, SileroVAD
from .config import active_preset, visible_presets
from .detector import looks_like_question, mentions_name, name_stems
from .history import HistoryStore
from .i18n import msg
from .live import Ended, LiveSpeech
from .llm import (
    PROVIDER_NAMES, QUESTION_MARK, Aside, Question, Repeat, Request, Unfinished, guess_level, make_client, other_provider, provider,
    resolve_api_key, user_names,
)
from .screenshot import grab_screen, to_jpeg
from .transcriber import JOIN_GAP_S, WINDOW_S, Transcriber
from .usage import Usage, UsageStore, format_cost, format_tokens

log = logging.getLogger(__name__)

REPEAT_WINDOW_S = 60  # дословный повтор (сравнение текста) ловится в пределах минуты
REPEAT_SIMILARITY = 0.85
RECENT_QUESTIONS_S = 300  # смысловой повтор (решает модель проверки) — в пределах пяти минут
RECENT_QUESTIONS_MAX = 8
ASK_WORKERS = 6  # проверка нового вопроса не должна ждать, пока допишутся старые ответы
AI_SECTIONS = ("ai", "gemini", "claude", "prompts", "presets", "language", "files", "detector")  # для клиентов
CONTINUATION_TIMEOUT_S = 10  # сколько ждать расшифровку продолжения после вопроса
ADDRESSED_S = 20  # после обращения по имени следующие фразы в течение этого времени — кандидаты в вопросы
PREDECESSOR_WAIT_S = 120  # сколько новый конвейер ждёт, пока прежний договорит свою фразу
FLUSH_DELAY_S = 0.3  # звук доходит с задержкой: столько ещё слушаем, прежде чем оборвать фразу по «Стоп»
# На процессоре фразы распознаются окнами до WINDOW_S секунд. Окно собрано, когда следующая фраза в него не влезает,
# когда в нём уже столько речи — или когда первая фраза ждёт так долго (лектор замолчал)
WINDOW_ENOUGH_S = 20
WINDOW_WAIT_S = 25
LOADING_LIMIT_S = 3600  # дольше модель не скачивают и не загружают: это уже зависание, обновлению оно не помеха
BACKLOG_WARN_S = 90  # распознавание отстало от речи настолько — сказать об этом во время записи
CHECK_MEMORY_S = 600  # столько хода занятия видит проверка вопроса
CLAUDE_MEMORY_S = 600  # …и ответ Claude: каждая лишняя минута лекции — деньги за каждый вопрос
KEEP_SPEECH_S = 3600  # дольше речь в памяти не держим
BREAK_S = 900  # молчали дольше — началось другое занятие: прежнее в контекст не берём
UNFINISHED_WAIT_S = 8  # сколько ждать конец оборвавшегося вопроса
PICK_LIMIT = 10  # сколько последних предложений показывать по кнопке «Спросить сейчас»
SUBJECT_VOTES = 3  # столько вопросов подряд не по выбранному предмету — предлагаем сменить его
GIVEN_ANSWERS_S = 900  # недавние ответы программы, которые видит следующий ответ
REMEMBERED_ANSWERS = 50  # столько последних вопросов можно переспросить у другой модели

LEVELS = {"easy": 1, "medium": 2, "hard": 3}  # сложность вопроса — для «авто» у Claude
# Слова на лету (live.py)
LIVE_CHECKS = 3  # столько раз за фразу проверяем вопрос заранее: каждый — запрос к модели
LIVE_MIN_WORDS = 3  # «Що таке?» посреди слова — ещё не вопрос
LIVE_SAME = 0.9  # окончательный текст похож на услышанный заранее — годится и проверка, сделанная по нему
CONTINUATION_WORDS = 5  # столько слов хватает, чтобы понять, что говорящий сам отвечает на свой вопрос
CONTINUATION_WORDS_S = 4  # …и столько их ждём

# Номера ответов общие для всех конвейеров: после перезапуска (смена настроек) хвост старого ответа
# не перепутается с новым.
_answer_ids = itertools.count(1)
# Ответы, которые сейчас пишутся: номер → флаг «остановить». Тоже общие: окно могло пережить перезапуск конвейера.
_running: dict[int, threading.Event] = {}


def _ms_since(moment: float) -> int:
    return int((time.monotonic() - moment) * 1000)


def new_answer_id() -> int:
    return next(_answer_ids)


_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")


def cancel_answer(answer_id: int) -> None:
    """Останавливает ответ. Поток заметит флаг на следующем куске ответа и оборвёт соединение."""
    if (cancelled := _running.get(answer_id)) is not None:
        cancelled.set()


class _Failure:
    def __init__(self, error: BaseException):
        self.error = error


class _Drain:
    """Метка в очереди фраз: всё, что сказали до неё, распознано."""

    def __init__(self, token: object):
        self.token = token


class EarlyAnswer:
    """Ответ, который начали готовить, пока модель проверяет «это вопрос?». Куски копятся в очереди.

    Если проверка скажет «да», окно ответа сразу получает уже пришедшие куски; если «нет» — ответ отменяется.
    """

    _END = object()

    def __init__(self, client, request: str, screenshot: Future):
        self.client = client
        self.provider = getattr(client, "provider", "")
        self._queue: queue.Queue = queue.Queue()
        self._cancelled = threading.Event()
        threading.Thread(target=self._run, args=(client, request, screenshot), name="early", daemon=True).start()

    def _run(self, client, request: str, screenshot: Future) -> None:
        try:
            shot = screenshot.result()
            if self._cancelled.is_set():
                return
            with closing(client.answer(request, shot)) as stream:
                for chunk in stream:
                    if self._cancelled.is_set():
                        return  # выход из with обрывает соединение
                    self._queue.put(chunk)
        except BaseException as e:  # noqa: BLE001 — ошибку покажет тот, кто читает ответ
            self._queue.put(_Failure(e))
        finally:
            self._queue.put(self._END)

    def __iter__(self):
        while (item := self._queue.get()) is not self._END:
            if isinstance(item, _Failure):
                raise item.error
            yield item

    def close(self) -> None:
        self._cancelled.set()


class Check:
    """Проверка «это вопрос?», которая уже идёт, и ответ, который готовится вместе с ней."""

    def __init__(self, text: str, transcript: str, recent: list[str], seen: int, checker, shot: Future,
                 early: EarlyAnswer | None):
        self.text, self.transcript, self.recent, self.seen = text, transcript, recent, seen
        self.checker, self.shot, self.early = checker, shot, early
        self.ms = 0
        self._result: Future = Future()
        threading.Thread(target=self._run, name="check", daemon=True).start()

    def _run(self) -> None:
        started = time.monotonic()
        try:
            question = self.checker.check_question(self.transcript)
        except BaseException as e:  # noqa: BLE001 — ошибку покажет тот, кто ждёт
            self._result.set_exception(e)
        else:
            self.ms = _ms_since(started)
            self._result.set_result(question)

    def result(self):
        return self._result.result()

    def close(self) -> None:
        if self.early is not None:
            self.early.close()


def _likeness(one: str, two: str) -> float:
    words = [" ".join(re.findall(r"\w+", text.lower())) for text in (one, two)]
    return SequenceMatcher(None, *words).ratio()


class Events(QObject):
    """Сигналы из рабочих потоков в GUI-поток (Qt сам ставит их в очередь главного потока)."""

    status = Signal(str, str)  # текст, вид: ok | busy | idle | error
    transcript = Signal(str)
    # Номер фразы и что в ней слышно к этому моменту: окончательно, начатое предложение. Обе строки пусты — убрать
    live = Signal(int, str, str)
    # текст, начало и конец речи (time.monotonic), уверенность (avg_logprob, no_speech_prob) — для конспекта урока
    phrase = Signal(str, float, float, object)
    drained = Signal(object)  # метка из Pipeline.drain(): все фразы, сказанные до неё, уже пришли сигналом phrase
    question = Signal(int, str, str, str)  # номер ответа, вопрос, модель, сервис — открывается новое окно ответа
    answer_chunk = Signal(int, str)
    answer_done = Signal(int, str)  # номер ответа, расход токенов и примерная цена
    answer_failed = Signal(int, str)  # номер ответа, текст ошибки
    hotkey = Signal(str)
    subject_hint = Signal(str)  # id предмета: говорят, похоже, о нём, а выбран другой


class LimitReached(RuntimeError):
    pass


class Pipeline:
    def __init__(self, cfg: dict, events: Events, history: HistoryStore, usage: UsageStore | None = None,
                 setup: autosetup.SetupFile | None = None):
        self._cfg = cfg
        self._setup = setup  # что подобрано под этот ПК
        self._usage = usage or UsageStore(None)
        self._events = events
        self._history = history
        self._phrases: queue.Queue = queue.Queue()
        # Что говорили: (когда распознано, текст). При перезапуске конвейера достаётся преемнику вместе с замком
        self._recent: deque[tuple[float, str]] = deque()
        self._recent_lock = threading.Lock()
        self._answered: set[float] = set()  # моменты фраз, на которые уже ответили, — для списка предложений
        self._given: deque[tuple[float, str, str]] = deque(maxlen=5)  # недавние ответы: когда, вопрос, суть
        self._subject_votes: deque[str] = deque(maxlen=SUBJECT_VOTES)
        self._workers = ThreadPoolExecutor(max_workers=ASK_WORKERS, thread_name_prefix="ask")
        self._shots = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shot")
        self._stop = threading.Event()
        self._loading_since: float | None = None
        self._paused = threading.Event()
        self._answering = 0  # сколько ответов сейчас пишется (каждый в своём окне)
        self._answering_lock = threading.Lock()
        # Вопросы, на которые уже начали отвечать: (номер, время, формулировка). Номер растёт — так видно,
        # какие вопросы подтвердились, пока шла проверка этого.
        self._questions: deque[tuple[int, float, str]] = deque(maxlen=RECENT_QUESTIONS_MAX)
        self._questions_seq = 0
        self._questions_lock = threading.Lock()
        self._clients: dict = {}  # сервис → клиент модели (GeminiClient или ClaudeClient)
        self._clients_lock = threading.Lock()
        self._ai_error = ""
        self._addressed_until = 0.0  # до этого момента фразы считаются возможным вопросом к пользователю
        self._last_onset = 0.0  # когда в последний раз началась речь — чтобы заметить продолжение после вопроса
        # Номер ответа → с чем его задавали: чтобы переспросить у другой модели из окна ответа
        self._asked: OrderedDict[int, dict] = OrderedDict()
        self._live: LiveSpeech | None = None
        self._live_text = (0, "")  # номер фразы и что в ней слышно
        self._ahead: tuple[int, int, Check] | None = None  # фраза, сколько раз её проверяли заранее, последняя проверка
        self._ahead_lock = threading.Lock()
        self._bank_shown: dict[int, float] = {}  # номер вопроса из банка ответов → когда его ответ показали
        self._audio_thread: threading.Thread | None = None
        self._asr_thread: threading.Thread | None = None
        self._flushes: list[tuple[float, object]] = []  # (когда оборвать фразу, метка)
        self._flush_lock = threading.Lock()
        self.role = cfg["whisper"]["role"]
        # Чем распознаётся на самом деле (CUDA могла не запуститься); None — нечем: роль без речи или ничего не вышло
        self.rung = autosetup.Rung.of(cfg) if self.role == autosetup.SPEECH else None
        self._plan: list[autosetup.Rung] = []  # что ещё попробовать, если эта модель откажет
        self._transcriber: Transcriber | None = None
        self._listening = False  # модель загружена и звук захватывается (без речи — просто готов)
        self._recognizing = 0  # сколько фраз уже взяли из очереди и распознают прямо сейчас
        self.recording = False  # идёт запись урока или дораспознаются её последние фразы
        self._behind = False  # распознавание сильно отстало — об этом уже сказано
        self._successor: Pipeline | None = None  # нас перезапускают: нераспознанное достанется ему
        self._predecessor: threading.Thread | None = None  # распознавание прежнего конвейера: ещё договаривает фразу
        self.lecture_quiet = False  # идёт запись конспекта и отвечать на вопросы не нужно

    # ---------- управление ----------

    def start(self) -> None:
        self._restore_speech()
        self._asr_thread = threading.Thread(target=self._run_asr, name="asr", daemon=True)
        self._asr_thread.start()

    def stop(self, successor: "Pipeline | None" = None) -> None:
        """successor — конвейер с новыми настройками (ещё не запущенный): очередь нераспознанных фраз переходит ему,
        иначе перезапуск посреди урока терял бы речь."""
        self._successor = successor
        if successor is not None:  # память о занятии общая: последнюю фразу этот конвейер ещё договорит в неё же
            successor._recent, successor._recent_lock = self._recent, self._recent_lock
            successor._answered, successor._given, successor._asked = self._answered, self._given, self._asked
            with self._questions_lock:
                successor._questions, successor._questions_seq = deque(self._questions, RECENT_QUESTIONS_MAX), self._questions_seq
        self._stop.set()
        self._workers.shutdown(wait=False, cancel_futures=True)
        self._shots.shutdown(wait=False, cancel_futures=True)
        if self._audio_thread is not None:
            self._audio_thread.join(timeout=2)  # даём закрыть аудиопоток до выхода интерпретатора
        if successor is not None:
            successor._predecessor = self._asr_thread
            while True:
                try:
                    successor._phrases.put(self._phrases.get_nowait())
                except queue.Empty:
                    break

    def wait_stopped(self, timeout: float) -> None:
        """После stop(): дождаться, пока модель освободит память."""
        if self._asr_thread is not None:
            self._asr_thread.join(timeout)

    def start_after(self, thread: threading.Thread) -> None:
        """start(), но модель загрузится, только когда закончится этот поток (он сам держит модель в памяти)."""
        self._predecessor = thread
        self.start()

    def pending(self, token: object) -> int:
        """Сколько фраз осталось распознать до сигнала drained(token)."""
        with self._phrases.mutex:
            items = list(self._phrases.queue)
            count = self._recognizing
        for item in items:
            if isinstance(item, _Drain):
                if item.token == token:
                    break
            else:
                count += 1
        return count

    def update_config(self, cfg: dict) -> None:
        """Применяет настройки, не требующие перезагрузки модели распознавания (ИИ, пресет, скриншот, детектор)."""
        changed = any(self._cfg[section] != cfg[section] for section in AI_SECTIONS)
        self._cfg = cfg
        if changed:  # а не на каждое перетаскивание окна: новый клиент — это полсекунды и новое соединение
            with self._clients_lock:
                self._clients = {}
            self._workers.submit(self._warm_up_ai)

    def reload_context(self) -> None:
        """Конспекты предмета поменялись — дальше отвечаем с новыми."""
        with self._clients_lock:
            self._clients = {}
        self._workers.submit(self._warm_up_ai)

    def drain(self, token: object) -> None:
        """Просит распознать всё, что сказали до этого момента, — и начатую фразу тоже. Не ждёт: когда всё готово,
        придёт сигнал drained(token) — после сигналов phrase этих фраз. Слушать дальше это не мешает."""
        with self._flush_lock:
            if self._audio_thread is not None and self._audio_thread.is_alive() and not self._stop.is_set():
                self._flushes.append((time.monotonic() + FLUSH_DELAY_S, token))
                return
        if self._asr_thread is not None and self._asr_thread.is_alive() and (
                self._predecessor is not None or not self._phrases.empty()):
            self._phrases.put(_Drain(token))
        else:
            self._events.drained.emit(token)  # ещё (или уже) не слушаем — ждать нечего

    def _flush_due(self, everything: bool = False) -> list[object]:
        now = time.monotonic()
        with self._flush_lock:
            due = [token for moment, token in self._flushes if everything or moment <= now]
            self._flushes = [(m, token) for m, token in self._flushes if token not in due]
            return due

    def set_paused(self, paused: bool) -> None:
        if paused:
            self._paused.set()
        else:
            self._paused.clear()
        self.refresh_status()

    def refresh_status(self) -> None:
        """Показывает обычное состояние (слушаю / пауза) — например, после смены языка или режима."""
        if self._listening:
            self._status(*self._idle_status())

    @property
    def asr_model(self) -> str:
        return self.rung.model if self.rung else ""

    @property
    def asr_device(self) -> str:
        return self.rung.device if self.rung else ""

    def vram_mb(self) -> int:
        """Сколько видеопамяти примерно занимает модель: при новом подборе она освободится."""
        return autosetup.VRAM_USED.get((self.rung.model, self.rung.compute_type), 0) \
            if self._transcriber is not None and self.asr_device == "cuda" else 0

    def answers_blocked(self) -> str:
        """Почему сейчас нельзя отвечать на услышанное: role — речь не распознаётся, recording — процессор занят
        конспектом, slow — не успевает за вопросом. Пусто — можно."""
        if self.rung is None:
            return "role"
        if self.rung.joins and self.recording:
            return "recording"
        speed = self._setup.speed_of(self.rung) if self._setup is not None else None
        return "" if autosetup.answers_possible(self.rung, speed) else "slow"

    def _idle_status(self) -> tuple[str, str]:
        if self.role != autosetup.SPEECH:
            return msg(f"status.role_{self.role}"), "ok"
        if self.rung is None:
            return msg("status.no_speech"), "error"
        if self._paused.is_set():
            return msg("status.paused"), "idle"
        if not self._cfg["detector"]["auto_answer"]:
            return msg("status.listening_manual"), "ok"
        if reason := self.answers_blocked():
            return msg(f"status.listening_{reason}"), "ok"
        return msg("status.listening"), "ok"

    def ask_now(self) -> None:
        """Ручной запрос: последний вопрос из разговора или то, что на экране."""
        self._workers.submit(self._answer, None, kind="manual")

    def recent_sentences(self, limit: int = PICK_LIMIT) -> list[dict]:
        """Последние предложения, новые сверху, — из них выбирают, на что ответить.

        [{"moment": фраза, "text", "time", "question": похоже на вопрос, "answered": на эту фразу уже отвечали}]
        """
        offset = time.time() - time.monotonic()
        found: list[dict] = []
        for moment, phrase in self._speech(CHECK_MEMORY_S):
            for number, text in enumerate(part for part in _SENTENCE_END.split(phrase.strip()) if part):
                # Распознавание режет речь по паузам: предложение без точки в конце продолжается в следующей фразе
                if not number and found and found[-1]["text"][-1] not in ".!?…" and len(found[-1]["text"]) < 200:
                    text = f"{found.pop()['text']} {text}"
                found.append({"moment": moment, "text": text})
        found = [item for item in found if len(item["text"].split()) > 1 or "?" in item["text"]][-limit:]
        return [{**item, "time": datetime.fromtimestamp(item["moment"] + offset).strftime("%H:%M"),
                 "question": looks_like_question(item["text"]), "answered": item["moment"] in self._answered}
                for item in reversed(found)]

    def ask_sentence(self, moment: float, text: str) -> Future | None:
        """Отвечает на предложение, выбранное из recent_sentences(), — с тем, что сказали до и после него."""
        return self._workers.submit(self._answer_sentence, moment, text)

    def _answer_sentence(self, moment: float, text: str) -> None:
        with self._recent_lock:
            heard = next((phrase for at, phrase in self._recent if at == moment), text)
        self._answered.add(moment)
        self._remember_question(text)
        # Снимок — только то, что показывают на занятии: вопрос уже выбран, посторонние окна только сбили бы
        self._answer(text, kind="manual", heard=heard, screenshot=self._grab_share(), grab=False, picked=True)

    def renew_answer(self, answer_id: int) -> int:
        """Новый номер для вернувшегося окна ответа: переспросить из него можно, как из прежнего."""
        renewed = new_answer_id()
        if (asked := self._asked.get(answer_id)) is not None:
            self._asked[renewed] = asked
        return renewed

    def ask_text(self, text: str) -> Future | None:
        """Вопрос, набранный вручную (окно чата). «3» или «вопрос 3» — готовый ответ из банка, если он есть."""
        text = text.strip()
        if not text:
            return None
        return self._workers.submit(self._answer, text, kind="manual", heard=text, typed=True)

    def ask_again(self, event_id: int) -> Future | None:
        """Повторяет вопрос из истории — с тем же контекстом разговора и тем же скриншотом, если он сохранён."""
        event = self._history.event(event_id)
        if event is None:
            return None
        return self._workers.submit(
            self._answer, event["question"] or event["heard"] or None, kind="reask", heard=event["heard"],
            context=event["context"], screenshot=self._history.screenshot(event_id), grab=False,
        )

    def reask(self, answer_id: int, name: str) -> Future | None:
        """Тот же вопрос, тот же контекст и скриншот — но ответит другая модель (кнопка в окне ответа)."""
        asked = self._asked.get(answer_id)
        if asked is None:
            return None
        return self._workers.submit(self._answer, asked["question"], kind="reask", heard=asked["heard"],
                                    context=asked["short"] if name == "claude" else asked["lines"], screenshot=asked["screenshot"], grab=False, service=name)

    def bank_questions(self) -> list[dict]:
        """Вопросы банка активного пресета с готовыми ответами — подсказки в окне чата."""
        try:
            bank = answer_bank.active_bank(self._cfg)
        except Exception:
            log.exception("Не удалось прочитать банк ответов")
            return []
        return [{"number": i.number, "question": i.question} for i in (bank.ready if bank else [])]

    def can_reask(self, answer_id: int) -> bool:
        return answer_id in self._asked

    def answer_phrase(self, phrase_id: int) -> Future | None:
        """Отвечает на фразу из расшифровки, которую детектор пропустил, — с контекстом того момента."""
        phrase = self._history.phrase(phrase_id)
        if phrase is None:
            return None
        context = self._history.context_before(phrase, CHECK_MEMORY_S)
        return self._workers.submit(
            self._answer, phrase["text"], kind="reask", heard=phrase["text"], context=context,
            phrase_id=phrase_id, grab=False,
        )

    # ---------- потоки ----------

    def _run_asr(self) -> None:
        if self.role == autosetup.SPEECH:
            self._status(msg("status.loading_model"), "busy")
        if self._predecessor is not None:  # его последняя фраза должна прийти раньше наших
            self._predecessor.join(timeout=PREDECESSOR_WAIT_S)
            self._predecessor = None
        transcriber = self._load_transcriber() if self.role == autosetup.SPEECH else None
        if transcriber is None or self._stop.is_set():
            self._release_waiting()
            if not self._stop.is_set():  # без распознавания остальное работает: слайды, отметки, вопросы текстом
                self.rung = None
                self._warm_up_ai()
                self._listening = True
                if self.role != autosetup.SPEECH:
                    self.refresh_status()
            return
        self._transcriber = transcriber  # до запуска звука: слова на лету нужны с первой же фразы
        audio = threading.Thread(target=self._run_audio, name="audio", daemon=True)
        audio.start()
        self._audio_thread = audio  # уже запущенный: stop() из другого потока сразу его ждёт
        self._warm_up_ai()
        del transcriber  # иначе при смене модели на ходу в памяти остались бы обе
        try:
            self._recognize()
        finally:
            self._transcriber = None
            self._audio_thread.join(timeout=2)  # он тоже мог отложить метку
            self._release_waiting()

    def _release_waiting(self) -> None:
        """Распознавать больше некому: тех, кто ждёт последних фраз, отпускаем. Если есть преемник, дождутся его."""
        if self._successor is not None:
            return
        while True:
            try:
                item = self._phrases.get_nowait()
            except queue.Empty:
                break
            if isinstance(item, _Drain):
                self._events.drained.emit(item.token)

    def _take(self, timeout: float) -> list | None:
        """Что распознавать следующим: метка [_Drain] или фразы — одна, а на процессоре окно из нескольких.

        Пока окно собирается, фразы лежат в очереди: «Стоп», перезапуск и подсчёт оставшихся видят их все.
        """
        queued = self._phrases
        with queued.not_empty:
            if not queued.queue:
                queued.not_empty.wait(timeout)
            count = self._window(queued.queue)
            if not count:
                if queued.queue:
                    queued.not_empty.wait(timeout)
                return None
            items = [queued.queue.popleft() for _ in range(count)]
            self._recognizing = 0 if isinstance(items[0], _Drain) else count
        return items

    def _window(self, items: deque) -> int:
        """Сколько фраз из начала очереди распознать одним проходом; 0 — окно ещё собирается."""
        if not items:
            return 0
        if isinstance(items[0], _Drain) or self.rung is None or not self.rung.joins:
            return 1
        count, seconds = 0, 0.0
        for item in items:
            if isinstance(item, _Drain):  # этих фраз ждут — дальше не собираем
                return count
            length = len(item[0]) / 16000 + (JOIN_GAP_S if count else 0)
            if count and seconds + length > WINDOW_S:
                return count
            count, seconds = count + 1, seconds + length
        # Если отвечать на вопросы можно, ждать соседей нельзя: склеиваем только то, что уже накопилось
        ready = (seconds >= WINDOW_ENOUGH_S or not self.answers_blocked()
                 or time.monotonic() - items[0][1] >= WINDOW_WAIT_S)
        return count if ready else 0

    def _recognize(self) -> None:
        while not self._stop.is_set():
            items = self._take(timeout=0.5)
            if items is None:
                continue
            if isinstance(items[0], _Drain):
                self._events.drained.emit(items[0].token)
                continue
            started = time.monotonic()
            names = user_names(self._cfg)
            try:
                results = self._transcribe([audio for audio, _ in items], self._hotwords())
                log.info("Распознано: фраз %d, %.1f c звука за %.2f c", len(items),
                         sum(len(audio) for audio, _ in items) / 16000, time.monotonic() - started)
                for (audio, ended_at), (text, quality) in zip(items, results):
                    if text:
                        self._heard(text, quality, len(audio) / 16000, ended_at, names)
                    if isinstance(ended_at, Ended):
                        self._events.live.emit(ended_at.serial, "", "")
                    self._recognizing -= 1
            finally:
                self._recognizing = 0
            self._check_backlog()

    def _hotwords(self) -> str:
        names = user_names(self._cfg)
        terms = self._cfg["whisper"]["terms"] if self.asr_model == models.TINY else ""
        return ", ".join([*names, *(term for term in re.split(r"[,;\n]+", terms) if term.strip())])

    def _transcribe(self, phrases: list, hotwords: str) -> list[tuple[str, tuple | None]]:
        """[(текст, уверенность)] по порядку фраз. Если модель отказала посреди урока (кончилась видеопамять, сбросился
        драйвер), переходит на следующую по плану и распознаёт те же фразы заново — они не теряются."""
        for attempt in itertools.count():
            transcriber = self._transcriber
            try:
                if len(phrases) > 1 and not attempt:
                    return transcriber.transcribe_joined(phrases, hotwords)
                return [(transcriber.transcribe(audio, hotwords=hotwords), transcriber.quality) for audio in phrases]
            except Exception:
                log.exception("Ошибка распознавания (%s)", self.rung)
            if not attempt:
                continue  # разовый сбой — ещё раз, по одной фразе
            if self.asr_device != "cuda" or self._stop.is_set():
                break
            self._transcriber = transcriber = None  # освободить видеопамять до загрузки следующей
            self._status(msg("status.next_model"), "busy")
            if (loaded := self._load_next()) is None:
                break
            self._transcriber = loaded
            self.refresh_status()
        if self._transcriber is None:  # распознавать больше нечем; слайды и отметки записываются дальше
            self.rung = None
            self._stop_listening()
        return [("", None)] * len(phrases)

    def _stop_listening(self) -> None:
        if self._stop.is_set():
            return
        self._status(*self._idle_status())
        self._stop.set()

    def _heard(self, text: str, quality: tuple | None, seconds: float, ended_at: float, names: list[str]) -> None:
        log.info("Фраза (%.1f c): %s", seconds, text)
        lines = self._remember(text)
        phrase_id = self._log_phrase(text)
        self._events.transcript.emit(text)
        # ended_at — когда сегментатор дослушал паузу после фразы; сама речь кончилась на паузу раньше
        spoken_end = float(ended_at) - getattr(ended_at, "quiet", self._cfg["audio"]["min_silence_ms"] / 1000)
        self._events.phrase.emit(text, spoken_end - seconds, spoken_end, quality)
        if (self._cfg["detector"]["auto_answer"] and not self.lecture_quiet and not self.answers_blocked()
                and self._is_candidate(text, names) and not self._stop.is_set()):
            try:
                self._workers.submit(self._on_candidate, lines, ended_at, phrase_id, self._recent[-1][0])
            except RuntimeError:  # конвейер остановили, пока распознавалась фраза (выход или перезапуск)
                pass

    def backlog(self) -> float:
        """На сколько секунд распознавание отстало от речи: сколько уже ждёт самая давняя фраза в очереди."""
        with self._phrases.mutex:
            first = next((item for item in self._phrases.queue if not isinstance(item, _Drain)), None)
        return max(0.0, time.monotonic() - first[1]) if first is not None else 0.0

    def _check_backlog(self) -> None:
        behind = self.backlog()
        if self.recording and behind > BACKLOG_WARN_S:
            if not self._behind and self._setup is not None and self.rung is not None:
                self._setup.add_struggled(self.rung)  # при следующем подборе — ступенью ниже
            self._behind = True
            self._status(msg("status.behind", minutes=max(1, round(behind / 60))), "busy")
        elif self._behind and behind < BACKLOG_WARN_S / 3:
            self._behind = False
            self.refresh_status()

    def _is_candidate(self, text: str, names: list[str]) -> bool:
        """Похоже на вопрос — или к пользователю обратились по имени (в этой фразе или чуть раньше)."""
        now = time.monotonic()
        if mentions_name(text, name_stems(names)):
            log.info("Обращение по имени")
            if self._cfg["detector"]["use_llm_check"]:  # без проверки моделью окно ложных ответов было бы велико
                self._addressed_until = now + ADDRESSED_S
            return True
        return self._sounds_like_question(text)

    def _sounds_like_question(self, text: str) -> bool:
        # «Питання номер три» — не вопрос по форме, но в банке ответов на него есть готовый ответ
        return (looks_like_question(text) or time.monotonic() < self._addressed_until
                or self._bank_hit(text) is not None)

    # ---------- слова на лету ----------

    def _begin_live(self):
        """Начало фразы → tinyasr.LivePhrase; None — нынешняя модель так не умеет."""
        transcriber = self._transcriber
        return transcriber.live(self._hotwords(), low_cpu=self._threads < 4) if hasattr(transcriber, "live") else None

    def _live_heard(self, serial: int, phrase, ended: bool) -> None:
        text = phrase.text
        self._live_text = (serial, text)
        if self._stop.is_set() or self._paused.is_set():
            return
        # Точку в конце начатого предложения модель ставит всегда — пока его не договорили, она только сбивает
        self._events.live.emit(serial, phrase.sure, f"{phrase.maybe} {phrase.tail}".strip().removesuffix("."))
        if (not self._cfg["detector"]["auto_answer"] or self.lecture_quiet or self.answers_blocked()
                or not (ended or text.endswith("?")) or len(text.split()) < LIVE_MIN_WORDS):
            return
        if not (self._sounds_like_question(text) or mentions_name(text, name_stems(user_names(self._cfg)))):
            return
        if ended and self._live is not None:
            self._live.cut(serial)
        if self._cfg["detector"]["use_llm_check"] and self._bank_hit(text) is None:
            self._check_ahead(serial, text)

    def _check_ahead(self, serial: int, text: str) -> None:
        """Проверяет вопрос по живым словам: к концу паузы ответ «это вопрос» уже в пути."""
        with self._ahead_lock:
            number, count, check = self._ahead or (0, 0, None)
            if number != serial:
                count = 0
            elif count >= LIVE_CHECKS or _likeness(check.text, text) >= LIVE_SAME:
                return
            if check is not None:
                check.close()
            self._ahead = None
            try:
                client = self._get_ai(self._choose_provider(None)[0])
            except LimitReached:
                return
            if client is not None:
                self._ahead = (serial, count + 1, self._start_check([*self._recent_lines(CHECK_MEMORY_S), text], client))

    def _take_ahead(self, ended_at: float, heard: str) -> Check | None:
        """Проверка, начатая по живым словам этой фразы, — если окончательный текст тот же."""
        with self._ahead_lock:
            number, _count, check = self._ahead or (0, 0, None)
            if check is None or number > getattr(ended_at, "serial", 0):
                return None  # речь уже о следующей фразе
            self._ahead = None
        if number == getattr(ended_at, "serial", 0) and _likeness(check.text, heard) >= LIVE_SAME:
            log.info("Вопрос проверяется заранее — по словам на лету")
            return check
        check.close()
        return None

    def _start_check(self, lines: list[str], client) -> Check:
        heard = lines[-1]
        shot = self._shots.submit(self._grab_share)  # снимок делается, пока модель проверяет вопрос
        early = None
        mode = self._cfg["detector"]["early_answer"]
        if mode == "always" or (mode == "gemini" and client.provider == "gemini"):
            # Ответ готовится, пока идёт проверка: если это вопрос, первые слова уже в пути. Какая модель Claude нужна в
            # режиме «авто», скажет только проверка — пока берём по виду вопроса
            answering = client.for_level(guess_level(heard)) if getattr(client, "auto", False) else client
            told = self._recent_lines(self._memory_s(client.provider))
            early = EarlyAnswer(answering, self._build_request(
                heard, told if heard in told else [*told, heard], heard, self._given_answers()), shot)
        recent, seen = self._recent_questions()
        return Check(heard, self._check_transcript(lines, recent), recent, seen, self._checker(client), shot, early)

    def _load_transcriber(self) -> Transcriber | None:
        """Модель из настроек, а если она не запускается на этом ПК — следующая подходящая (autosetup.load_plan)."""
        hw = hardware.detect()
        self._threads = hardware.threads(hw)
        wanted = autosetup.Rung.of(self._cfg)
        self._plan = autosetup.load_plan(wanted, hw, self._setup.rung if self._setup is not None else None,
                                         self._cfg["language"]["speech"])
        if not self._plan:
            self._status(msg("status.no_speech"), "error")
        return self._load_next()

    @property
    def loading(self) -> bool:
        """Модель скачивается или загружается."""
        since = self._loading_since
        return since is not None and time.monotonic() - since < LOADING_LIMIT_S

    def _load_next(self) -> Transcriber | None:
        self._loading_since = time.monotonic()
        try:
            return self._load_first_working()
        finally:
            self._loading_since = None

    def _load_first_working(self) -> Transcriber | None:
        error = None
        while self._plan and not self._stop.is_set():
            self.rung = rung = self._plan.pop(0)
            try:
                if not models.ensure_in_background(rung.model, self._show_download, self._stop.is_set):
                    return None
                if rung.model == models.TINY:
                    from .tinyasr import TinyTranscriber

                    return TinyTranscriber(models.ensure(rung.model), self._cfg["language"]["speech"], rung.beam_size,
                                           self._threads)
                return Transcriber(models.ensure(rung.model), rung.device, rung.compute_type,
                                   self._cfg["language"]["speech"], rung.beam_size, cpu_threads=self._threads)
            except Exception as e:
                log.exception("Модель не запустилась: %s", rung)
                error = e
                if rung.device == "cuda" and autosetup.cuda_broken(e):
                    self._plan = [r for r in self._plan if r.device != "cuda"]
                if rung.device == "cuda" and self._plan and self._plan[0].joins:
                    self._status(msg("status.cpu_fallback"), "busy")
        if error is not None:
            self._status(msg("status.whisper_failed", error=error), "error")
        return None

    def _show_download(self, done: float, total: float) -> None:
        self._status(msg("status.downloading", percent=int(done / total * 100) if total else 0, total=f"{total:.0f}"),
                     "busy")

    def _run_audio(self) -> None:
        a = self._cfg["audio"]
        try:
            capture = LoopbackCapture(a["device"])
            segmenter = PhraseSegmenter(
                SileroVAD(), a["vad_threshold"], a["min_silence_ms"], a["min_speech_ms"], a["max_phrase_s"]
            )
            capture.start()
        except Exception as e:
            log.exception("Не удалось начать захват звука")
            self._status(msg("status.no_audio", error=e), "error")
            return
        self._listening = True
        self.refresh_status()
        live = self._live = LiveSpeech(self._begin_live, self._live_heard) \
            if hasattr(self._transcriber, "live") and self._cfg["whisper"]["live"] else None
        dropped = 0
        try:
            while not self._stop.is_set():
                chunk = capture.read(timeout=0.1)
                flushes = self._flush_due()
                if self._paused.is_set():
                    if live is not None and segmenter.frames:
                        self._events.live.emit(segmenter.serial, "", "")
                    segmenter.reset()
                    for token in flushes:
                        self._phrases.put(_Drain(token))
                    continue
                phrases = segmenter.feed(chunk) if chunk is not None else [segmenter.flush_if_idle()]
                self._last_onset = segmenter.last_onset
                quiet = a["min_silence_ms"] / 1000
                if live is not None:
                    if live.follow(segmenter, idle=chunk is None):
                        quiet = segmenter.quiet_s
                        phrases.append(segmenter.cut())
                    if segmenter.dropped != dropped:
                        dropped = segmenter.dropped
                        self._events.live.emit(dropped, "", "")
                for phrase in phrases:
                    if phrase is not None:
                        now = time.monotonic()
                        self._phrases.put((phrase, Ended(now, quiet, segmenter.finished) if live is not None else now))
                if flushes:
                    if (phrase := segmenter.flush()) is not None:
                        # Паузы после фразы не было, а время речи считается от её конца — как будто пауза прошла
                        self._phrases.put((phrase, time.monotonic() + a["min_silence_ms"] / 1000))
                    for token in flushes:
                        self._phrases.put(_Drain(token))
        finally:
            if live is not None:
                live.stop()
                self._events.live.emit(segmenter.serial, "", "")
            # Перезапуск посреди фразы: начало распознает преемник
            if self._successor is not None and not self._paused.is_set() and (phrase := segmenter.flush()) is not None:
                self._phrases.put((phrase, time.monotonic() + a["min_silence_ms"] / 1000))
            for token in self._flush_due(everything=True):
                self._phrases.put(_Drain(token))
            capture.close()

    # ---------- вопросы и ответы ----------

    def _on_candidate(self, lines: list[str], ended_at: float, phrase_id: int | None,
                      heard_at: float | None = None) -> None:
        heard = lines[-1]
        if (hit := self._bank_hit(heard)) is not None:
            # Вопрос из банка ответов («питання 3» или сам вопрос): готовый ответ — сразу, без проверки и модели
            if time.monotonic() - self._bank_shown.get(hit.item.number, -REPEAT_WINDOW_S) < REPEAT_WINDOW_S:
                log.info("Вопрос %d из банка ответов только что показан — пропускаю", hit.item.number)
                self._log_event(status="repeat", kind="auto", heard=heard, question=hit.item.question,
                                context=lines, phrase_id=phrase_id)
                return
            self._remember_question(hit.item.question)
            if heard_at is not None:
                self._answered.add(heard_at)
            self._answer_from_bank(hit, ended_at, kind="auto", heard=heard, lines=lines, phrase_id=phrase_id)
            return
        shot = None
        question = heard
        check_ms = None
        record = {"kind": "auto", "heard": heard, "context": lines, "phrase_id": phrase_id}
        early = None
        if self._cfg["detector"]["use_llm_check"]:
            try:
                name, _ = self._choose_provider(None)
            except LimitReached as e:
                self._log_event(status="error", error=str(e), **record)
                return
            client = self._get_ai(name)
            if client is None:
                self._log_event(status="error", error=self._ai_error, **record)
                return
            check = self._take_ahead(ended_at, heard) or self._start_check(lines, client)
            early, checker, shot = check.early, check.checker, check.shot
            recent, seen, transcript = check.recent, check.seen, check.transcript
            try:
                question = check.result()
            except Exception as e:
                if early is not None:
                    early.close()
                log.exception("Ошибка проверки вопроса")
                self._status(self._ai_error_text(e), "error")
                self._log_event(status="error", error=str(e), model=checker.check_model, **record)
                return
            check_ms = check.ms
            log.info("Проверка вопроса за %.2f c → %s", check_ms / 1000, question or "не вопрос")
            self._note_subject(question)
            if isinstance(question, Unfinished):
                # Вопрос оборвался на паузе или это вступление к нему: ждём следующую фразу и проверяем вместе с ней
                if early is not None:
                    early.close()
                    early = None
                question = None
                if after := self._next_phrases(heard_at, UNFINISHED_WAIT_S, ended_at):
                    lines = [*lines[:-1], " ".join([heard, *after])]  # и сверка с повторами ниже — по целому вопросу
                    try:
                        question = checker.check_question(self._check_transcript(lines, recent))
                    except Exception:
                        log.exception("Ошибка проверки продолженного вопроса")
                    log.info("Вопрос с продолжением → %s", question or "не вопрос")
                    if isinstance(question, Unfinished):
                        question = None
            elif question and not isinstance(question, Aside) and (after := self._continuation(ended_at, heard_at)):
                # Говорящий не стал ждать ответа: возможно, это риторический вопрос — перепроверяем с продолжением
                log.info("После вопроса говорящий продолжил: %s", " / ".join(after))
                # По словам на лету перепроверка короткая — начатый ответ ещё пригодится, если вопрос настоящий
                if early is not None and not isinstance(ended_at, Ended):
                    early.close()
                    early = None
                try:
                    question = checker.check_question(transcript + "".join(f"\n+++ {line}" for line in after))
                except Exception:
                    log.exception("Ошибка перепроверки вопроса")
                if isinstance(question, Unfinished):
                    question = None
                log.info("Перепроверка с продолжением → %s", question or "риторический, не отвечаю")
            if isinstance(question, Aside):
                if early is not None:
                    early.close()
                log.info("Организационный вопрос — сам не отвечаю")
                self._log_event(status="organizational", question=question, check_ms=check_ms, model=checker.check_model,
                                **record)
                return
            if not question:
                if early is not None:
                    early.close()
                self._log_event(status="not_question", check_ms=check_ms, model=checker.check_model, **record)
                return
            if isinstance(question, Repeat) and not recent:  # недавних вопросов нет — повторять нечего, модель ошиблась
                question = Question.of(question, question.level, question.subject)
            if not isinstance(question, Repeat) and (newer := self._recent_questions(after=seen)[0]):
                # Пока шла проверка, подтвердился другой вопрос (преподаватель повторил его почти сразу) —
                # сверяем с ним по смыслу
                try:
                    again = checker.check_question(self._check_transcript(lines, newer))
                except Exception:
                    log.exception("Ошибка сверки с только что заданным вопросом")
                else:
                    question = Repeat(question) if isinstance(again, Repeat) or not again else question
        if isinstance(question, Repeat) or not self._claim_question(question):
            if early is not None:
                early.close()
            log.info("Повтор недавнего вопроса — пропускаю")
            self._log_event(status="repeat", question=question, check_ms=check_ms, **record)
            return
        if heard_at is not None:
            self._answered.add(heard_at)
        if (early is not None and getattr(client, "auto", False)
                and LEVELS.get(getattr(question, "level", ""), 0) > LEVELS[guess_level(heard)]):
            early.close()  # вопрос оказался сложнее, чем выглядел: ответит модель посильнее
            early = None
        self._addressed_until = 0.0  # на обращение ответили — дальше снова ждём вопросительных слов
        # Без раннего ответа контекст берём свежий: пока шла проверка, могло прийти продолжение вопроса.
        self._answer(question, ended_at, kind="auto", heard=heard, check_ms=check_ms, phrase_id=phrase_id,
                     screenshot=shot.result() if shot is not None else self._grab_share(), grab=False, early=early, level=getattr(question, "level", ""))

    def _continuation(self, ended_at: float, heard_at: float | None) -> list[str]:
        """Что сказали сразу после фразы-вопроса. Пусто — после вопроса была пауза (ждут ответа)."""
        wait = self._cfg["detector"]["rhetorical_wait_ms"] / 1000
        if not wait or heard_at is None:
            return []
        # Фразу-вопрос закрыли раньше обычной паузы — и ждём от конца речи, а не от конца паузы
        deadline = ended_at + wait - (ended_at.quiet if isinstance(ended_at, Ended) else 0)
        while self._last_onset <= ended_at and (left := deadline - time.monotonic()) > 0:
            time.sleep(min(left, 0.05))
        if self._last_onset <= ended_at:
            return []
        if isinstance(ended_at, Ended) and (words := self._next_words(ended_at.serial, heard_at)):
            return words
        return self._next_phrases(heard_at, CONTINUATION_TIMEOUT_S) or ["(говорящий продолжает говорить без паузы)"]

    def _next_words(self, serial: int, heard_at: float) -> list[str]:
        """Начало следующей фразы — по словам на лету, не дожидаясь, пока её договорят."""
        deadline = time.monotonic() + CONTINUATION_WORDS_S
        while time.monotonic() < deadline and not self._stop.is_set():
            with self._recent_lock:
                after = [text for moment, text in self._recent if moment > heard_at]
            number, text = self._live_text
            if after:
                return after
            if number > serial and len(text.split()) >= CONTINUATION_WORDS:
                return [text]
            time.sleep(0.05)
        return []

    def _next_phrases(self, heard_at: float | None, timeout: float, ended_at: float | None = None) -> list[str]:
        """Фразы, сказанные после этой; если их ещё нет — ждёт первую. ended_at — когда кончилась эта: если после неё уже
        заговорили снова, ждём, пока новая фраза договорится и распознается."""
        deadline = time.monotonic() + timeout
        speaking = False
        while heard_at is not None and not self._stop.is_set():
            with self._recent_lock:
                after = [text for moment, text in self._recent if moment > heard_at]
            if not speaking and ended_at is not None and self._last_onset > ended_at:
                speaking = True
                deadline += self._cfg["audio"]["max_phrase_s"]
            if after or time.monotonic() >= deadline:
                return after
            time.sleep(0.1)
        return []

    def _note_subject(self, question) -> None:
        """Несколько вопросов подряд — о другом предмете, чем выбран: материалы берутся не те, предлагаем сменить."""
        name = getattr(question, "subject", "")
        if not name or isinstance(question, Aside):
            return
        self._subject_votes.append(name)
        preset = next((p for p in visible_presets(self._cfg) if p["name"] == name), None)
        if preset is not None and preset["id"] != self._cfg["presets"]["active"] \
                and len(self._subject_votes) == SUBJECT_VOTES and set(self._subject_votes) == {name}:
            self._subject_votes.clear()
            self._events.subject_hint.emit(preset["id"])

    def _recent_questions(self, after: int = 0) -> tuple[list[str], int]:
        """Недавние вопросы (с номером больше after) и номер последнего — для сверки с повторами."""
        horizon = time.monotonic() - RECENT_QUESTIONS_S
        with self._questions_lock:
            questions = [text for seq, moment, text in self._questions if seq > after and moment >= horizon]
            return questions, self._questions_seq

    def _remember_question(self, question: str) -> None:
        with self._questions_lock:
            self._add_question(question)

    def _add_question(self, question: str) -> None:
        self._questions_seq += 1
        self._questions.append((self._questions_seq, time.monotonic(), str(question)))

    @staticmethod
    def _check_transcript(lines: list[str], recent: list[str]) -> str:
        transcript = "\n".join([f"— {line}" for line in lines[:-1]] + [f">>> {lines[-1]}"])
        if not recent:
            return transcript
        return "Недавно уже ответили на вопросы:\n" + "\n".join(f"* {q}" for q in recent) + "\n\n" + transcript

    def _claim_question(self, question: str) -> bool:
        """Запоминает вопрос как отвечаемый; False — на такой же (по сходству текста) только что начали отвечать.
        Одним действием: две половины одного вопроса проверяются в разных потоках и заканчивают почти разом."""
        now = time.monotonic()
        with self._questions_lock:
            if any(now - moment < REPEAT_WINDOW_S
                   and SequenceMatcher(None, text.lower(), question.lower()).ratio() >= REPEAT_SIMILARITY
                   for _, moment, text in self._questions):
                return False
            self._add_question(question)
            return True

    def _answer(
        self,
        question: str | None,
        ended_at: float | None = None,
        *,
        kind: str,
        heard: str = "",
        context: list[str] | None = None,
        check_ms: int | None = None,
        phrase_id: int | None = None,
        screenshot: bytes | None = None,
        grab: bool = True,
        early: EarlyAnswer | None = None,
        service: str | None = None,
        typed: bool = False,
        level: str = "",
        picked: bool = False,
    ) -> None:
        question = str(question) if question else question
        lines = context if context is not None else self._recent_lines(CHECK_MEMORY_S)
        # Банк ответов: на вопрос из заранее загруженного списка ответ уже готов. Кнопка «другая модель» (service)
        # — это просьба спросить модель, банк тогда не смотрим.
        texts = (question or (lines[-1] if lines else ""), "" if picked else heard)  # выбрали предложение, а не всю фразу
        if service is None and (hit := self._bank_hit(*texts, bare_numbers=typed)) is not None:
            if early is not None:
                early.close()
            self._answer_from_bank(hit, ended_at, kind=kind, heard=heard, lines=lines, check_ms=check_ms,
                                   phrase_id=phrase_id)
            return
        record = {"kind": kind, "heard": heard, "question": question or "", "context": lines,
                  "check_ms": check_ms, "phrase_id": phrase_id}
        try:
            name, note = self._choose_provider(service)
        except LimitReached as e:
            name, note, client = None, "", None
            self._ai_error = str(e)
            self._status(self._ai_error_text(e, "claude"), "error")
        else:
            client = self._get_ai(name)
        if client is not None and early is not None and early.provider != client.provider:
            early.close()  # ранний ответ готовила другая модель (например, сменили сервис посреди проверки)
            early = None
        if client is None:
            if early is not None:
                early.close()
            self._log_event(status="error", error=self._ai_error, **record)
            return
        short = lines
        if context is None:  # в историю идут последние минуты, а модели — столько лекции, сколько ей по карману
            lines = self._recent_lines(self._memory_s(client.provider))
        answer_id = next(_answer_ids)
        cancelled = _running[answer_id] = threading.Event()

        if screenshot is None and grab:
            screenshot = self._grab_screenshot()
        if early is not None:
            client = early.client
        elif getattr(client, "auto", False):
            client = client.for_level(level or guess_level(question or heard, screenshot is not None))
        # short — ход занятия для Claude, если переспросят у него: не длиннее, чем он видит сам
        self._asked[answer_id] = {"question": question, "heard": heard, "lines": lines, "short": short,
                                  "screenshot": screenshot}
        while len(self._asked) > REMEMBERED_ANSWERS:
            self._asked.popitem(last=False)
        event_id = self._log_event(status="answering", model=client.answer_model, **record)
        if event_id is not None and screenshot and self._cfg["history"]["save_screenshots"]:
            try:
                self._history.save_screenshot(event_id, screenshot)
            except Exception:
                log.exception("Не удалось сохранить скриншот в историю")

        # Каждый ответ пишется в своё окно до конца — новый вопрос старый ответ не прерывает.
        model = f"{client.answer_model} · {note}" if note else client.answer_model
        self._events.question.emit(answer_id, question or msg("overlay.manual_question"), model, client.provider)
        self._status(msg("status.thinking"), "busy")
        with self._answering_lock:
            self._answering += 1
        started = time.monotonic()
        wait_ms = None
        parts: list[str] = []
        usage: Usage | None = None
        failed = False
        try:
            stream = early if early is not None else client.answer(self._build_request(
                question, lines, heard, self._given_answers() if kind != "reask" else "", picked), screenshot)
            with closing(stream):
                for chunk in stream:
                    if isinstance(chunk, Usage):  # последним приходит расход токенов
                        usage = chunk
                        continue
                    if cancelled.is_set():
                        break
                    if not chunk:  # модель думает, слов ещё нет
                        continue
                    if wait_ms is None:
                        wait_ms = _ms_since(ended_at if ended_at is not None else started)
                        if ended_at is not None:
                            log.info("Первые слова ответа через %.2f c после конца фразы", wait_ms / 1000)
                    parts.append(chunk)
                    self._events.answer_chunk.emit(answer_id, chunk)
        except Exception as e:
            failed = True
            log.exception("Ошибка ответа модели")
            self._status(self._ai_error_text(e, name), "error")
            self._events.answer_failed.emit(answer_id, self._ai_error_text(e, name))
            self._log_update(event_id, status="error", error=str(e), answer="".join(parts), answer_ms=_ms_since(started))
        else:
            if not cancelled.is_set() and question:
                gist = next((line.strip() for line in "".join(parts).splitlines() if line.strip()), "")
                self._given.append((time.monotonic(), question, gist[:300]))
            self._events.answer_done.emit(answer_id, self._usage_text(usage))
            self._log_update(event_id, status="stopped" if cancelled.is_set() else "answered", answer="".join(parts),
                             wait_ms=wait_ms, answer_ms=_ms_since(started))
        finally:
            _running.pop(answer_id, None)
            with self._answering_lock:
                self._answering -= 1
                still_answering = self._answering
        if not failed and not still_answering:
            self.refresh_status()

    def _bank_hit(self, *texts: str, bare_numbers: bool = False) -> answer_bank.BankHit | None:
        """Вопрос из банка ответов активного пресета, о котором говорит первый подходящий из текстов.

        bare_numbers — для набранного вручную: одно число («3») тоже номер вопроса. В речи так не считаем.
        """
        try:
            bank = answer_bank.active_bank(self._cfg)
            return next((hit for text in texts
                         if text and (hit := answer_bank.match(bank, text, bare_numbers=bare_numbers))), None)
        except Exception:
            log.exception("Ошибка поиска в банке ответов")
            return None

    def _answer_from_bank(self, hit: answer_bank.BankHit, ended_at: float | None = None, *, kind: str,
                          heard: str, lines: list[str], check_ms: int | None = None,
                          phrase_id: int | None = None) -> None:
        """Показывает готовый ответ из банка: одно окно, весь текст сразу, без запроса к модели."""
        item = hit.item
        log.info("Ответ из банка: вопрос %d (найден по %s%s)", item.number,
                 "номеру" if hit.by == "number" else "тексту", f", сходство {hit.score}" if hit.by == "text" else "")
        answer_id = next(_answer_ids)
        # Переспросить у модели из окна ответа можно и здесь — если готовый ответ не подошёл
        self._asked[answer_id] = {"question": item.question, "heard": heard, "lines": lines, "short": lines,
                                  "screenshot": None}
        while len(self._asked) > REMEMBERED_ANSWERS:
            self._asked.popitem(last=False)
        event_id = self._log_event(status="answering", model=msg("bank.model"), kind=kind, heard=heard,
                                   question=item.question, context=lines, check_ms=check_ms, phrase_id=phrase_id)
        # Сервис «ответившего» — другой, чем выбранный: тогда кнопка в окне предложит спросить выбранную модель
        self._events.question.emit(answer_id, item.question, msg("bank.model"), other_provider(provider(self._cfg)))
        self._events.answer_chunk.emit(answer_id, item.answer)
        self._events.answer_done.emit(answer_id, msg("bank.usage", number=item.number))
        self._bank_shown[item.number] = time.monotonic()
        self._log_update(event_id, status="answered", answer=item.answer,
                         wait_ms=_ms_since(ended_at) if ended_at is not None else 0, answer_ms=0)

    def _grab_screenshot(self) -> bytes | None:
        shot_cfg = self._cfg["screenshot"]
        if not shot_cfg["enabled"]:
            return None
        try:
            return grab_screen(shot_cfg["monitor"], shot_cfg["max_side"], shot_cfg["jpeg_quality"])
        except Exception:
            log.exception("Скриншот не удался — спрашиваю без него")
            return None

    def _grab_share(self) -> bytes | None:
        """К автоответу — только то, что сейчас показывают в Teams. Ничего не показывают — без снимка."""
        shot_cfg = self._cfg["screenshot"]
        if not shot_cfg["enabled"]:
            return None
        try:
            shot = lecture.grab_now(self._cfg)
            return to_jpeg(shot.image, shot_cfg["max_side"], shot_cfg["jpeg_quality"]) if shot is not None else None
        except Exception:
            log.exception("Снимок демонстрации не удался — спрашиваю без него")
            return None

    def _given_answers(self) -> str:
        """Что программа недавно отвечала — чтобы не противоречить себе и исправиться, если вопрос задают снова."""
        horizon = time.monotonic() - GIVEN_ANSWERS_S
        given = [f"* {question} — {gist}" for moment, question, gist in list(self._given) if moment >= horizon]
        return ("Недавние ответы программы (могли быть неточными: если вопрос задают снова, проверь заново):\n"
                + "\n".join(given) + "\n\n") if given else ""

    def _memory_s(self, name: str) -> float:
        """Сколько последней речи отправлять этой модели вместе с вопросом."""
        wanted = self._cfg["detector"]["memory_minutes"] * 60
        return min(wanted, CLAUDE_MEMORY_S) if name == "claude" else wanted

    def _build_request(self, question: str | None, lines: list[str], heard: str = "", given: str = "",
                       picked: bool = False) -> Request:
        at = next((i for i in range(len(lines) - 1, -1, -1) if lines[i] == heard), None) if heard else None
        transcript = "\n".join(f"{'>>>' if i == at else '—'} {line}" for i, line in enumerate(lines)) \
            or "(пока ничего не распознано)"
        if question:
            task = f"{QUESTION_MARK} {question}"
            if picked:
                task = ("Пользователь сам выбрал эту реплику: ответь именно на неё. Если это не вопрос по форме — пойми по "
                        "ходу занятия, что от слушателей хотят, или поясни, о чём в ней речь.\n" + task)
        else:
            task = (
                "Явный вопрос не выделен. Ответь на последний вопрос из разговора, "
                "а если его нет — помоги с тем, что видно на скриншоте."
            )
        end = len(lines) if at is None else at + 1
        nearby = "\n".join(lines[max(0, end - 3):end])  # пара реплик перед вопросом: в нём самом может быть одно «це»
        return Request.of(f"Расшифровка последних реплик:\n{transcript}\n\n{given}{task}",
                          "\n".join([nearby, *[question or ""] * 3]))

    def _ai_error_text(self, error: Exception | str, name: str | None = None) -> str:
        return msg("status.ai_error", name=PROVIDER_NAMES[name or provider(self._cfg)], error=error)

    def _usage_text(self, usage: Usage | None) -> str:
        if usage is None:
            return ""
        text = msg("answer.tokens", input=format_tokens(usage.total_input), output=format_tokens(usage.output))
        if (cost := usage.cost) is not None:
            text += f" ≈ {format_cost(cost)}"
        return text

    def _record_usage(self, usage: Usage) -> None:
        self._usage.add(usage)
        log.info("%s: ввод %d (из кэша %d, в кэш %d), вывод %d токенов%s", usage.model, usage.total_input,
                 usage.cache_read, usage.cache_write, usage.output,
                 f", ≈ {format_cost(usage.cost)}" if usage.cost is not None else "")

    def _checker(self, client):
        """Кто проверяет «это вопрос?»: по умолчанию бесплатный и более быстрый Gemini, даже когда отвечает Claude."""
        if (self._cfg["detector"]["check_by"] == "gemini" and client.provider != "gemini"
                and resolve_api_key(self._cfg, "gemini")):
            try:
                return self._client("gemini")
            except Exception as e:
                log.info("Gemini для проверки недоступен: %s", e)
        return client

    def _choose_provider(self, requested: str | None) -> tuple[str, str]:
        """Какая модель отвечает и почему не та, что выбрана (пустая строка — та). Учитывает дневной лимит Claude."""
        name = requested or provider(self._cfg)
        limit = self._cfg["claude"]["daily_limit"]
        if name != "claude" or not limit or self._usage.today("claude") < limit:
            return name, ""
        spent = format_cost(self._usage.today("claude"))
        if requested is None and resolve_api_key(self._cfg, "gemini"):
            log.info("Дневной лимит Claude исчерпан (%s) — отвечает Gemini", spent)
            return "gemini", msg("answer.limit_fallback", spent=spent)
        raise LimitReached(msg("error.limit", spent=spent, limit=format_cost(limit)))

    def _warm_up_ai(self) -> None:
        """Создаёт клиент заранее и прогревает соединение и кэш, чтобы не тратить на это время, когда прозвучит вопрос."""
        name = provider(self._cfg)
        try:
            client = self._client(name)
        except Exception as e:  # например, ещё нет ключа: об этом скажем при первом вопросе
            log.info("Модель ИИ пока не готова: %s", e)
            return
        self._checker(client)  # создаём заранее и клиент для проверки вопросов
        if name == "claude" and self._choose_provider(None)[0] != "claude":
            return  # лимит на сегодня исчерпан — не тратим деньги на прогрев
        try:
            client.warm_up()
        except Exception as e:
            log.info("Не удалось прогреть %s: %s", client.label, e)

    def _client(self, name: str):
        with self._clients_lock:
            if name not in self._clients:
                self._clients[name] = make_client(self._cfg, name, self._record_usage)
            return self._clients[name]

    def _get_ai(self, name: str | None = None):
        name = name or provider(self._cfg)
        try:
            return self._client(name)
        except Exception as e:
            log.error("Модель ИИ: %s", e)
            self._ai_error = str(e)
            self._status(self._ai_error_text(e, name), "error")
            return None

    # ---------- история (запись) ----------

    def _log_phrase(self, text: str) -> int | None:
        if not self._cfg["history"]["enabled"]:
            return None
        try:
            return self._history.add_phrase(text)
        except Exception:
            log.exception("Не удалось записать фразу в историю")
            return None

    def _log_event(self, **fields) -> int | None:
        if not self._cfg["history"]["enabled"]:
            return None
        preset = active_preset(self._cfg)
        try:
            return self._history.add_event(preset=preset["name"] if preset else "", **fields)
        except Exception:
            log.exception("Не удалось записать событие в историю")
            return None

    def _log_update(self, event_id: int | None, **fields) -> None:
        if event_id is None:
            return
        try:
            self._history.update_event(event_id, **fields)
        except Exception:
            log.exception("Не удалось обновить событие в истории")

    # ---------- контекст разговора ----------

    def _remember(self, text: str) -> list[str]:
        """Добавляет фразу в память и возвращает ход занятия для проверки (последняя строка — эта фраза)."""
        now = time.monotonic()
        with self._recent_lock:
            if self._recent:  # фразы одного окна распознаются разом, а момент — ещё и номер фразы: он не повторяется
                now = max(now, self._recent[-1][0] + 1e-6)
            self._recent.append((now, text))
            while self._recent[0][0] < now - KEEP_SPEECH_S:
                self._answered.discard(self._recent.popleft()[0])
        return self._recent_lines(CHECK_MEMORY_S)

    def _speech(self, seconds: float) -> list[tuple[float, str]]:
        """Фразы за последние seconds, не дальше длинного перерыва — до него было другое занятие."""
        previous = time.monotonic()
        horizon = previous - seconds
        found = []
        with self._recent_lock:
            for moment, text in reversed(self._recent):
                if moment < horizon or previous - moment > BREAK_S:
                    break
                found.append((moment, text))
                previous = moment
        return found[::-1]

    def _recent_lines(self, seconds: float) -> list[str]:
        return [text for _, text in self._speech(seconds)]

    def _restore_speech(self) -> None:
        """Программу перезапустили посреди занятия — вспоминаем по истории, о чём шла речь."""
        if self._recent or not self._cfg["history"]["enabled"]:
            return
        try:
            phrases = self._history.recent_phrases(KEEP_SPEECH_S)
        except Exception:
            log.exception("Не удалось прочитать недавнюю речь из истории")
            return
        offset = time.time() - time.monotonic()
        moment = float("-inf")
        with self._recent_lock:
            for ts, text in phrases:
                moment = max(ts - offset, moment + 1e-6)
                self._recent.append((moment, text))

    def _status(self, text: str, kind: str) -> None:
        self._events.status.emit(text, kind)
