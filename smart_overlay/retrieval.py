"""Поиск подходящих фрагментов в больших файлах контекста — чтобы не отправлять модели всё целиком.

Десять полуторачасовых лекций — это сотни тысяч токенов. Отправлять их с каждым вопросом дорого и медленно,
поэтому большие текстовые файлы режутся на куски, а к вопросу прикладываются только самые подходящие из них.
Поиск локальный (BM25 по словам с обрезанными окончаниями): мгновенный и бесплатный.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass

from .context_files import CHARS_PER_TOKEN, ContextFile

CHUNK_CHARS = 1500  # ~500 токенов: достаточно, чтобы кусок был понятен сам по себе
_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
STEM_CHARS = 6  # длинные основы обрезаем: «реквізити», «реквізитів» → «реквіз»
STOP_WORDS = {
    "это", "этот", "эта", "эти", "того", "тоже", "также", "который", "которая", "которые", "когда", "если", "чтобы",
    "потому", "только", "можно", "нужно", "будет", "были", "было", "есть", "очень", "просто", "давайте", "значит",
    "вот", "так", "как", "что", "для", "или", "все", "всё", "уже", "ещё", "еще", "там", "тут", "здесь", "сейчас",
    "the", "and", "that", "this", "with", "from", "have", "what", "which", "about", "there",
    "який", "яка", "які", "також", "тому", "можна", "треба", "буде", "дуже", "зараз",
}
# Слова-маркеры вопроса из обёртки запроса — по ним искать бессмысленно
REQUEST_WORDS = {"вопрос", "расшифровка", "последних", "реплик"}


# Окончания русского и украинского: «тезовий», «тезового», «тезовому» → «тезов»; «план», «плані», «планів» → «план»
ENDINGS = sorted({
    "ями", "ами", "ові", "ого", "ому", "ими", "ыми", "ій", "ий", "ый", "ой", "ою", "ею", "ів", "ах", "ях", "ям", "ом",
    "ем", "ей", "ая", "ое", "ые", "их", "ым", "им", "ам", "ие", "а", "я", "о", "е", "і", "и", "ы", "у", "ю", "ь", "ї",
}, key=len, reverse=True)


def _stem(word: str) -> str:
    for ending in ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 3:
            word = word[: -len(ending)]
            break
    return word[:STEM_CHARS]


def _terms(text: str) -> list[str]:
    words = (w.lower() for w in _WORD.findall(text))
    return [_stem(w) for w in words if len(w) > 2 and w not in STOP_WORDS and w not in REQUEST_WORDS]


@dataclass(frozen=True)
class Chunk:
    file: str
    number: int  # номер куска в файле, с 1
    total: int
    text: str


def _split(text: str) -> list[str]:
    """Режет текст на куски по абзацам и предложениям, не длиннее CHUNK_CHARS (кроме очень длинных предложений)."""
    pieces: list[str] = []
    for paragraph in text.split("\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if len(paragraph) <= CHUNK_CHARS:
            pieces.append(paragraph)
        else:
            pieces.extend(s for s in _SENTENCE_END.split(paragraph) if s.strip())
    chunks, current = [], ""
    for piece in pieces:
        if current and len(current) + len(piece) + 1 > CHUNK_CHARS:
            chunks.append(current)
            current = ""
        current = f"{current}\n{piece}" if current else piece
        while len(current) > CHUNK_CHARS * 2:  # предложение без точек на несколько тысяч символов
            chunks.append(current[:CHUNK_CHARS])
            current = current[CHUNK_CHARS:]
    if current:
        chunks.append(current)
    return chunks


class FragmentIndex:
    """Индекс кусков текстовых файлов. search() отдаёт лучшие куски в пределах бюджета токенов."""

    K1, B = 1.5, 0.75

    def __init__(self, files: list[ContextFile]):
        self.chunks: list[Chunk] = []
        for file in files:
            parts = _split(file.text)
            self.chunks += [Chunk(file.name, i + 1, len(parts), part) for i, part in enumerate(parts)]
        self._counts = [Counter(_terms(chunk.text)) for chunk in self.chunks]
        self._lengths = [sum(c.values()) for c in self._counts]
        self._average = sum(self._lengths) / len(self._lengths) if self._lengths else 1.0
        frequency = Counter(term for counts in self._counts for term in counts)
        n = len(self.chunks)
        self._idf = {term: math.log(1 + (n - df + 0.5) / (df + 0.5)) for term, df in frequency.items()}

    def search(self, query: str, budget_tokens: int) -> list[Chunk]:
        terms = Counter(_terms(query))
        if not terms or not self.chunks:
            return []
        scores = []
        for index, counts in enumerate(self._counts):
            norm = self.K1 * (1 - self.B + self.B * self._lengths[index] / self._average)
            score = sum(
                self._idf.get(term, 0.0) * weight * counts[term] * (self.K1 + 1) / (counts[term] + norm)
                for term, weight in terms.items() if term in counts
            )
            if score > 0:
                scores.append((score, index))
        scores.sort(reverse=True)
        chosen, used = [], 0
        for _, index in scores:
            size = len(self.chunks[index].text) // CHARS_PER_TOKEN
            if used + size > budget_tokens:
                break
            chosen.append(index)
            used += size
        return [self.chunks[i] for i in sorted(chosen)]  # по порядку в файлах — так читать связнее


def format_fragments(chunks: list[Chunk]) -> str:
    if not chunks:
        return ""
    parts = [f"[{c.file}, фрагмент {c.number} из {c.total}]\n{c.text}" for c in chunks]
    return (
        "Фрагменты из файлов пользователя, найденные по словам вопроса (это не весь файл — только подходящие места):\n\n"
        + "\n\n".join(parts)
    )
