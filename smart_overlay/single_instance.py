"""Замок «программа запущена»: вторая копия записывала бы ту же речь и отвечала на те же вопросы.

Отдельный модуль, а не часть __main__: при запуске python -m smart_overlay тот загружается под другим именем.
"""

import ctypes
import hashlib
import logging
import os

from .config import APP_DIR

log = logging.getLogger(__name__)

WAIT_OBJECT_0, WAIT_ABANDONED = 0x0, 0x80
_lock_handle = None  # замок держим, пока работает программа: Windows сама отпустит его, даже если процесс убили


def take_lock(name: str | None = None) -> bool:
    """Занимает замок «программа запущена»; False — его держит другая копия. Замок свой у каждой папки настроек."""
    global _lock_handle
    if os.name != "nt" or _lock_handle is not None:
        return True
    name = name or "Local\\SmartOverlay-" + hashlib.sha256(str(APP_DIR).lower().encode()).hexdigest()[:16]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        log.warning("Не удалось создать замок запуска: ошибка %s", ctypes.get_last_error())
        return True  # лучше запуститься без защиты, чем не запуститься вовсе
    if kernel32.WaitForSingleObject(handle, 0) in (WAIT_OBJECT_0, WAIT_ABANDONED):
        _lock_handle = handle
        return True
    kernel32.CloseHandle(handle)
    return False


def release_lock() -> None:
    """Отпускает замок раньше выхода: программа не смогла запуститься и только показывает ошибку."""
    global _lock_handle
    if _lock_handle is not None:
        kernel32 = ctypes.WinDLL("kernel32")
        for call in (kernel32.ReleaseMutex, kernel32.CloseHandle):
            call.argtypes = [ctypes.c_void_p]
            call(_lock_handle)
        _lock_handle = None
