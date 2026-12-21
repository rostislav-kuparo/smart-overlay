"""То, что есть только на macOS: горячие клавиши Carbon, разбор буферов ScreenCaptureKit, тексты и окна."""

import ctypes
import re
import sys
from ctypes import byref, c_double, c_int32, c_int64, c_uint32, c_ulong, c_void_p

import pytest

if sys.platform != "darwin":
    pytest.skip("только для macOS", allow_module_level=True)

import numpy as np
import objc
import Quartz
import ScreenCaptureKit as SCK

from smart_overlay import autosetup, capture_macos, hardware, lecture, models
from smart_overlay.bot_client import Account
from smart_overlay.capture_macos import _StreamReceiver, rgb_from_cgimage, samples_from_buffer
from smart_overlay.config import DEFAULTS, HAS_MLX, SCHEMA
from smart_overlay.hardware import Hardware
from smart_overlay.hotkeys import parse_hotkey, pretty_hotkey
from smart_overlay.hotkeys_macos import COMMAND, CONTROL, OPTION, SHIFT
from smart_overlay.i18n import MESSAGES, T, set_language, tr

core_media = ctypes.CDLL("/System/Library/Frameworks/CoreMedia.framework/CoreMedia")


# ---------- горячие клавиши ----------

def test_parse_hotkey_uses_mac_modifiers_and_key_codes():
    assert parse_hotkey("ctrl+alt+h") == (CONTROL | OPTION, 4)
    assert parse_hotkey("ctrl+alt+up") == (CONTROL | OPTION, 126)
    assert parse_hotkey("cmd+shift+f5") == (COMMAND | SHIFT, 96)
    assert parse_hotkey("win+1") == (COMMAND, 18)  # настройки, перенесённые с Windows


def test_parse_hotkey_rejects_unknown_parts():
    with pytest.raises(ValueError):
        parse_hotkey("ctrl+nope")
    with pytest.raises(ValueError):
        parse_hotkey("hyper+a")


def test_default_hotkeys_are_valid():
    assert all(parse_hotkey(combo) for combo in DEFAULTS["hotkeys"].values())


def test_pretty_hotkey_uses_mac_symbols():
    assert pretty_hotkey("ctrl+alt+m") == "⌃⌥M"
    assert pretty_hotkey("cmd+shift+up") == "⌘⇧↑"


# ---------- звук ----------

class _StreamDescription(ctypes.Structure):
    _fields_ = [
        ("sample_rate", c_double), ("format_id", c_uint32), ("format_flags", c_uint32), ("bytes_per_packet", c_uint32),
        ("frames_per_packet", c_uint32), ("bytes_per_frame", c_uint32), ("channels", c_uint32),
        ("bits_per_channel", c_uint32), ("reserved", c_uint32),
    ]


class _CMTime(ctypes.Structure):
    _fields_ = [("value", c_int64), ("timescale", c_int32), ("flags", c_uint32), ("epoch", c_int64)]


def _sample_buffer(data: np.ndarray, frames: int, channels: int):
    """Собирает такой же CMSampleBuffer, какой присылает ScreenCaptureKit: float32, каналы друг за другом."""
    raw = data.astype(np.float32).tobytes()
    block = c_void_p()
    core_media.CMBlockBufferCreateWithMemoryBlock.argtypes = [
        c_void_p, c_void_p, c_ulong, c_void_p, c_void_p, c_ulong, c_ulong, c_uint32, c_void_p
    ]
    assert core_media.CMBlockBufferCreateWithMemoryBlock(None, None, len(raw), None, None, 0, len(raw), 1, byref(block)) == 0
    core_media.CMBlockBufferReplaceDataBytes.argtypes = [ctypes.c_char_p, c_void_p, c_ulong, c_ulong]
    assert core_media.CMBlockBufferReplaceDataBytes(raw, block, 0, len(raw)) == 0

    float_packed_noninterleaved = 0x1 | 0x8 | 0x20
    description = _StreamDescription(16000, int.from_bytes(b"lpcm", "big"), float_packed_noninterleaved, 4, 1, 4, channels, 32, 0)
    format_description = c_void_p()
    core_media.CMAudioFormatDescriptionCreate.argtypes = [
        c_void_p, c_void_p, c_ulong, c_void_p, c_ulong, c_void_p, c_void_p, c_void_p
    ]
    assert core_media.CMAudioFormatDescriptionCreate(
        None, byref(description), 0, None, 0, None, None, byref(format_description)
    ) == 0

    sample_buffer = c_void_p()
    core_media.CMAudioSampleBufferCreateReadyWithPacketDescriptions.argtypes = [
        c_void_p, c_void_p, c_void_p, c_int64, _CMTime, c_void_p, c_void_p
    ]
    assert core_media.CMAudioSampleBufferCreateReadyWithPacketDescriptions(
        None, block, format_description, frames, _CMTime(0, 16000, 1, 0), None, byref(sample_buffer)
    ) == 0
    return objc.objc_object(c_void_p=sample_buffer.value)


