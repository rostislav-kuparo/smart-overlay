"""Распознавание речи: faster-whisper (CTranslate2) на NVIDIA или процессоре, mlx-whisper на Apple Silicon."""

import logging
import os
import time
from pathlib import Path
from typing import NamedTuple

import numpy as np

from . import hallucinations
from .config import LANGUAGES
from .audio import SAMPLE_RATE

log = logging.getLogger(__name__)

# Между фразами, склеенными в одно окно, — тишина: Whisper видит границу, а слова не прилипают к чужой фразе
JOIN_GAP_S = 0.5
WINDOW_S = 25  # длина окна вместе с паузами. Whisper читает звук кусками по 30 с; запас — чтобы не начинал второй
WORD_MIN_S = 0.1  # слово, которое кончилось позже начала фразы на столько, — уже из неё
TAIL_LOST_S = 3  # слова кончились за столько секунд до конца речи — Whisper бросил окно на середине, читаем дальше

# Для замера скорости: столько токенов в секунду занимает речь лектора (медиана — 4, у быстрых — больше)
SPEECH_TOKENS_PER_S = 5

_dll_dirs_added = False


def add_cuda_dll_dirs() -> None:
    """cuBLAS из pip-пакета nvidia-cublas-cu12 лежит в site-packages/nvidia/*/bin — показываем его загрузчику DLL."""
    global _dll_dirs_added
    if _dll_dirs_added:
        return
    _dll_dirs_added = True
    try:
        import nvidia
    except ImportError:
        return
    for base in nvidia.__path__:
        for bin_dir in Path(base).glob("*/bin"):
            os.add_dll_directory(str(bin_dir))
            os.environ["PATH"] = f"{bin_dir}{os.pathsep}{os.environ['PATH']}"


class Transcriber:
    def __init__(self, model: str, device: str, compute_type: str, language: str, beam_size: int,
                 cpu_threads: int = 0):
        """model — название или папка со скачанной моделью; cpu_threads — 0: сколько решит CTranslate2 (4)."""
        add_cuda_dll_dirs()
        from faster_whisper import WhisperModel

        log.info("Загрузка Whisper %s на %s (%s)…", model, device, compute_type)
        self._model = WhisperModel(model, device=device, compute_type=compute_type,
                                   cpu_threads=cpu_threads if device == "cpu" else 0)
        self._language = None if language in ("", "auto") else language
        self._beam_size = beam_size
        self.quality: tuple[float, float] | None = None  # (avg_logprob, no_speech_prob) последней фразы
        # Прогрев: первый вызов на GPU заметно медленнее, а заодно сразу видно, что CUDA работает.
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))

    def _segments(self, audio: np.ndarray, hotwords: str = "", **options):
        segments, _ = self._model.transcribe(
            audio,
            language=self._language,
            beam_size=self._beam_size,
            vad_filter=False,
            condition_on_previous_text=False,
            without_timestamps=True,
            hotwords=hotwords or None,
            **options,
        )
        return segments

    def transcribe(self, audio: np.ndarray, hotwords: str = "") -> str:
        """hotwords — слова, которые стоит ожидать в речи (например, имя пользователя): так Whisper пишет их верно."""
        segments = list(self._segments(audio, hotwords))
        self.quality = _quality(segments)
        return hallucinations.clean(" ".join(s.text.strip() for s in segments))

    def transcribe_joined(self, phrases: list[np.ndarray], hotwords: str = "") -> list[tuple[str, tuple | None]]:
        """Несколько фраз за один проход: [(текст, уверенность)] для каждой, в том же порядке.

        Whisper тратит на любую фразу как на 30 секунд звука, поэтому на процессоре 25 секунд речи подряд стоят почти
        столько же, сколько одно «запишите». Слова раскладываются обратно по фразам по времени, когда они прозвучали.
        """
        if len(phrases) == 1:
            return [(self.transcribe(phrases[0], hotwords), self.quality)]
        gap = np.zeros(int(JOIN_GAP_S * SAMPLE_RATE), dtype=np.float32)
        parts, starts, position = [], [], 0.0
        for phrase in phrases:
            if parts:
                parts.append(gap)
                position += JOIN_GAP_S
            starts.append(position)
            parts.append(phrase)
            position += len(phrase) / SAMPLE_RATE
        segments = []
        for segment in self._segments(np.concatenate(parts), hotwords, word_timestamps=True):
            segments.append(segment)
            # Дальше идти незачем: иначе Whisper ещё раз прочитает конец окна — вдвое дольше и с выдумками на тишине
            if not segment.words or segment.words[-1].end >= position - TAIL_LOST_S:
                break
        words: list[list[str]] = [[] for _ in phrases]
        sources: list[list] = [[] for _ in phrases]
        index = 0
        for segment in segments:
            for word in segment.words or ():
                # Смотрим на конец слова: началом первого слова фразы Whisper часто считает конец предыдущего, ещё до
                # паузы. Порядок слов при этом не меняется никогда
                while index + 1 < len(phrases) and word.end >= starts[index + 1] + WORD_MIN_S:
                    index += 1
                words[index].append(word.word)
                if segment not in sources[index]:
                    sources[index].append(segment)
        return [(hallucinations.clean("".join(w).strip()), _quality(s)) for w, s in zip(words, sources)]

    def measure(self, seconds: float, joined: bool = False) -> float:
        """Сколько секунд распознаётся кусок речи такой длины.

        Вместо записи чьего-то голоса — шум, а расшифровка заставляется быть такой длины, какой она бывает у лектора:
        время зависит от числа слов, а не от их смысла. Настройки — те же, что в работе.
        """
        tokens = round(seconds * SPEECH_TOKENS_PER_S)
        noise = np.random.default_rng(1).normal(0, 0.05, int(seconds * SAMPLE_RATE)).astype(np.float32)
        end_of_text = self._model.hf_tokenizer.token_to_id("<|endoftext|>")
        started = time.perf_counter()
        # log_prob_threshold и прочие пороги выключены: на шуме Whisper переспрашивал бы себя по шесть раз
        next(iter(self._segments(noise, word_timestamps=joined, max_new_tokens=tokens, temperature=0.0,
                                 suppress_tokens=[-1, end_of_text], log_prob_threshold=None,
                                 compression_ratio_threshold=None, no_speech_threshold=None)), None)
        return time.perf_counter() - started


