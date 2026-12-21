"""Системный звук и снимки экрана на macOS через ScreenCaptureKit.

Обоим нужно одно разрешение: «Запись экрана и системного звука». Запрашивает его система при первом обращении.
"""

import logging
import os
import queue
import threading
import time
from collections.abc import Callable

import CoreMedia
import numpy as np
import objc
import Quartz
import ScreenCaptureKit as SCK
from Foundation import NSObject
from libdispatch import dispatch_queue_create
from PIL import Image

from .i18n import msg

log = logging.getLogger(__name__)

REPLY_TIMEOUT_S = 10
RESTART_EVERY_S = 5
ERROR_NO_PERMISSION = -3801  # SCStreamErrorUserDeclined
TEAMS_NAMES = ("microsoft teams", "msteams", "microsoft teams (work or school)", "microsoft teams classic")

# Чьи окна не попадают на снимки: сама программа и Electron, который рисует её окна (его добавляет electron_ui)
own_pids = {os.getpid()}


class _NoDisplay(Exception):
    """Активных мониторов нет: экран спит. Без монитора поток не создать, даже если нужен только звук."""


def _wait_for(call: Callable) -> tuple:
    """Вызывает функцию ScreenCaptureKit с completion handler и ждёт, что она вернёт."""
    done = threading.Event()
    reply: tuple = ()

    def handler(*args):
        nonlocal reply
        reply = args
        done.set()

    call(handler)
    if not done.wait(REPLY_TIMEOUT_S):
        raise TimeoutError("ScreenCaptureKit не отвечает")
    return reply


def _raise_for(error) -> None:
    if error is None:
        return
    if error.code() == ERROR_NO_PERMISSION:
        Quartz.CGRequestScreenCaptureAccess()  # система покажет запрос только в первый раз
        raise PermissionError(msg("error.screen_permission"))
    raise RuntimeError(str(error.localizedDescription()))


def _shareable_content():
    content, error = _wait_for(SCK.SCShareableContent.getShareableContentWithCompletionHandler_)
    _raise_for(error)
    return content


# ---------- звук ----------

def list_loopback_devices() -> list[dict]:
    """На macOS выбирать нечего: слышно всё, что играет в системе, на каком бы устройстве оно ни звучало."""
    return [{"name": "System audio (ScreenCaptureKit)"}]


def samples_from_buffer(sample_buffer) -> np.ndarray | None:
    """Достаёт из CMSampleBuffer моно-звук float32. Каналы лежат в буфере друг за другом, а не вперемежку."""
    block = CoreMedia.CMSampleBufferGetDataBuffer(sample_buffer)
    frames = CoreMedia.CMSampleBufferGetNumSamples(sample_buffer)
    if block is None or not frames:
        return None
    length = CoreMedia.CMBlockBufferGetDataLength(block)
    status, data = CoreMedia.CMBlockBufferCopyDataBytes(block, 0, length, None)
    if status:
        return None
    audio = np.frombuffer(data, dtype=np.float32)
    channels = len(audio) // frames
    return audio.reshape(channels, frames).mean(axis=0) if channels > 1 else audio


class _StreamReceiver(
    NSObject, protocols=[objc.protocolNamed("SCStreamOutput"), objc.protocolNamed("SCStreamDelegate")]
):
    capture = None

    def stream_didOutputSampleBuffer_ofType_(self, stream, sample_buffer, output_type):
        audio = samples_from_buffer(sample_buffer)
        if audio is not None:
            self.capture.on_audio(audio)

    def stream_didStopWithError_(self, stream, error):
        self.capture.on_stopped(error)


class LoopbackCapture:
    """Пишет то, что играет на Mac, и отдаёт моно-звук float32 с частотой sample_rate (8, 16, 24 или 48 кГц)."""

    def __init__(self, device_hint: str = "", sample_rate: int = 16000):
        self._sample_rate = sample_rate
        self._chunks: queue.Queue[np.ndarray] = queue.Queue()
        self._dispatch_queue = dispatch_queue_create(b"smart-overlay.audio", None)
        self._receiver = _StreamReceiver.alloc().init()
        self._receiver.capture = self
        self._stopped = threading.Event()
        self._retry_at = 0.0
        try:
            self._stream = self._open_stream()
        except _NoDisplay:
            self._stopped.set()  # запустим из read(), когда экран проснётся
        log.info("Захват звука: ScreenCaptureKit (%d Гц, моно)", sample_rate)

    def _open_stream(self):
        displays = _shareable_content().displays()
        if not displays:
            raise _NoDisplay
        content_filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingWindows_(displays[0], [])
        config = SCK.SCStreamConfiguration.alloc().init()
        config.setCapturesAudio_(True)
        config.setSampleRate_(self._sample_rate)
        config.setChannelCount_(1)
        config.setExcludesCurrentProcessAudio_(True)
        # Без видео поток не бывает — просим самое дешёвое
        config.setWidth_(2)
        config.setHeight_(2)
        config.setMinimumFrameInterval_(CoreMedia.CMTimeMake(1, 1))
        config.setShowsCursor_(False)
        stream = SCK.SCStream.alloc().initWithFilter_configuration_delegate_(content_filter, config, self._receiver)
        added, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(
            self._receiver, SCK.SCStreamOutputTypeAudio, self._dispatch_queue, None
        )
        if not added:
            _raise_for(error)
        return stream

    def on_audio(self, audio: np.ndarray) -> None:
        self._chunks.put(audio)

    def on_stopped(self, error) -> None:
        log.warning("Захват звука остановился: %s", error.localizedDescription() if error is not None else "")
        self._stopped.set()

    def start(self) -> None:
        if not self._stopped.is_set():
            _raise_for(_wait_for(self._stream.startCaptureWithCompletionHandler_)[0])

    def read(self, timeout: float) -> np.ndarray | None:
        """Следующий кусок звука или None, если за timeout ничего не пришло (на Mac ничего не играет)."""
        if self._stopped.is_set():
            self._restart()
        try:
            return self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None

    def _restart(self) -> None:
        """Система сама останавливает поток (сон, смена мониторов) — запускаем заново, пока не получится."""
        now = time.monotonic()
        if now < self._retry_at:
            return
        self._retry_at = now + RESTART_EVERY_S
        try:
            self._stream = self._open_stream()
            self._stopped.clear()
            self.start()
        except _NoDisplay:
            return
        except Exception as e:
            self._stopped.set()
            log.warning("Не удалось возобновить захват звука: %s", e)
            return
        log.info("Захват звука возобновлён")

    def close(self) -> None:
        if not self._stopped.is_set():
            _wait_for(self._stream.stopCaptureWithCompletionHandler_)


