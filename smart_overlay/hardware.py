"""Что за ПК: видеокарта NVIDIA и свободная видеопамять, процессор, память, место на диске — для autosetup.py.

Без новых зависимостей: CTranslate2 (он и будет распознавать), nvml.dll из драйвера и функции Windows. Любая ошибка
определения — «неизвестно» (None), а не сбой: программа обязана запуститься на любом ПК.

Проверить, что увидит программа на чужом ПК: переменная SMART_OVERLAY_HARDWARE с JSON полей Hardware, например
{"cuda_types": [], "gpu": "", "cores": 4, "ram_gb": 8}.
"""

import ctypes
import json
import logging
import os
import shutil
import struct
import subprocess
import sys
from ctypes import wintypes
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path

from .config import HAS_MLX

log = logging.getLogger(__name__)

OVERRIDE_ENV = "SMART_OVERLAY_HARDWARE"
CUBLAS = "cublas64_12.dll"
MB, GB = 2**20, 2**30


@dataclass(frozen=True)
class Hardware:
    """None — не удалось узнать."""

    gpu: str = ""  # видеокарта NVIDIA, на которой работает CUDA
    cuda_types: tuple[str, ...] = ()  # точности, которые она умеет; пусто — CUDA нет
    cublas: bool = False  # библиотека cuBLAS на месте: без неё CUDA не посчитает ничего
    vram_total_mb: int | None = None
    vram_free_mb: int | None = None
    cpu: str = ""
    cores: int | None = None  # физические ядра, все
    fast_cores: int | None = None  # из них быстрые (P); у обычных процессоров — все
    avx2: bool | None = None
    ram_gb: float | None = None
    disk_free_gb: float | None = None
    on_battery: bool | None = None
    mlx: bool = False  # видеокарта Apple Silicon
    other_gpus: tuple[str, ...] = ()  # AMD и Intel: распознавать на них пока нельзя, но человеку это надо сказать

    @property
    def cuda(self) -> bool:
        return bool(self.cuda_types) and self.cublas

    @property
    def strength(self) -> float | None:
        """Ядра «в пересчёте на быстрые»: медленные (E) считают в разы хуже, и ноутбук 2P+8E — это не 10 ядер."""
        if self.cores is None:
            return None
        fast = self.fast_cores if self.fast_cores is not None else self.cores
        return fast + (self.cores - fast) / 3

    def fingerprint(self) -> dict:
        """То, от чего зависит подбор и что не меняется само по себе (свободная память меняется)."""
        return {"gpu": self.gpu if self.cuda else "", "cpu": self.cpu, "cores": self.cores,
                "ram_gb": round(self.ram_gb) if self.ram_gb is not None else None}


def threads(hw: Hardware) -> int:
    """Потоков для распознавания на процессоре: пару ядер оставляем Teams и самой программе."""
    cores = hw.fast_cores or hw.cores or (os.cpu_count() or 4) // 2
    return max(2, min(cores - 1 if cores <= 4 else cores - 2, 8))


# ---------- отдельные проверки ----------

def _attempt(probe, default=None):
    try:
        return probe()
    except Exception as e:  # noqa: BLE001 — что бы ни случилось, это только «неизвестно»
        log.info("Железо: %s — не узнать (%s)", probe.__name__.strip("_"), e)
        return default


def _cuda_types() -> tuple[str, ...]:
    import ctranslate2

    if not ctranslate2.get_cuda_device_count():
        return ()
    return tuple(sorted(ctranslate2.get_supported_compute_types("cuda")))


