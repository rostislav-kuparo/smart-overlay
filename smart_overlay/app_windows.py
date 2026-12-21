"""Окна настроек и истории (Edge в режиме приложения): найти уже открытое, поднять его, закрыть при выходе.

Окно ищется по заголовку, который задаёт сама страница («Smart Overlay — настройки» на любом из языков интерфейса),
и только среди окон процесса msedge.exe — окна самой программы (строка состояния, ответы) называются похоже.
"""

import ctypes
import logging
import sys
from ctypes import wintypes

from .i18n import MESSAGES

log = logging.getLogger(__name__)

if sys.platform == "win32":
    # Свои экземпляры библиотек: типы аргументов, заданные здесь, не влияют на вызовы из других модулей
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    _HWND = wintypes.HWND
    for name, args in {
        "GetWindowTextLengthW": [_HWND], "GetWindowTextW": [_HWND, wintypes.LPWSTR, ctypes.c_int],
        "GetWindowThreadProcessId": [_HWND, ctypes.POINTER(wintypes.DWORD)], "IsWindowVisible": [_HWND],
        "IsIconic": [_HWND], "ShowWindow": [_HWND, ctypes.c_int], "SetForegroundWindow": [_HWND],
        "SetWindowPos": [_HWND, _HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT],
        "PostMessageW": [_HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
    }.items():
        getattr(user32, name).argtypes = args
    user32.GetForegroundWindow.restype = _HWND
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _ENUM_PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SW_RESTORE = 9
WM_CLOSE = 0x0010
HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
SWP_NOMOVE, SWP_NOSIZE = 0x0002, 0x0001

PREFIX = "Smart Overlay"  # так страница называется, пока не загрузилась
SETTINGS_TITLES = tuple(MESSAGES["web.title"])
HISTORY_TITLES = tuple(MESSAGES["web.history_title"])
SETUP_TITLES = tuple(MESSAGES["web.su_title_window"])


def _title(hwnd: int) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


def _process_path(hwnd: int) -> str:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buffer))
        return buffer.value if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)) else ""
    finally:
        kernel32.CloseHandle(handle)


def find(titles: tuple[str, ...] | None = None) -> list[int]:
    """Видимые окна Edge с нашей страницей: с одним из заголовков titles или (None) любые «Smart Overlay…»."""
    if sys.platform != "win32":  # запасной браузер на Mac закрывает settings_server.stop()
        return []
    found: list[int] = []

    def visit(hwnd, _):
        if user32.IsWindowVisible(hwnd):
            title = _title(hwnd)
            matches = title.startswith(PREFIX) if titles is None else any(title.startswith(t) for t in titles)
            if matches and _process_path(hwnd).lower().endswith("msedge.exe"):
                found.append(hwnd)
        return True

    try:
        user32.EnumWindows(_ENUM_PROC(visit), 0)
    except OSError:
        log.exception("Не удалось перечислить окна")
    return found


def focus(hwnd: int) -> None:
    """Разворачивает окно и выводит его на передний план."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    # Windows не даёт фоновой программе забрать фокус — временно «пристёгиваемся» к активному окну
    foreground = user32.GetForegroundWindow()
    current = kernel32.GetCurrentThreadId()
    other = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    attached = bool(other and other != current and user32.AttachThreadInput(current, other, True))
    try:
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(current, other, False)


def close_all() -> None:
    """Закрывает окна настроек и истории — при выходе из программы."""
    for hwnd in find():
        user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