# ---------- снимки экрана ----------

def rgb_from_cgimage(image) -> Image.Image:
    """CGImage → картинка Pillow. Перерисовка приводит любой формат пикселей и цветовое пространство к sRGB."""
    width, height = Quartz.CGImageGetWidth(image), Quartz.CGImageGetHeight(image)
    context = Quartz.CGBitmapContextCreate(
        None, width, height, 8, 0, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB),
        Quartz.kCGImageAlphaNoneSkipLast,
    )
    Quartz.CGContextDrawImage(context, ((0, 0), (width, height)), image)
    redrawn = Quartz.CGBitmapContextCreateImage(context)
    data = Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(redrawn))
    return Image.frombytes("RGB", (width, height), bytes(data), "raw", "RGBX", Quartz.CGImageGetBytesPerRow(redrawn))


def grab_area(area: dict, max_side: int, hide_own_windows: bool) -> Image.Image:
    """Снимок области экрана {left, top, width, height} в пунктах macOS.

    Свои окна исключаем фильтром, а не только NSWindow.sharingType: ScreenCaptureKit на новых macOS sharingType
    не учитывает. Область может занимать несколько мониторов, поэтому снимок собирается по каждому из них.
    """
    content = _shareable_content()
    own = [app for app in content.applications() if app.processID() in own_pids] if hide_own_windows else []
    scale = max_side / max(area["width"], area["height"])
    canvas = None
    for display in content.displays():
        frame = display.frame()
        x, y = int(frame.origin.x) - area["left"], int(frame.origin.y) - area["top"]
        width, height = int(frame.size.width), int(frame.size.height)
        if x >= area["width"] or y >= area["height"] or x + width <= 0 or y + height <= 0:
            continue
        content_filter = SCK.SCContentFilter.alloc().initWithDisplay_excludingApplications_exceptingWindows_(
            display, own, []
        )
        pixels_per_point = min(scale, content_filter.pointPixelScale())
        config = SCK.SCStreamConfiguration.alloc().init()
        config.setWidth_(round(width * pixels_per_point))
        config.setHeight_(round(height * pixels_per_point))
        config.setShowsCursor_(False)
        image, error = _wait_for(
            lambda handler: SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
                content_filter, config, handler
            )
        )
        _raise_for(error)
        if canvas is None:
            canvas = Image.new(
                "RGB", (round(area["width"] * pixels_per_point), round(area["height"] * pixels_per_point))
            )
        canvas.paste(rgb_from_cgimage(image), (round(x * pixels_per_point), round(y * pixels_per_point)))
    if canvas is None:
        raise RuntimeError("Монитор не найден")
    return canvas


# ---------- окна Teams ----------

def teams_windows() -> list[tuple[int, str, tuple[int, int, int, int], bool]]:
    """Окна Teams: (номер, заголовок, (left, top, right, bottom) в пунктах, видно ли на экране).

    Заголовки чужих окон система отдаёт только вместе с разрешением на запись экрана — без него они пустые.
    """
    found = []
    options = Quartz.kCGWindowListOptionAll | Quartz.kCGWindowListExcludeDesktopElements
    for info in Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or ():
        if info.get("kCGWindowLayer") or str(info.get("kCGWindowOwnerName", "")).lower() not in TEAMS_NAMES:
            continue
        bounds = info["kCGWindowBounds"]
        left, top = int(bounds["X"]), int(bounds["Y"])
        found.append((int(info["kCGWindowNumber"]), str(info.get("kCGWindowName") or ""),
                      (left, top, left + int(bounds["Width"]), top + int(bounds["Height"])),
                      bool(info.get("kCGWindowIsOnscreen"))))
    return found


def capture_window(number: int) -> Image.Image | None:
    """Снимок одного окна, даже если его перекрывают другие; None — окна уже нет."""
    window = next((w for w in _shareable_content().windows() if w.windowID() == number), None)
    if window is None:
        return None
    content_filter = SCK.SCContentFilter.alloc().initWithDesktopIndependentWindow_(window)
    size, scale = content_filter.contentRect().size, content_filter.pointPixelScale()
    config = SCK.SCStreamConfiguration.alloc().init()
    config.setWidth_(round(size.width * scale))
    config.setHeight_(round(size.height * scale))
    config.setShowsCursor_(False)
    config.setIgnoreShadowsSingleWindow_(True)
    image, error = _wait_for(
        lambda handler: SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
            content_filter, config, handler))
    _raise_for(error)
    return rgb_from_cgimage(image) if image is not None else None
