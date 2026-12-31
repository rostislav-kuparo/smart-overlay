"""Распознавание речи TinyASR (Telegram, Apache 2.0): модель на 32 МБ для украинского, русского и английского.

Считает только процессор и тратит время по длине звука, а не «как на 30 секунд», — поэтому фразы не нужно склеивать в
окна, а отвечать на вопросы можно и во время записи. Движок — tinyasr.dll рядом с этим файлом, собирается из native/.

У TinyTranscriber те же методы, что у transcriber.Transcriber.
"""

import ctypes
import gzip
import json
import logging
import time
from pathlib import Path

import numpy as np

from . import hallucinations
from .audio import SAMPLE_RATE

log = logging.getLogger(__name__)

DLL = Path(__file__).parent / "assets" / "tinyasr.dll"
ASR_FILE, VAD_FILE, LID_FILE = "en-ru-uk.tzf.gz", "silero_vad.onnx.gz", "tinylid.bin.gz"
FILES = (ASR_FILE, VAD_FILE, LID_FILE)
LANGUAGES = ("uk", "ru", "en")  # что понимает эта модель

HOTWORD_SCORE = 2.0  # вес подсказок (имена, термины): замер в docs/tinyasr.md
# Короткую реплику («Так», «В тому числі?») движок без разгона иногда теряет целиком: перед ней нужна тишина, а если
# и это не помогло — та же реплика ещё раз. Длинным фразам тишина не помогает
SHORT_S, LEAD_S, REPEAT_GAP_S = 3.0, 0.3, 0.1
# Язык «определять самой»: короткая или неуверенная фраза остаётся на прежнем языке — собеседник не меняет его на слове
DETECT_MIN_S, DETECT_SURE = 4.0, 0.8


class TinyError(RuntimeError):
    pass


def _library() -> ctypes.CDLL:
    lib = ctypes.CDLL(str(DLL))
    pointer, size, text = ctypes.c_void_p, ctypes.c_size_t, ctypes.c_char_p
    # Ответ — c_void_p, а не c_char_p: иначе ctypes потерял бы адрес, и строку нечем было бы освободить
    lib.so_load.argtypes = [text, size, text, size, text, size, ctypes.c_uint32, ctypes.POINTER(pointer)]
    lib.so_load.restype = pointer
    lib.so_transcribe.argtypes = [pointer, pointer, size, text, ctypes.c_uint32, text, ctypes.c_float]
    lib.so_transcribe.restype = pointer
    lib.so_detect.argtypes = [pointer, pointer, size, text]
    lib.so_detect.restype = pointer
    lib.so_free.argtypes = lib.so_free_text.argtypes = [pointer]
    lib.so_free.restype = lib.so_free_text.restype = None
    return lib


