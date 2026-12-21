"""Глобальные горячие клавиши через RegisterEventHotKey из Carbon: в отличие от остальных способов на macOS,
этому не нужны разрешения системы. Клавиши задаются по положению, поэтому работают и в русской раскладке."""

import ctypes
import logging
from collections.abc import Callable
from ctypes import byref, c_int32, c_uint32, c_ulong, c_void_p

from .i18n import msg

log = logging.getLogger(__name__)

carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
carbon.GetApplicationEventTarget.restype = c_void_p


def _four_cc(code: str) -> int:
    return int.from_bytes(code.encode(), "big")


K_EVENT_CLASS_KEYBOARD = _four_cc("keyb")
K_EVENT_HOT_KEY_PRESSED = 5
K_EVENT_PARAM_DIRECT_OBJECT = _four_cc("----")
TYPE_EVENT_HOT_KEY_ID = _four_cc("hkid")
SIGNATURE = _four_cc("SmOv")
EVENT_NOT_HANDLED = -9874  # eventNotHandledErr: передать нажатие следующему обработчику

CONTROL, OPTION, SHIFT, COMMAND = 0x1000, 0x0800, 0x0200, 0x0100
MODIFIERS = {
    "ctrl": CONTROL, "control": CONTROL, "alt": OPTION, "option": OPTION, "opt": OPTION, "shift": SHIFT,
    "cmd": COMMAND, "command": COMMAND, "win": COMMAND,
}
KEYS = {
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14,
    "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22, "5": 23, "9": 25, "7": 26, "8": 28, "0": 29,
    "o": 31, "u": 32, "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    "up": 126, "down": 125, "left": 123, "right": 124, "space": 49, "enter": 36, "esc": 53, "tab": 48,
    "pageup": 116, "pagedown": 121, "home": 115, "end": 119, "insert": 114, "delete": 117,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101, "f10": 109,
    "f11": 103, "f12": 111, "f13": 105, "f14": 107, "f15": 113, "f16": 106, "f17": 64, "f18": 79, "f19": 80, "f20": 90,
}


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [("event_class", c_uint32), ("event_kind", c_uint32)]


class _EventHotKeyID(ctypes.Structure):
    _fields_ = [("signature", c_uint32), ("id", c_uint32)]


_HANDLER = ctypes.CFUNCTYPE(c_int32, c_void_p, c_void_p, c_void_p)

carbon.RegisterEventHotKey.argtypes = [c_uint32, c_uint32, _EventHotKeyID, c_void_p, c_uint32, ctypes.POINTER(c_void_p)]
carbon.UnregisterEventHotKey.argtypes = [c_void_p]
carbon.InstallEventHandler.argtypes = [c_void_p, _HANDLER, c_ulong, ctypes.POINTER(_EventTypeSpec), c_void_p,
                                       ctypes.POINTER(c_void_p)]
carbon.RemoveEventHandler.argtypes = [c_void_p]
carbon.GetEventParameter.argtypes = [c_void_p, c_uint32, c_uint32, c_void_p, c_ulong, c_void_p, c_void_p]


def parse_hotkey(combo: str) -> tuple[int, int]:
    *mods, key = [part.strip().lower() for part in combo.split("+")]
    modifiers = 0
    for mod in mods:
        if mod not in MODIFIERS:
            raise ValueError(msg("error.hotkey_modifier", mod=mod))
        modifiers |= MODIFIERS[mod]
    if key in KEYS:
        return modifiers, KEYS[key]
    raise ValueError(msg("error.hotkey_key", key=key))


class HotkeyListener:
    """Регистрирует сочетания и вызывает on_hotkey(имя).

    Отдельный поток не нужен и не подойдёт: Carbon доставляет нажатия в цикл событий главного потока, где уже
    работает Qt. Поэтому start() и stop() вызываются из GUI-потока; join() оставлен ради общего с Windows интерфейса.
    """

    def __init__(self, bindings: dict[str, str], on_hotkey: Callable[[str], None], first_id: int = 1):
        """first_id — с какого номера регистрировать сочетания: слушателей может быть два, и номера у них разные."""
        self._bindings = bindings
        self._first_id = first_id
        self._on_hotkey = on_hotkey
        self._names: dict[int, str] = {}
        self._refs: list[c_void_p] = []
        self._handler_ref = c_void_p()
        self._handler = _HANDLER(self._on_event)  # ссылка нужна, пока обработчик установлен

    def _on_event(self, _call, event, _user_data) -> int:
        hotkey = _EventHotKeyID()
        status = carbon.GetEventParameter(event, K_EVENT_PARAM_DIRECT_OBJECT, TYPE_EVENT_HOT_KEY_ID, None,
                                          ctypes.sizeof(hotkey), None, byref(hotkey))
        if status == 0 and hotkey.signature == SIGNATURE and hotkey.id in self._names:
            self._on_hotkey(self._names[hotkey.id])
            return 0
        return EVENT_NOT_HANDLED  # сочетание другого слушателя

    def start(self) -> None:
        target = carbon.GetApplicationEventTarget()
        spec = _EventTypeSpec(K_EVENT_CLASS_KEYBOARD, K_EVENT_HOT_KEY_PRESSED)
        carbon.InstallEventHandler(target, self._handler, 1, byref(spec), None, byref(self._handler_ref))
        for hotkey_id, (name, combo) in enumerate(self._bindings.items(), start=self._first_id):
            if not combo:
                continue
            try:
                modifiers, key = parse_hotkey(combo)
            except ValueError as e:
                log.warning("Горячая клавиша %s: %s", name, e)
                continue
            ref = c_void_p()
            if carbon.RegisterEventHotKey(key, modifiers, _EventHotKeyID(SIGNATURE, hotkey_id), target, 0, byref(ref)):
                log.warning("Сочетание %s (%s) уже занято другой программой", combo, name)
            else:
                self._names[hotkey_id] = name
                self._refs.append(ref)

    def stop(self) -> None:
        for ref in self._refs:
            carbon.UnregisterEventHotKey(ref)
        self._refs.clear()
        self._names.clear()
        if self._handler_ref:
            carbon.RemoveEventHandler(self._handler_ref)
            self._handler_ref = c_void_p()

    def join(self, timeout: float | None = None) -> None:
        pass
