"""Глобальные горячие клавиши — работают, даже когда фокус в другой программе. Реализация своя для каждой системы."""

import sys

if sys.platform == "darwin":
    from .hotkeys_macos import HotkeyListener, parse_hotkey
else:
    from .hotkeys_windows import HotkeyListener, parse_hotkey

__all__ = ["HotkeyListener", "parse_hotkey", "pretty_hotkey"]

MAC_SYMBOLS = {
    "ctrl": "⌃", "control": "⌃", "alt": "⌥", "option": "⌥", "opt": "⌥", "shift": "⇧", "cmd": "⌘", "command": "⌘",
    "win": "⌘", "up": "↑", "down": "↓", "left": "←", "right": "→",
}


def pretty_hotkey(combo: str) -> str:
    """ctrl+alt+m → Ctrl+Alt+M, на Mac — ⌃⌥M"""
    parts = [part for part in combo.split("+") if part]
    plain = [part.upper() if len(part) == 1 else part.capitalize() for part in parts]
    if sys.platform == "darwin":
        return "".join(MAC_SYMBOLS.get(part, shown) for part, shown in zip(parts, plain))
    return "+".join(plain)