class TinyTranscriber:
    def __init__(self, folder: str, language: str, beam_size: int, threads: int = 0):
        """folder — папка со скачанными файлами (models.ensure). Больше четырёх потоков не ускоряют."""
        self._engine = None
        self._lib = _library()
        log.info("Загрузка TinyASR из %s…", folder)
        asr, vad, lid = (gzip.decompress((Path(folder) / name).read_bytes()) for name in FILES)
        engine = ctypes.c_void_p()
        self._reply(self._lib.so_load(asr, len(asr), vad, len(vad), lid, len(lid), min(threads or 4, 4), ctypes.byref(engine)))
        self._engine = engine
        self._auto = language in ("", "auto")
        if not self._auto and language not in LANGUAGES:
            raise TinyError(f"TinyASR не знает языка «{language}»")
        self._language = LANGUAGES[0] if self._auto else language
        self._beam_size = beam_size
        self.quality: tuple[float, float] | None = None  # уверенности движок не сообщает
        self.transcribe(np.zeros(SAMPLE_RATE, dtype=np.float32))  # сразу видно, что всё работает

    def __del__(self):
        if getattr(self, "_engine", None):
            self._lib.so_free(self._engine)
            self._engine = None

    def _reply(self, address: int) -> dict:
        try:
            reply = json.loads(ctypes.string_at(address).decode("utf-8"))
        finally:
            self._lib.so_free_text(address)
        if "error" in reply:
            raise TinyError(reply["error"])
        return reply

    def _detect(self, audio: np.ndarray) -> None:
        if len(audio) < DETECT_MIN_S * SAMPLE_RATE:
            return
        found = self._reply(self._lib.so_detect(self._engine, audio.ctypes.data, len(audio),
                                                ",".join(LANGUAGES).encode()))
        if found["language"] and found["p"] >= DETECT_SURE and found["language"] != self._language:
            log.info("Язык речи: %s (%.2f)", found["language"], found["p"])
            self._language = found["language"]

    def transcribe(self, audio: np.ndarray, hotwords: str = "") -> str:
        """hotwords — слова через запятую, которые стоит ожидать в речи (имя пользователя)."""
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        if self._auto:
            self._detect(audio)
        phrases = "\n".join(word.strip() for word in hotwords.split(",") if word.strip())
        if len(audio) >= SHORT_S * SAMPLE_RATE:
            words = self._words(audio, phrases)
        else:
            audio = np.concatenate([np.zeros(int(LEAD_S * SAMPLE_RATE), dtype=np.float32), audio])
            words = self._words(audio, phrases) or self._second_time(audio, phrases)
        return hallucinations.clean(" ".join(word for word, _start, _end in words))

    def _words(self, audio: np.ndarray, phrases: str) -> list:
        return self._reply(self._lib.so_transcribe(self._engine, audio.ctypes.data, len(audio), self._language.encode(),
                                                   self._beam_size, phrases.encode("utf-8"), HOTWORD_SCORE))["words"]

    def _second_time(self, audio: np.ndarray, phrases: str) -> list:
        """Реплика дважды подряд; ответ — слова, прозвучавшие во второй раз."""
        gap = np.zeros(int(REPEAT_GAP_S * SAMPLE_RATE), dtype=np.float32)
        second = (len(audio) + len(gap)) / SAMPLE_RATE
        twice = np.concatenate([audio, gap, audio[int(LEAD_S * SAMPLE_RATE):]])
        return [word for word in self._words(twice, phrases) if (word[1] + word[2]) / 2 >= second]

    def transcribe_joined(self, phrases: list[np.ndarray], hotwords: str = "") -> list[tuple[str, tuple | None]]:
        """Склейка ничего не ускорила бы: каждая фраза стоит ровно столько, сколько длится."""
        return [(self.transcribe(phrase, hotwords), None) for phrase in phrases]

    def measure(self, seconds: float, joined: bool = False) -> float:
        """Сколько секунд распознаётся кусок речи такой длины. Шум и гудение движок отбросил бы как тишину, поэтому
        звучит искусственный голос."""
        voice = _fake_voice(seconds)
        started = time.perf_counter()
        self.transcribe(voice)
        return time.perf_counter() - started


def _fake_voice(seconds: float) -> np.ndarray:
    """Гласные «а-и-у-э-о» по слогам: импульсы голосовых связок через резонансы рта (форманты)."""
    n = int(seconds * SAMPLE_RATE)
    t = np.arange(n) / SAMPLE_RATE
    phase = np.cumsum(120 + 25 * np.sin(2 * np.pi * 0.7 * t) + 8 * np.sin(2 * np.pi * 5 * t)) / SAMPLE_RATE
    formants = np.array([(750, 1200, 2500), (300, 2200, 2900), (320, 800, 2300), (500, 1800, 2500), (500, 900, 2400)])
    vowel = formants[(t * 4.5).astype(int) % len(formants)]
    voice = np.zeros(n)
    for k in range(1, 32):  # гармоники голоса; громче те, что рядом с формантами
        f = k * 120
        gain = sum(1 / (1 + ((f - vowel[:, i]) / width) ** 2) / (i + 1) for i, width in enumerate((90, 120, 160)))
        voice += gain * np.sin(2 * np.pi * k * phase)
    voice *= np.clip(np.sin(np.pi * ((t * 4.5) % 1)) * 1.6, 0.05, 1)
    return (0.2 * voice / max(np.abs(voice).max(), 1e-6)).astype(np.float32) if n else np.zeros(0, dtype=np.float32)
