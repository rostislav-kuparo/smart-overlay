"""Конвейер: звук → фразы → текст → вопрос → скриншот → модель ИИ (Gemini или Claude) → сигналы для оверлея.

Потоки:
- audio  — захват звука и нарезка на фразы (Silero VAD);
- asr    — распознавание фраз на GPU, поиск кандидатов в вопросы;
- ask-*  — проверка вопроса и потоковый ответ модели (несколько штук параллельно);
- early  — ответ, который начали готовить, пока идёт проверка вопроса;
- shot-* — скриншот, пока идёт проверка вопроса.

Все фразы и все срабатывания детектора (с итогом: ответ, остановлен, «не вопрос», повтор, ошибка) пишутся в историю.
"""

import itertools
import logging
import queue
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from difflib import SequenceMatcher

from PySide6.QtCore import QObject, Signal

from . import answer_bank
from .audio import LoopbackCapture, PhraseSegmenter, SileroVAD
from .config import active_preset
from .detector import looks_like_question, mentions_name, name_stems
from .history import HistoryStore
from .i18n import msg
from .llm import PROVIDER_NAMES, Repeat, make_client, other_provider, provider, resolve_api_key, user_names
from .screenshot import grab_screen
from .transcriber import Transcriber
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
REMEMBERED_ANSWERS = 50  # столько последних вопросов можно переспросить у другой модели

# Номера ответов общие для всех конвейеров: после перезапуска (смена настроек) хвост старого ответа
# не перепутается с новым.
_answer_ids = itertools.count(1)
# Ответы, которые сейчас пишутся: номер → флаг «остановить». Тоже общие: окно могло пережить перезапуск конвейера.
_running: dict[int, threading.Event] = {}


def _ms_since(moment: float) -> int:
    return int((time.monotonic() - moment) * 1000)


def cancel_answer(answer_id: int) -> None:
    """Останавливает ответ. Поток заметит флаг на следующем куске ответа и оборвёт соединение."""
    if (cancelled := _running.get(answer_id)) is not None:
        cancelled.set()


class _Failure:
    def __init__(self, error: BaseException):
        self.error = error


class EarlyAnswer:
    """Ответ, который начали готовить, пока модель проверяет «это вопрос?». Куски копятся в очереди.

    Если проверка скажет «да», окно ответа сразу получает уже пришедшие куски; если «нет» — ответ отменяется.
    """

    _END = object()

    def __init__(self, client, request: str, screenshot: Future):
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


class Events(QObject):
    """Сигналы из рабочих потоков в GUI-поток (Qt сам ставит их в очередь главного потока)."""

    status = Signal(str, str)  # текст, вид: ok | busy | idle | error
    transcript = Signal(str)
    question = Signal(int, str, str, str)  # номер ответа, вопрос, модель, сервис — открывается новое окно ответа
    answer_chunk = Signal(int, str)
    answer_done = Signal(int, str)  # номер ответа, расход токенов и примерная цена
    answer_failed = Signal(int, str)  # номер ответа, текст ошибки
    hotkey = Signal(str)


class LimitReached(RuntimeError):
    pass


