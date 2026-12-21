"""Мелочи, которые на macOS делаются не так, как на Windows: свойства процесса, железо, курсор, язык системы.

Звук, снимки экрана и окна Teams — в capture_macos.py, горячие клавиши — в hotkeys_macos.py.
"""

import platform
import subprocess

import AppKit
import Quartz
from Foundation import NSActivityUserInitiatedAllowingIdleSystemSleep, NSLocale, NSProcessInfo

GB = 2**30
_activity = None


def prepare_application() -> None:
    """В Dock значок Smart Overlay.app, а не Python; система не усыпляет программу, пока окна скрыты (App Nap)."""
    global _activity
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    _activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
        NSActivityUserInitiatedAllowingIdleSystemSleep, "Listening to system audio"
    )


def system_language() -> str:
    """Язык интерфейса при первом запуске: первый из языков системы, который знает программа."""
    for tag in NSLocale.preferredLanguages():
        if (language := tag.split("-")[0]) in ("ru", "uk", "en"):
            return language
    return "en"


def cursor_position() -> tuple[int, int]:
    """Курсор в тех же координатах, что и мониторы mss: пункты, начало — левый верхний угол основного монитора."""
    point = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return int(point.x), int(point.y)


def notify(title: str, text: str) -> None:
    """Уведомление через osascript: у Python и Electron без своей подписи прав на уведомления нет."""
    subprocess.Popen(
        ["/usr/bin/osascript", "-e", "on run argv",
         "-e", "display notification (item 2 of argv) with title (item 1 of argv)", "-e", "end run", title, text],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------- железо (для hardware.py) ----------

def _sysctl(name: str) -> str:
    return subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=5,
                          check=True).stdout.strip()


def cpu_name() -> str:
    return _sysctl("machdep.cpu.brand_string")


def cores() -> tuple[int, int]:
    """(физических ядер, из них быстрых)."""
    total = int(_sysctl("hw.physicalcpu"))
    try:
        return total, int(_sysctl("hw.perflevel0.physicalcpu"))
    except (subprocess.CalledProcessError, ValueError):  # Intel: все ядра одинаковые
        return total, total


def ram() -> float:
    return int(_sysctl("hw.memsize")) / GB


def avx2() -> bool | None:
    if platform.machine() == "arm64":  # там NEON, и CTranslate2 его использует
        return None
    return _sysctl("hw.optional.avx2_0") == "1"


def on_battery() -> bool:
    reply = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=5, check=True)
    return "'Battery Power'" in reply.stdout
