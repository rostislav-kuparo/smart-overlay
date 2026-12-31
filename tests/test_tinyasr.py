"""TinyASR: DLL загружается и сообщает об ошибках, файлы модели, разбор ответа, выбор языка.

Настоящее распознавание проверяется, только если модель уже скачана (на GitHub её нет)."""

import ctypes

import numpy as np
import pytest

from smart_overlay import models, tinyasr
from smart_overlay.tinyasr import TinyError, TinyTranscriber


def bare(**fields):
    """TinyTranscriber без модели."""
    t = TinyTranscriber.__new__(TinyTranscriber)
    t._engine, t._lib, t._auto, t._language, t._beam_size, t.quality = None, tinyasr._library(), False, "uk", 4, None
    for name, value in fields.items():
        setattr(t, name, value)
    return t


def test_broken_model_is_an_error_not_a_crash():
    t, engine = bare(), ctypes.c_void_p()
    for data in (b"", b"garbage" * 100):
        with pytest.raises(TinyError):
            t._reply(t._lib.so_load(data, len(data), data, len(data), b"", 0, 2, ctypes.byref(engine)))
    assert not engine.value
    with pytest.raises(TinyError):
        t._reply(t._lib.so_transcribe(None, None, 0, b"uk", 4, b"", 1.0))


def test_files_are_complete_only_together(tmp_path, monkeypatch):
    monkeypatch.setattr("smart_overlay.hardware.models_dir", lambda: tmp_path)
    folder = tmp_path / "models--TelegramMessenger--TinyASR" / "snapshots" / models.TINY_REVISION / "models"
    folder.mkdir(parents=True)
    for name in tinyasr.FILES:
        assert models.cached_path(models.TINY) is None and models.to_download_mb(models.TINY) == 39
        (folder / name).write_bytes(b"x")
    assert models.ensure(models.TINY) == str(folder) and models.to_download_mb(models.TINY) == 0


def test_language_changes_only_on_a_long_sure_phrase(monkeypatch):
    t = bare(_auto=True)
    found = {"language": "ru", "p": 0.95}
    monkeypatch.setattr(t, "_reply", lambda address: found)
    monkeypatch.setattr(t._lib, "so_detect", lambda *args: 0)
    t._detect(np.zeros(3 * 16000, dtype=np.float32))
    assert t._language == "uk"  # коротко
    found["p"] = 0.6
    t._detect(np.zeros(5 * 16000, dtype=np.float32))
    assert t._language == "uk"  # не уверена
    found["p"] = 0.95
    t._detect(np.zeros(5 * 16000, dtype=np.float32))
    assert t._language == "ru"
    found.update(language="", p=0)
    t._detect(np.zeros(5 * 16000, dtype=np.float32))
    assert t._language == "ru"  # речи не слышно


@pytest.mark.skipif(models.cached_path(models.TINY) is None, reason="модель не скачана")
def test_real_model():
    t = TinyTranscriber(models.ensure(models.TINY), "auto", 4, 4)
    noise = np.random.default_rng(1).normal(0, 0.05, 80000).astype(np.float32)
    assert t.transcribe(noise) == "" and t.transcribe(np.zeros(0, dtype=np.float32)) == ""
    assert t.transcribe_joined([noise, noise]) == [("", None)] * 2
    assert t.measure(25) > 3 * t.measure(1) > 0  # искусственный голос движок действительно распознаёт
    with pytest.raises(TinyError):
        TinyTranscriber(models.ensure(models.TINY), "pl", 4)


def test_short_phrase_gets_a_run_up_and_a_second_try(monkeypatch):
    t, heard = bare(), []

    def words(audio, phrases):
        heard.append(len(audio) / 16000)
        return [["Так,", 0.4, 0.6], ["так.", 1.5, 1.9]] if len(heard) > 1 else []

    monkeypatch.setattr(t, "_words", words)
    assert t.transcribe(np.ones(16000, dtype=np.float32)) == "так."  # только слова второго раза
    assert heard == pytest.approx([1.3, 2.4])
    heard.clear()
    assert t.transcribe(np.ones(5 * 16000, dtype=np.float32)) == ""  # длинная: как есть и без повтора
    assert heard == [5]


@pytest.mark.skipif(models.cached_path(models.TINY) is None, reason="модель не скачана")
def test_real_live_phrase():
    t = TinyTranscriber(models.ensure(models.TINY), "uk", 4, 4)
    live = t.live("Потебня")
    assert live.feed(np.zeros(16000, dtype=np.float32)) is False and live.text == ""
    live.feed(tinyasr._fake_voice(2))
    live.close()
    live.close()  # второй раз — ничего
    with pytest.raises(TinyError):
        t._reply(t._lib.so_live_push(None, None, 0))
