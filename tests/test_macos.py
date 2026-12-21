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

from smart_overlay.capture_macos import _StreamReceiver, rgb_from_cgimage, samples_from_buffer
from smart_overlay.config import DEFAULTS, HAS_MLX, SCHEMA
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
        if name != "web.device_default":  # подпись поля выбора устройства, а на macOS этого поля нет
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
