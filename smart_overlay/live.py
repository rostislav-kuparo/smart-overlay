"""Слова на лету: пока фразу говорят, второй поток слушает её вместе с сегментатором (только TinyASR).

Отсюда берутся строка с ещё не окончательными словами в панели и ранний запуск ответа: вопрос видно до того, как
сегментатор дослушает паузу. Окончательный текст фразы, как и раньше, даёт обычное распознавание.
"""

import logging
import queue
import threading
from collections.abc import Callable

import numpy as np

log = logging.getLogger(__name__)

IDLE_S = 0.1  # столько тишины добавлять, когда звука нет вовсе: WASAPI молчит вместе с ПК, а паузу надо услышать
CUT_QUIET_S = 0.2  # фразу закрываем раньше, только если человек и правда замолчал


class Ended(float):
    """Когда закончилась фраза (time.monotonic) — и сколько тишины в неё вошло, и её номер у сегментатора."""

    quiet: float
    serial: int

    def __new__(cls, moment: float, quiet: float, serial: int):
        self = super().__new__(cls, moment)
        self.quiet, self.serial = quiet, serial
        return self


class LiveSpeech:
    def __init__(self, begin: Callable, heard: Callable[[int, object, bool], None]):
        """begin() → tinyasr.LivePhrase; heard(номер фразы, она, договорил ли человек) — из своего потока."""
        self._begin, self._heard = begin, heard
        self._queue: queue.Queue = queue.Queue()
        self._serial = self._sent = 0  # что уже отдано: фраза и сколько её окон
        self._cut = 0
        self._broken = False
        threading.Thread(target=self._run, name="live", daemon=True).start()

    def follow(self, segmenter, idle: bool) -> bool:
        """После каждого куска звука. True — фразу пора закрыть: это вопрос, и его договорили."""
        frames = segmenter.frames
        if self._broken or not frames:
            return False
        if segmenter.serial != self._serial:
            self._serial, self._sent = segmenter.serial, 0
        fresh = frames[self._sent:]
        self._sent = len(frames)
        if fresh:
            self._queue.put((self._serial, np.concatenate(fresh)))
        elif idle:
            self._queue.put((self._serial, np.zeros(int(IDLE_S * 16000), dtype=np.float32)))
        return self._cut == self._serial and segmenter.quiet_s >= CUT_QUIET_S

    def cut(self, serial: int) -> None:
        self._cut = serial

    def stop(self) -> None:
        self._queue.put(None)

    def _run(self) -> None:
        phrase, serial = None, 0
        try:
            while (item := self._queue.get()) is not None:
                parts = [item[1]]
                # Не успеваем — берём всё накопившееся разом, а законченные фразы пропускаем
                while not self._queue.empty():
                    following = self._queue.get()
                    if following is None:
                        return
                    if following[0] != item[0]:
                        parts = []
                    item = following
                    parts.append(item[1])
                if item[0] != serial:
                    if phrase is not None:
                        phrase.close()
                    phrase, serial = self._begin(), item[0]
                    if phrase is None:  # распознаёт уже другая модель
                        self._broken = True
                        return
                before = phrase.text
                ended = phrase.feed(np.concatenate(parts))
                if ended or phrase.text != before:
                    self._heard(serial, phrase, ended)
        except Exception:
            log.exception("Слова на лету отключены")
            self._broken = True
        finally:
            if phrase is not None:
                phrase.close()
