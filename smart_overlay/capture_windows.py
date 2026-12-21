"""Захват системного звука на Windows (WASAPI loopback)."""

import logging
import queue

import numpy as np
import pyaudiowpatch as pyaudio
import soxr

log = logging.getLogger(__name__)


def list_loopback_devices() -> list[dict]:
    pa = pyaudio.PyAudio()
    try:
        return list(pa.get_loopback_device_info_generator())
    finally:
        pa.terminate()


class LoopbackCapture:
    """Пишет то, что играет на ПК, и отдаёт моно-звук float32 с частотой sample_rate."""

    def __init__(self, device_hint: str = "", sample_rate: int = 16000):
        self._pa = pyaudio.PyAudio()
        self.device = self._find_device(device_hint)
        self._channels = self.device["maxInputChannels"]
        rate = int(self.device["defaultSampleRate"])
        self._resampler = soxr.ResampleStream(rate, sample_rate, 1, dtype="float32")
        self._chunks: queue.Queue[bytes] = queue.Queue()
        self._stream = self._pa.open(
            format=pyaudio.paFloat32,
            channels=self._channels,
            rate=rate,
            input=True,
            input_device_index=self.device["index"],
            frames_per_buffer=rate // 20,
            stream_callback=self._on_audio,
            start=False,
        )
        log.info("Захват звука: %s (%d Гц, %d кан.)", self.device["name"], rate, self._channels)

    def _find_device(self, hint: str) -> dict:
        if not hint:
            return self._pa.get_default_wasapi_loopback()
        for device in self._pa.get_loopback_device_info_generator():
            if hint.lower() in device["name"].lower():
                return device
        raise RuntimeError(
            f"Не найдено устройство, в имени которого есть «{hint}». "
            "Список устройств: python -m smart_overlay --list-devices"
        )

    def _on_audio(self, data, frame_count, time_info, status):
        self._chunks.put(data)
        return None, pyaudio.paContinue

    def start(self) -> None:
        self._stream.start_stream()

    def read(self, timeout: float) -> np.ndarray | None:
        """Следующий кусок звука или None, если за timeout ничего не пришло (на ПК ничего не играет)."""
        try:
            data = self._chunks.get(timeout=timeout)
        except queue.Empty:
            return None
        audio = np.frombuffer(data, dtype=np.float32).reshape(-1, self._channels).mean(axis=1)
        return self._resampler.resample_chunk(audio)

    def close(self) -> None:
        self._stream.stop_stream()
        self._stream.close()
        self._pa.terminate()