def test_stream_output_receives_audio_through_objc_runtime():
    """ScreenCaptureKit вызывает обработчик из Objective-C: проверяем именно такой вызов, а не вызов из Python."""

    class Capture:
        received = None

        def on_audio(self, audio):
            self.received = audio

    capture = Capture()
    receiver = _StreamReceiver.alloc().init()
    receiver.capture = capture
    audio = np.array([0.5, -0.25], dtype=np.float32)

    runtime = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    runtime.sel_registerName.restype = c_void_p
    runtime.sel_registerName.argtypes = [ctypes.c_char_p]
    runtime.objc_msgSend.restype = None
    runtime.objc_msgSend.argtypes = [c_void_p, c_void_p, c_void_p, c_void_p, c_int64]
    runtime.objc_msgSend(
        objc.pyobjc_id(receiver), runtime.sel_registerName(b"stream:didOutputSampleBuffer:ofType:"), None,
        objc.pyobjc_id(_sample_buffer(audio, 2, 1)), SCK.SCStreamOutputTypeAudio,
    )
    assert np.array_equal(capture.received, audio)


def test_samples_from_mono_buffer():
    audio = np.array([0.25, -0.5, 0.75, 1.0], dtype=np.float32)
    assert np.array_equal(samples_from_buffer(_sample_buffer(audio, 4, 1)), audio)


def test_samples_from_noninterleaved_stereo_buffer_are_averaged():
    left = np.array([1.0, 0.0, 0.5], dtype=np.float32)
    right = np.array([0.0, 1.0, 0.5], dtype=np.float32)
    samples = samples_from_buffer(_sample_buffer(np.concatenate([left, right]), 3, 2))
    assert np.array_equal(samples, np.array([0.5, 0.5, 0.5], dtype=np.float32))


# ---------- снимки экрана ----------

@pytest.mark.parametrize("bitmap_info", [
    Quartz.kCGImageAlphaPremultipliedFirst | Quartz.kCGBitmapByteOrder32Little,  # BGRA, как у ScreenCaptureKit
    Quartz.kCGImageAlphaPremultipliedLast,  # RGBA
])
def test_rgb_from_cgimage_keeps_colors_and_orientation(bitmap_info):
    width, height = 5, 4
    context = Quartz.CGBitmapContextCreate(
        None, width, height, 8, 0, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB), bitmap_info
    )
    Quartz.CGContextSetRGBFillColor(context, 0, 0, 1, 1)
    Quartz.CGContextFillRect(context, ((0, 0), (width, height)))
    Quartz.CGContextSetRGBFillColor(context, 1, 0, 0, 1)
    Quartz.CGContextFillRect(context, ((0, height - 1), (width, 1)))  # у Core Graphics начало координат внизу

    image = rgb_from_cgimage(Quartz.CGBitmapContextCreateImage(context))
    assert image.size == (width, height)
    assert image.getpixel((0, 0)) == (255, 0, 0)  # верхняя строка картинки
    assert image.getpixel((4, 3)) == (0, 0, 255)


# ---------- настройки и тексты ----------

def _all_texts():
    for name, text in MESSAGES.items():
        # подпись поля, которого на macOS нет; «Windows» как «окна»; тексты про NVIDIA, которых на Mac не увидеть
        if name not in ("web.device_default", "web.cat_windows"):
            yield text
    for section in SCHEMA:
        yield section.title
        if section.description:
            yield section.description
        for field in section.fields:
            yield field.label
            if field.help:
                yield field.help
            yield from (label for _, label in field.options if isinstance(label, T))


