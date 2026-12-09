"""Файлы контекста пресетов: PDF, текст, Word, картинки. Уходят модели с каждым вопросом, пока пресет активен.

Окно настроек присылает файл целиком, мы храним копию (имя — хеш содержимого), а в config.toml у пресета
записаны только номер, имя и тип файла. Так файл не теряется, если оригинал переместили или удалили.
"""

import hashlib
import io
import json
import logging
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from .config import LOCAL_DIR
from .i18n import msg

log = logging.getLogger(__name__)

CONTEXT_DIR = LOCAL_DIR / "context_files"
# Gemini принимает запрос со вложениями до 20 МБ, а base64 раздувает файл на треть — оставляем запас
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
ORPHAN_AGE_S = 24 * 3600  # загружен, но так и не сохранён в пресете — удаляем через сутки

PDF = "application/pdf"
TEXT = "text/plain"
IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif"}
_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
CHARS_PER_TOKEN = 3  # грубо для русского и украинского текста: на английском токенов чуть меньше
# Служебные поля JSON (номера, время, хеши) модели не нужны и только тратят токены
_JSON_SKIP_KEYS = {"id", "ids", "uuid", "start", "end", "tokens", "token", "timestamp", "timestamps", "time", "ts",
                   "seek", "temperature", "avg_logprob", "compression_ratio", "no_speech_prob", "words", "hash",
                   "url", "path", "file", "type", "format", "version", "created_at", "updated_at"}


def estimate_tokens(text: str) -> int:
    return len(text) // CHARS_PER_TOKEN + 1


def _json_text(data: bytes) -> str | None:
    """Текст из JSON: все осмысленные строки по порядку, без служебных полей и без повторов.

    Расшифровки лекций часто хранят текст дважды — целиком и по кусочкам с отметками времени. Кусочки, которые
    уже есть в длинном тексте, выбрасываем: иначе модель получит каждое слово два раза и за двойную цену.
    """
    try:
        root = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        return None
    strings: list[str] = []

    def walk(node, key: str = "") -> None:
        if isinstance(node, dict):
            for name, value in node.items():
                if str(name).lower() not in _JSON_SKIP_KEYS:
                    walk(value, str(name))
        elif isinstance(node, list):
            for value in node:
                walk(value, key)
        elif isinstance(node, str):
            text = node.strip()
            if text and any(ch.isalpha() for ch in text):
                strings.append(text)

    walk(root)
    long_texts = [t for t in strings if len(t) > 2000]
    kept = [t for t in strings if len(t) > 2000 or not any(t in big for big in long_texts)]
    return "\n".join(kept)


@dataclass(frozen=True)
class ContextFile:
    name: str
    mime: str
    data: bytes

    @property
    def text(self) -> str:
        return self.data.decode("utf-8")


def _path(file_id: str) -> Path:
    if not file_id.isalnum():  # номер приходит из окна настроек — не даём выйти за пределы папки
        raise ValueError(file_id)
    return CONTEXT_DIR / file_id


def _decode_text(data: bytes) -> str | None:
    if b"\x00" in data[:8192]:
        return None  # двоичный файл
    for encoding in ("utf-8-sig", "cp1251"):  # старые текстовые файлы в Windows бывают в cp1251
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def _docx_text(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = ElementTree.fromstring(archive.read("word/document.xml"))
    paragraphs = ("".join(node.text or "" for node in p.iter(_WORD_NS + "t")) for p in root.iter(_WORD_NS + "p"))
    return "\n".join(paragraphs)


def store_upload(name: str, data: bytes) -> dict:
    """Сохраняет присланный файл. Возвращает запись для пресета или бросает ValueError с понятным текстом."""
    name = Path(name).name.strip()[:120] or "file"
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(msg("error.file_too_big", mb=MAX_FILE_BYTES // (1024 * 1024)))
    suffix = Path(name).suffix.lower()
    if suffix == ".pdf" or data.startswith(b"%PDF-"):
        mime = PDF
    elif suffix in IMAGES:
        mime = IMAGES[suffix]
    else:
        mime = TEXT
        if suffix == ".docx":
            try:
                text = _docx_text(data)
            except (zipfile.BadZipFile, KeyError, ElementTree.ParseError):
                raise ValueError(msg("error.file_type")) from None
        elif suffix == ".json":
            text = _json_text(data)
            if text is None:
                text = _decode_text(data)  # не разобрался как JSON — отправим как есть
        else:
            text = _decode_text(data)
        if text is None or not text.strip():
            raise ValueError(msg("error.file_type"))
        data = text[:MAX_TEXT_CHARS].encode("utf-8")
    file_id = hashlib.sha256(data).hexdigest()[:32]
    CONTEXT_DIR.mkdir(parents=True, exist_ok=True)
    path = _path(file_id)
    if path.exists():
        path.touch()  # свежая дата — чтобы уборка не удалила файл, который только что снова загрузили
    else:
        path.write_bytes(data)
    tokens = estimate_tokens(data.decode("utf-8")) if mime == TEXT else 0  # для PDF и картинок заранее не узнать
    log.info("Файл контекста загружен: %s (%s, %d байт, ~%d токенов)", name, mime, len(data), tokens)
    return {"id": file_id, "name": name, "mime": mime, "size": len(data), "tokens": tokens}


def load(items: list[dict]) -> list[ContextFile]:
    """Читает файлы пресета. Пропавшие пропускаем — лучше ответ без них, чем никакого."""
    files = []
    for item in items:
        try:
            files.append(ContextFile(item["name"], item["mime"], _path(item["id"]).read_bytes()))
        except (OSError, ValueError, KeyError):
            log.warning("Файл контекста не найден: %s", item.get("name"))
    return files


def prune(presets: list[dict]) -> None:
    """Удаляет копии файлов, которые не нужны ни одному пресету."""
    used = {item["id"] for preset in presets for item in preset.get("files", [])}
    if not CONTEXT_DIR.exists():
        return
    now = time.time()
    for path in CONTEXT_DIR.iterdir():
        try:
            if path.name not in used and now - path.stat().st_mtime > ORPHAN_AGE_S:
                path.unlink()
        except OSError:
            log.exception("Не удалось удалить файл контекста %s", path)