def _cublas() -> bool:
    folders = [Path(p) for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    try:
        import nvidia

        folders += [bin_dir for base in nvidia.__path__ for bin_dir in Path(base).glob("*/bin")]
    except ImportError:
        pass
    return any((folder / CUBLAS).is_file() for folder in folders)


class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


def _nvml() -> tuple[str, int, int]:
    """(название, всего МБ, свободно МБ) самой большой видеокарты NVIDIA."""
    nvml = ctypes.WinDLL("nvml.dll", winmode=0x800)  # только из System32: туда её кладёт драйвер
    if nvml.nvmlInit_v2():
        raise OSError("nvmlInit")
    try:
        count = ctypes.c_uint()
        if nvml.nvmlDeviceGetCount_v2(ctypes.byref(count)):
            raise OSError("nvmlDeviceGetCount")
        found = []
        for index in range(count.value):
            device, memory, name = ctypes.c_void_p(), _NvmlMemory(), ctypes.create_string_buffer(96)
            if (nvml.nvmlDeviceGetHandleByIndex_v2(index, ctypes.byref(device))
                    or nvml.nvmlDeviceGetMemoryInfo(device, ctypes.byref(memory))):
                continue
            nvml.nvmlDeviceGetName(device, name, len(name))
            found.append((memory.total // MB, memory.free // MB, name.value.decode(errors="replace")))
        total, free, title = max(found)
        return title, int(total), int(free)
    finally:
        nvml.nvmlShutdown()


def _nvidia_smi() -> tuple[str, int, int]:
    reply = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=5, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    rows = [line.rsplit(",", 2) for line in reply.stdout.strip().splitlines()]
    total, free, name = max((int(total), int(free), name.strip()) for name, total, free in rows)
    return name, total, free


def _cores() -> tuple[int, int]:
    """(физических ядер, из них быстрых) — GetLogicalProcessorInformationEx."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    size = wintypes.DWORD()
    kernel32.GetLogicalProcessorInformationEx(0, None, ctypes.byref(size))  # RelationProcessorCore
    buffer = ctypes.create_string_buffer(size.value)
    if not kernel32.GetLogicalProcessorInformationEx(0, buffer, ctypes.byref(size)):
        raise OSError("GetLogicalProcessorInformationEx")
    classes, offset = [], 0
    while offset < size.value:
        _relation, length, _flags, efficiency = struct.unpack_from("<IIBB", buffer.raw, offset)
        classes.append(efficiency)
        offset += length
    return len(classes), classes.count(max(classes))


def _avx2() -> bool:
    return bool(ctypes.WinDLL("kernel32").IsProcessorFeaturePresent(40))  # PF_AVX2_INSTRUCTIONS_AVAILABLE


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("length", wintypes.DWORD), ("load", wintypes.DWORD)] + [
        (name, ctypes.c_ulonglong) for name in ("total", "free", "total_page", "free_page", "total_virtual",
                                                "free_virtual", "free_extended")]


def _ram() -> float:
    status = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
    if not ctypes.WinDLL("kernel32").GlobalMemoryStatusEx(ctypes.byref(status)):
        raise OSError("GlobalMemoryStatusEx")
    return status.total / GB


def _on_battery() -> bool | None:
    status = (ctypes.c_ubyte * 12)()
    if not ctypes.WinDLL("kernel32").GetSystemPowerStatus(ctypes.byref(status)):
        raise OSError("GetSystemPowerStatus")
    return {0: True, 1: False}.get(status[0])


def _cpu_name() -> str:
    import winreg

    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
        return " ".join(str(winreg.QueryValueEx(key, "ProcessorNameString")[0]).split())


def _display_names() -> list[str]:
    import winreg

    names = []
    path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            number = winreg.EnumKey(root, index)
            if not number.isdigit():
                continue
            try:
                with winreg.OpenKey(root, number) as key:
                    names.append(str(winreg.QueryValueEx(key, "DriverDesc")[0]))
            except OSError:
                continue
    return list(dict.fromkeys(names))


def models_dir() -> Path:
    from huggingface_hub.constants import HF_HUB_CACHE

    return Path(HF_HUB_CACHE)


def _disk_free() -> float:
    folder = models_dir()
    while not folder.exists():
        folder = folder.parent
    return shutil.disk_usage(folder).free / GB


# ---------- всё вместе ----------

def detect() -> Hardware:
    """Около секунды в первый раз (загружается CTranslate2), потом — мгновенно."""
    if sys.platform == "darwin":
        return _detect_mac()
    types = _attempt(_cuda_types, ())
    name, total, free = (_attempt(_nvml) or _attempt(_nvidia_smi) or ("", None, None)) if types else ("", None, None)
    cores, fast = _attempt(_cores) or (None, None)
    hw = Hardware(
        gpu=name or ("NVIDIA" if types else ""), cuda_types=types, cublas=bool(types) and _attempt(_cublas, False),
        vram_total_mb=total, vram_free_mb=free, cpu=_attempt(_cpu_name, ""), cores=cores, fast_cores=fast,
        avx2=_attempt(_avx2), ram_gb=_attempt(_ram), disk_free_gb=_attempt(_disk_free), on_battery=_attempt(_on_battery),
        other_gpus=tuple(n for n in _attempt(_display_names, []) if "nvidia" not in n.lower()
                         and any(v in n.lower() for v in ("amd", "radeon", "intel"))))
    hw = _overridden(hw)
    log.info("Железо: %s", asdict(hw))
    return hw


def _detect_mac() -> Hardware:
    from . import macos

    cores, fast = _attempt(macos.cores) or (None, None)
    hw = _overridden(Hardware(
        cpu=_attempt(macos.cpu_name, ""), cores=cores, fast_cores=fast, avx2=_attempt(macos.avx2), ram_gb=_attempt(macos.ram),
        disk_free_gb=_attempt(_disk_free), on_battery=_attempt(macos.on_battery), mlx=HAS_MLX))
    log.info("Железо: %s", asdict(hw))
    return hw


def _overridden(hw: Hardware) -> Hardware:
    raw = os.environ.get(OVERRIDE_ENV)
    if not raw:
        return hw
    try:
        known = {f.name for f in fields(Hardware)}
        values = {k: tuple(v) if isinstance(v, list) else v for k, v in json.loads(raw).items() if k in known}
        log.warning("Железо подменено переменной %s", OVERRIDE_ENV)
        return replace(hw, **values)
    except (ValueError, AttributeError, TypeError):
        log.exception("Не разобрать %s", OVERRIDE_ENV)
        return hw