@pytest.mark.parametrize("language", ["ru", "uk", "en"])
def test_texts_do_not_mention_windows_things(language):
    set_language(language)
    try:
        for text in _all_texts():
            rendered = tr(text)
            assert not re.search(r"\b(трей|трее|трея|треї|tray|ПК|PC|Windows|CUDA|Win)\b", rendered), rendered
    finally:
        set_language("ru")


def test_output_device_cannot_be_chosen():
    assert "device" not in DEFAULTS["audio"]


def test_whisper_defaults_fit_the_machine():
    whisper = next(s for s in SCHEMA if s.key == "whisper")
    devices = {value for value, _ in next(f for f in whisper.fields if f.key == "device").options}
    assert DEFAULTS["whisper"]["device"] in devices
    assert DEFAULTS["whisper"]["device"] == ("mlx" if HAS_MLX else "cpu")
    assert "cuda" not in devices


# ---------- подбор модели ----------

M_CHIP = Hardware(cpu="Apple M2", cores=8, fast_cores=4, ram_gb=16.0, disk_free_gb=100.0, mlx=True)
INTEL = Hardware(cpu="Intel Core i7", cores=6, fast_cores=6, ram_gb=16.0, disk_free_gb=100.0, avx2=True)


def test_apple_gpu_is_chosen_first():
    rungs = autosetup.ladder(M_CHIP)
    assert (rungs[0].model, rungs[0].device) == ("large-v3-turbo", "mlx") and "cuda" not in {r.device for r in rungs}
    assert autosetup.ladder(M_CHIP, small_only=True)[0].device == "mlx"
    assert {r.device for r in autosetup.ladder(INTEL)} == {"cpu"}


def test_apple_gpu_falls_back_to_cpu():
    first = autosetup.ladder(M_CHIP)[0]
    assert [r.device for r in autosetup.load_plan(first, M_CHIP, first)] == ["mlx", "cpu"]


def test_default_setup_is_not_nagged_about(tmp_path):
    setup = autosetup.SetupFile(tmp_path / "setup.json")
    assert autosetup.offer_reason(DEFAULTS, M_CHIP, setup) == ""
    assert autosetup.answers_possible(autosetup.Rung.of(DEFAULTS), None)


def test_mlx_models_have_their_own_files(tmp_path, monkeypatch):
    monkeypatch.setattr(hardware, "models_dir", lambda: tmp_path)
    rung = autosetup.ladder(M_CHIP)[0]
    assert rung.files == "mlx:large-v3-turbo" and models.cached_path(rung.files) is None
    root = tmp_path / "models--mlx-community--whisper-large-v3-turbo"
    folder = root / "snapshots" / "abc"
    folder.mkdir(parents=True)
    (root / "refs").mkdir()
    (root / "refs" / "main").write_text("abc")
    (folder / "config.json").write_text("{}")
    assert models.cached_path(rung.files) is None  # веса ещё не скачались
    (folder / "weights.safetensors").write_bytes(b"0")
    assert models.cached_path(rung.files) == folder


def test_hardware_is_detected():
    hw = hardware.detect()
    assert hw.cpu and hw.cores >= hw.fast_cores >= 1 and hw.ram_gb > 1 and hw.mlx == HAS_MLX and not hw.cuda


# ---------- окно встречи Teams ----------

def test_meeting_window(monkeypatch):
    main = (1, "Calendar | Microsoft Teams", (0, 0, 1400, 900), True)
    small = (2, "Compact view | Екологія | Microsoft Teams", (0, 0, 280, 200), True)
    meeting = (3, "Екологія (лекція) | Microsoft Teams", (0, 0, 1200, 800), True)
    monkeypatch.setattr(capture_macos, "teams_windows", lambda: [main, small, meeting])
    assert lecture.find_meeting_window() == (3, False) and lecture.meeting_name() == "Екологія"
    monkeypatch.setattr(capture_macos, "teams_windows", lambda: [main, (*meeting[:3], False)])
    assert lecture.find_meeting_window() == (None, True)
    monkeypatch.setattr(capture_macos, "teams_windows", lambda: [main])
    assert lecture.find_meeting_window() == (None, False) and lecture.meeting_name() == ""


# ---------- токен группы ----------

def test_token_file_is_private(tmp_path):
    path = tmp_path / "telegram.dat"
    data = {"server": "https://bot.example.com", "device_token": "sod_test"}
    Account(path).save(data)
    assert path.stat().st_mode & 0o077 == 0 and Account(path).get() == data
