import io
import os
import time
import zipfile

import pytest

from smart_overlay import context_files
from smart_overlay.i18n import set_language


@pytest.fixture(autouse=True)
def storage(tmp_path, monkeypatch):
    set_language("ru")
    monkeypatch.setattr(context_files, "CONTEXT_DIR", tmp_path / "files")
    return tmp_path / "files"


def _docx(paragraphs: list[str]) -> bytes:
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f'<w:document xmlns:w="{ns}"><w:body>{body}</w:body></w:document>')
    return buffer.getvalue()


def test_upload_kinds_and_load():
    pdf = context_files.store_upload("Лекция.PDF", b"%PDF-1.7 ...")
    text = context_files.store_upload("notes.txt", "Привет, конспект".encode("cp1251"))
    word = context_files.store_upload("резюме.docx", _docx(["Иван", "Python, Go"]))
    image = context_files.store_upload("slide.png", b"\x89PNG....")
    assert [f["mime"] for f in (pdf, text, word, image)] == ["application/pdf", "text/plain", "text/plain", "image/png"]

    loaded = context_files.load([pdf, text, word, image, {"id": "missing0", "name": "нет", "mime": "text/plain"}])
    assert [f.name for f in loaded] == ["Лекция.PDF", "notes.txt", "резюме.docx", "slide.png"]  # пропавший пропущен
    assert loaded[1].text == "Привет, конспект"
    assert loaded[2].text == "Иван\nPython, Go"


def test_rejects_binary_and_too_big(monkeypatch):
    with pytest.raises(ValueError, match="формат"):
        context_files.store_upload("program.exe", b"MZ\x00\x00\x01")
    with pytest.raises(ValueError, match="формат"):
        context_files.store_upload("broken.docx", b"not a zip")
    monkeypatch.setattr(context_files, "MAX_FILE_BYTES", 10)
    with pytest.raises(ValueError, match="МБ"):
        context_files.store_upload("big.txt", b"x" * 11)


def test_ids_cannot_escape_the_folder(storage):
    (storage.parent / "secret.txt").write_text("secret")
    assert context_files.load([{"id": "../secret.txt", "name": "x", "mime": "text/plain"}]) == []


def test_prune_keeps_used_and_fresh_files(storage):
    used = context_files.store_upload("a.txt", b"used")
    old = context_files.store_upload("b.txt", b"old orphan")
    fresh = context_files.store_upload("c.txt", b"fresh orphan")
    long_ago = time.time() - 2 * 86400
    for item in (used, old):
        os.utime(storage / item["id"], (long_ago, long_ago))
    context_files.prune([{"name": "P", "context": "", "files": [used]}])
    assert sorted(p.name for p in storage.iterdir()) == sorted([used["id"], fresh["id"]])