class Pipeline:
    def __init__(self, cfg: dict, events: Events, history: HistoryStore, usage: UsageStore | None = None):
        self._cfg = cfg
        self._usage = usage or UsageStore(None)
        self._events = events
        self._history = history
        self._phrases: queue.Queue = queue.Queue()
        self._recent: deque[tuple[float, str]] = deque()
        self._recent_lock = threading.Lock()
        self._workers = ThreadPoolExecutor(max_workers=ASK_WORKERS, thread_name_prefix="ask")
        self._shots = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shot")
        self._stop = threading.Event()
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
        self._bank_shown: dict[int, float] = {}  # номер вопроса из банка ответов → когда его ответ показали
        self._audio_thread: threading.Thread | None = None
        self._listening = False  # модель загружена и звук захватывается

    # ---------- управление ----------

    def start(self) -> None:
        threading.Thread(target=self._run_asr, name="asr", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self._workers.shutdown(wait=False, cancel_futures=True)
        self._shots.shutdown(wait=False, cancel_futures=True)
        if self._audio_thread is not None:
            self._audio_thread.join(timeout=2)  # даём закрыть аудиопоток до выхода интерпретатора

    def update_config(self, cfg: dict) -> None:
        """Применяет настройки, не требующие перезагрузки модели распознавания (ИИ, пресет, скриншот, детектор)."""
        changed = any(self._cfg[section] != cfg[section] for section in AI_SECTIONS)
        self._cfg = cfg
        if changed:  # а не на каждое перетаскивание окна: новый клиент — это полсекунды и новое соединение
            with self._clients_lock:
                self._clients = {}
            self._workers.submit(self._warm_up_ai)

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

    def _idle_status(self) -> tuple[str, str]:
        if self._paused.is_set():
            return msg("status.paused"), "idle"
        if not self._cfg["detector"]["auto_answer"]:
            return msg("status.listening_manual"), "ok"
        return msg("status.listening"), "ok"

    def ask_now(self) -> None:
        """Ручной запрос по горячей клавише: последний вопрос из разговора или то, что на экране."""
        self._workers.submit(self._answer, None, kind="manual")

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
                                    context=asked["lines"], screenshot=asked["screenshot"], grab=False, service=name)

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
        context = self._history.context_before(phrase, self._cfg["detector"]["context_seconds"])
        return self._workers.submit(
            self._answer, phrase["text"], kind="reask", heard=phrase["text"], context=context,
            phrase_id=phrase_id, grab=False,
        )

    # ---------- потоки ----------

    def _run_asr(self) -> None:
        self._status(msg("status.loading_model"), "busy")
        transcriber = self._load_transcriber()
        if transcriber is None or self._stop.is_set():
            return
        self._audio_thread = threading.Thread(target=self._run_audio, name="audio", daemon=True)
        self._audio_thread.start()
        self._warm_up_ai()

        while not self._stop.is_set():
            try:
                audio, ended_at = self._phrases.get(timeout=0.5)
            except queue.Empty:
                continue
            started = time.monotonic()
            names = user_names(self._cfg)
            try:
                text = transcriber.transcribe(audio, hotwords=", ".join(names))
            except Exception:
                log.exception("Ошибка распознавания")
                continue
            if not text:
                continue
            log.info("Фраза (%.1f c звука, распознано за %.2f c): %s", len(audio) / 16000, time.monotonic() - started, text)
            lines = self._remember(text)
            phrase_id = self._log_phrase(text)
            self._events.transcript.emit(text)
            if self._cfg["detector"]["auto_answer"] and self._is_candidate(text, names) and not self._stop.is_set():
                try:
                    self._workers.submit(self._on_candidate, lines, ended_at, phrase_id, self._recent[-1][0])
                except RuntimeError:  # конвейер остановили, пока распознавалась фраза (выход или перезапуск)
                    return

    def _is_candidate(self, text: str, names: list[str]) -> bool:
        """Похоже на вопрос — или к пользователю обратились по имени (в этой фразе или чуть раньше)."""
        now = time.monotonic()
        if mentions_name(text, name_stems(names)):
            log.info("Обращение по имени")
            if self._cfg["detector"]["use_llm_check"]:  # без проверки моделью окно ложных ответов было бы велико
                self._addressed_until = now + ADDRESSED_S
            return True
        # «Питання номер три» — не вопрос по форме, но в банке ответов на него есть готовый ответ
        return looks_like_question(text) or now < self._addressed_until or self._bank_hit(text) is not None

    def _load_transcriber(self) -> Transcriber | None:
        w = self._cfg["whisper"]
        language = self._cfg["language"]["speech"]
        try:
            return Transcriber(w["model"], w["device"], w["compute_type"], language, w["beam_size"])
        except Exception as e:
            log.exception("Whisper не запустился на %s", w["device"])
            if w["device"] == "cpu":
                self._status(msg("status.whisper_failed", error=e), "error")
                return None
        self._status(msg("status.cpu_fallback"), "busy")
        try:
            return Transcriber(w["model"], "cpu", "int8", language, w["beam_size"])
        except Exception as e:
            log.exception("Whisper не запустился и на CPU")
            self._status(msg("status.whisper_failed", error=e), "error")
            return None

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
        try:
            while not self._stop.is_set():
                chunk = capture.read(timeout=0.1)
                if self._paused.is_set():
                    segmenter.reset()
                    continue
                phrases = segmenter.feed(chunk) if chunk is not None else [segmenter.flush_if_idle()]
                self._last_onset = segmenter.last_onset
                for phrase in phrases:
                    if phrase is not None:
                        self._phrases.put((phrase, time.monotonic()))
        finally:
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
            self._answer_from_bank(hit, ended_at, kind="auto", heard=heard, lines=lines, phrase_id=phrase_id)
            return
        shot = self._shots.submit(self._grab_screenshot)  # снимок делается, пока модель проверяет вопрос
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
            mode = self._cfg["detector"]["early_answer"]
            if mode == "always" or (mode == "gemini" and client.provider == "gemini"):
                # Ответ готовится, пока идёт проверка: если это вопрос, первые слова уже в пути
                early = EarlyAnswer(client, self._build_request(heard, lines), shot)
            checker = self._checker(client)
            recent, seen = self._recent_questions()
            transcript = self._check_transcript(lines, recent)
            started = time.monotonic()
            try:
                question = checker.check_question(transcript)
            except Exception as e:
                if early is not None:
                    early.close()
                log.exception("Ошибка проверки вопроса")
                self._status(self._ai_error_text(e), "error")
                self._log_event(status="error", error=str(e), model=checker.check_model, **record)
                return
            check_ms = _ms_since(started)
            log.info("Проверка вопроса за %.2f c → %s", check_ms / 1000, question or "не вопрос")
            if question and (after := self._continuation(ended_at, heard_at)):
                # Говорящий не стал ждать ответа: возможно, это риторический вопрос — перепроверяем с продолжением
                log.info("После вопроса говорящий продолжил: %s", " / ".join(after))
                if early is not None:
                    early.close()
                    early = None
                try:
                    question = checker.check_question(transcript + "".join(f"\n+++ {line}" for line in after))
                except Exception:
                    log.exception("Ошибка перепроверки вопроса")
                log.info("Перепроверка с продолжением → %s", question or "риторический, не отвечаю")
            if not question:
                if early is not None:
                    early.close()
                self._log_event(status="not_question", check_ms=check_ms, model=checker.check_model, **record)
                return
            if not isinstance(question, Repeat) and (newer := self._recent_questions(after=seen)[0]):
                # Пока шла проверка, подтвердился другой вопрос (преподаватель повторил его почти сразу) —
                # сверяем с ним по смыслу
                try:
                    again = checker.check_question(self._check_transcript(lines, newer))
                except Exception:
                    log.exception("Ошибка сверки с только что заданным вопросом")
                else:
                    question = Repeat(question) if isinstance(again, Repeat) or not again else question
        if isinstance(question, Repeat) or self._is_repeat(question):
            if early is not None:
                early.close()
            log.info("Повтор недавнего вопроса — пропускаю")
            self._log_event(status="repeat", question=question, check_ms=check_ms, **record)
            return
        self._addressed_until = 0.0  # на обращение ответили — дальше снова ждём вопросительных слов
        self._remember_question(question)
        # Без раннего ответа контекст берём свежий: пока шла проверка, могло прийти продолжение вопроса.
        self._answer(question, ended_at, kind="auto", heard=heard, check_ms=check_ms, phrase_id=phrase_id,
                     screenshot=shot.result(), grab=False, early=early)

    def _continuation(self, ended_at: float, heard_at: float | None) -> list[str]:
        """Что сказали сразу после фразы-вопроса. Пусто — после вопроса была пауза (ждут ответа)."""
        wait = self._cfg["detector"]["rhetorical_wait_ms"] / 1000
        if not wait or heard_at is None:
            return []
        while self._last_onset <= ended_at and (left := ended_at + wait - time.monotonic()) > 0:
            time.sleep(min(left, 0.05))
        if self._last_onset <= ended_at:
            return []
        deadline = time.monotonic() + CONTINUATION_TIMEOUT_S
        while time.monotonic() < deadline and not self._stop.is_set():
            with self._recent_lock:
                after = [text for moment, text in self._recent if moment > heard_at]
            if after:
                return after
            time.sleep(0.1)
        return ["(говорящий продолжает говорить без паузы)"]

    def _recent_questions(self, after: int = 0) -> tuple[list[str], int]:
        """Недавние вопросы (с номером больше after) и номер последнего — для сверки с повторами."""
        horizon = time.monotonic() - RECENT_QUESTIONS_S
        with self._questions_lock:
            questions = [text for seq, moment, text in self._questions if seq > after and moment >= horizon]
            return questions, self._questions_seq

    def _remember_question(self, question: str) -> None:
        with self._questions_lock:
            self._questions_seq += 1
            self._questions.append((self._questions_seq, time.monotonic(), str(question)))

    @staticmethod
    def _check_transcript(lines: list[str], recent: list[str]) -> str:
        transcript = "\n".join([f"— {line}" for line in lines[:-1]] + [f">>> {lines[-1]}"])
        if not recent:
            return transcript
        return "Недавно уже ответили на вопросы:\n" + "\n".join(f"* {q}" for q in recent) + "\n\n" + transcript

    def _is_repeat(self, question: str) -> bool:
        """Дословный повтор недавнего вопроса — без модели, по сходству текста."""
        now = time.monotonic()
        with self._questions_lock:
            recent = [text for _, moment, text in self._questions if now - moment < REPEAT_WINDOW_S]
        return any(SequenceMatcher(None, previous.lower(), question.lower()).ratio() >= REPEAT_SIMILARITY
                   for previous in recent)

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
    ) -> None:
        lines = context if context is not None else self._recent_lines()
        # Банк ответов: на вопрос из заранее загруженного списка ответ уже готов. Кнопка «другая модель» (service)
        # — это просьба спросить модель, банк тогда не смотрим.
        texts = (question or (lines[-1] if lines else ""), heard)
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
        answer_id = next(_answer_ids)
        cancelled = _running[answer_id] = threading.Event()

        if screenshot is None and grab:
            screenshot = self._grab_screenshot()
        self._asked[answer_id] = {"question": question, "heard": heard, "lines": lines, "screenshot": screenshot}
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
            stream = early if early is not None else client.answer(self._build_request(question, lines), screenshot)
            with closing(stream):
                for chunk in stream:
                    if isinstance(chunk, Usage):  # последним приходит расход токенов
                        usage = chunk
                        continue
                    if cancelled.is_set():
                        break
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
        self._asked[answer_id] = {"question": item.question, "heard": heard, "lines": lines, "screenshot": None}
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

    def _build_request(self, question: str | None, lines: list[str]) -> str:
        transcript = "\n".join(f"— {line}" for line in lines) or "(пока ничего не распознано)"
        if question:
            task = f"Вопрос: {question}"
        else:
            task = (
                "Явный вопрос не выделен. Ответь на последний вопрос из разговора, "
                "а если его нет — помоги с тем, что видно на скриншоте."
            )
        return f"Расшифровка последних реплик:\n{transcript}\n\n{task}"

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
        """Добавляет фразу в контекст и возвращает его (последняя строка — эта фраза)."""
        with self._recent_lock:
            self._recent.append((time.monotonic(), text))
        return self._recent_lines()

    def _recent_lines(self) -> list[str]:
        horizon = time.monotonic() - self._cfg["detector"]["context_seconds"]
        with self._recent_lock:
            while self._recent and self._recent[0][0] < horizon:
                self._recent.popleft()
            return [text for _, text in self._recent]

    def _status(self, text: str, kind: str) -> None:
        self._events.status.emit(text, kind)
