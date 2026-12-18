"""Типичные «галлюцинации» Whisper: на тишине, шуме и музыке он дописывает концовки видео с YouTube.

Чистим по предложениям: если выдумка приклеилась к настоящей речи, остальное предложение сохраняется.
Используется и при распознавании (transcriber.py), и при сборке конспекта (lecture_notes.py) — так чистятся
и журналы уроков, записанные до появления фильтра.
"""

import re

# Предложение с любым из этих кусков — выдумка целиком
MARKERS = (
    # ru
    "субтитр",  # субтитры сделал / редактор субтитров / субтитрувальниця
    "продолжение следует",
    "спасибо за просмотр",
    "подписывайтесь на канал",
    "ставьте лайк",
    # uk
    "дякую за перегляд",
    "продовження буде",
    "підписуйтесь на канал",
    "оля шор",
    # en
    "thanks for watching",
    "thank you for watching",
    "amara.org",
)
# Предложение, которое целиком (без знаков) — одно из этого, тоже выдумка: Whisper пишет его на коротком шуме.
# Настоящее «спасибо» в лекции почти ничего не значит, так что потерять его не жалко.
WHOLE = {"дякую", "спасибо", "thank you", "thanks"}

_SENTENCE = re.compile(r"[^.!?…]+[.!?…]*")
_HAS_LETTERS = re.compile(r"\w", re.UNICODE)
_NOT_WORD = re.compile(r"[^\w\s']+", re.UNICODE)


def _fake(sentence: str) -> bool:
    low = sentence.lower()
    if any(marker in low for marker in MARKERS):
        return True
    return " ".join(_NOT_WORD.sub(" ", low).split()) in WHOLE


def clean(text: str) -> str:
    """Текст без выдуманных предложений; пустая строка, если ничего настоящего не осталось."""
    kept = [s.strip() for s in _SENTENCE.findall(text) if s.strip() and not _fake(s)]
    result = " ".join(kept)
    return result if _HAS_LETTERS.search(result) else ""