# Автоопределение языка: насколько ожидаем каждый, пока ничего не слышали
LIKELY_LANGUAGES = {"ru": 1.0, "uk": 1.0, "en": 0.5}
RARE_LANGUAGE = 0.05
SURE_LANGUAGE_S = 2.0


class _MlxSegment(NamedTuple):
    text: str
    avg_logprob: float
    no_speech_prob: float


class MlxTranscriber(Transcriber):
    """Видеокарта Apple. Поиска по лучу в mlx-whisper нет, а ожидаемые слова передаются подсказкой перед текстом."""

    def __init__(self, model: str, device: str, compute_type: str, language: str, beam_size: int,
                 cpu_threads: int = 0):
        """model — папка со скачанной моделью; точность, ширина поиска и потоки здесь ни на что не влияют."""
        import mlx_whisper

        log.info("Загрузка Whisper %s на видеокарте Apple…", model)
        self._mlx = mlx_whisper
        self._path = model
        self._language = None if language in ("", "auto") else language
        self.quality: tuple[float, float] | None = None
        self._habit: dict[str, float] = {}  # на каких языках говорили в последних фразах
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))  # первый вызов загружает модель

    def _segments(self, audio: np.ndarray, hotwords: str = "", **options):
        options.setdefault("condition_on_previous_text", False)
        language = self._language or self._detect(audio)
        reply = self._mlx.transcribe(audio, path_or_hf_repo=self._path, language=language, verbose=None,
                                     without_timestamps=True, initial_prompt=hotwords or None, **options)
        return [_MlxSegment(s["text"], s["avg_logprob"], s["no_speech_prob"]) for s in reply["segments"]]

    def _detect(self, audio: np.ndarray) -> str:
        """Язык фразы. По одному-двум словам Whisper принимает русский за македонский, а украинский за польский, поэтому
        выбираем только из языков программы и учитываем, на каком говорили только что."""
        import mlx.core as mx
        from mlx_whisper.audio import N_FRAMES, N_SAMPLES, log_mel_spectrogram, pad_or_trim
        from mlx_whisper.transcribe import ModelHolder

        model = ModelHolder.get_model(self._path, mx.float16)
        mel = log_mel_spectrogram(audio, n_mels=model.dims.n_mels, padding=N_SAMPLES)
        _, probs = model.detect_language(pad_or_trim(mel, N_FRAMES, axis=-2).astype(mx.float16))
        scores = {code: probs.get(code, 0.0) * (LIKELY_LANGUAGES.get(code, RARE_LANGUAGE) + self._habit.get(code, 0.0))
                  for code, _ in LANGUAGES}
        best = max(scores, key=scores.get)
        if len(audio) >= SURE_LANGUAGE_S * SAMPLE_RATE and probs.get(best, 0.0) > 0.5:  # короткой фразе не верим
            self._habit = {code: value * 0.8 for code, value in self._habit.items()}
            self._habit[best] = self._habit.get(best, 0.0) + 1.0
        return best

    def transcribe_joined(self, phrases: list[np.ndarray], hotwords: str = "") -> list[tuple[str, tuple | None]]:
        return [(self.transcribe(phrase, hotwords), self.quality) for phrase in phrases]

    def measure(self, seconds: float, joined: bool = False) -> float:
        from mlx_whisper.tokenizer import get_tokenizer

        noise = np.random.default_rng(1).normal(0, 0.05, int(seconds * SAMPLE_RATE)).astype(np.float32)
        started = time.perf_counter()
        self._segments(noise, sample_len=round(seconds * SPEECH_TOKENS_PER_S), temperature=0.0,
                       suppress_tokens=[-1, get_tokenizer(multilingual=True).eot], logprob_threshold=None,
                       compression_ratio_threshold=None, no_speech_threshold=None)
        return time.perf_counter() - started


def _quality(segments: list) -> tuple[float, float] | None:
    return (min(s.avg_logprob for s in segments), max(s.no_speech_prob for s in segments)) if segments else None
