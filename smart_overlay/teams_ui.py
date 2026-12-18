"""Кнопки встречи Teams через Windows UI Automation: войти (микрофон и камера выключены) и выйти.

UI Automation берётся из .NET, который есть в каждой Windows, через PowerShell — без лишних библиотек Python.
Ищем только в окне встречи (не в главном окне Teams) и только по точным названиям кнопок на русском,
украинском, английском и немецком. Если подходящей кнопки нет — ничего не нажимаем: лучше попросить человека,
чем нажать не то.
"""

import base64
import json
import logging
import re
import subprocess
from dataclasses import dataclass

from . import lecture

log = logging.getLogger(__name__)

TIMEOUT_S = 20

# Окна Teams: заголовок, хэндл, кнопки и переключатели с названием и состоянием
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$A = [System.Windows.Automation.AutomationElement]
$CT = [System.Windows.Automation.ControlType]
$procs = @(Get-Process ms-teams, teams -ErrorAction SilentlyContinue | ForEach-Object Id)
$isWindow = New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::Window)
$isControl = New-Object System.Windows.Automation.OrCondition(
  (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::Button)),
  (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::CheckBox)),
  (New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $CT::MenuItem)))
$action = '__ACTION__'; $target = '__TARGET__'; $handle = [int64]'__HANDLE__'
$result = @()
foreach ($w in $A::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $isWindow)) {
  if ($procs -notcontains $w.Current.ProcessId) { continue }
  $hwnd = [int64]$w.Current.NativeWindowHandle
  if ($action -eq 'press' -and $hwnd -ne $handle) { continue }
  foreach ($c in $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, $isControl)) {
    $name = $c.Current.Name
    if (-not $name -or -not $c.Current.IsEnabled) { continue }
    $toggle = ''
    $p = $null
    if ($c.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$p)) { $toggle = [string]$p.Current.ToggleState }
    if ($action -eq 'press') {
      if ($name -ne $target) { continue }
      $q = $null
      if ($c.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$q)) { $q.Invoke() }
      elseif ($p) { $p.Toggle() }
      else { continue }
      $result += @{ pressed = $name }
      break
    }
    $result += @{ window = $hwnd; title = $w.Current.Name; name = $name; toggle = $toggle }
  }
  if ($action -eq 'press') { break }
}
ConvertTo-Json -Compress -InputObject @($result)
"""


# Где в окне встречи показывают демонстрацию: окно и кандидаты — подписанные области и большие картинки
_SHARE_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$A = [System.Windows.Automation.AutomationElement]
$w = $A::FromHandle([IntPtr]__HANDLE__)
$win = $w.Current.BoundingRectangle
$out = @(,@('window', '', $win.X, $win.Y, $win.Width, $win.Height))
foreach ($e in $w.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)) {
  $r = $e.Current.BoundingRectangle
  if ($r.IsEmpty -or $r.Width * $r.Height -lt $win.Width * $win.Height * 0.05) { continue }
  $kind = $e.Current.ControlType.ProgrammaticName
  $n = $e.Current.Name
  if ($kind -eq 'ControlType.Image' -or ($n -and $n -match '__PATTERN__')) { $out += ,@($kind, $n, $r.X, $r.Y, $r.Width, $r.Height) }
}
ConvertTo-Json -Compress -Depth 3 -InputObject $out
"""
# Подписи областей демонстрации (видел в Teams): экран — «Общий контент от пользователя …»,
# PowerPoint — «Представление общего содержимого» и внутри «Текущий слайд: слайд 2» с картинкой слайда
SHARE_RE = re.compile(r"общ\w* (контент|содержим)|спільн\w* (вміст|контент)|shared content|content (shared|from|by)"
                      r"|geteilte\w* inhalt|freigegebene\w* inhalt", re.I)
SLIDE_RE = re.compile(r"(текущий|поточний|current) слайд|current slide|aktuelle folie", re.I)
SHARE_PATTERN = "общ|спільн|shared|content|слайд|slide|geteilt|freigegeben|folie"  # грубый отбор в PowerShell, точный — в Python
MIN_SHARE_SHARE = 0.15  # область меньше этой доли окна — это не демонстрация (плитка, значок)


@dataclass(frozen=True)
class Control:
    window: int
    title: str
    name: str
    toggle: str = ""  # "On" | "Off" | "" — у кнопок без состояния


def _run(action: str, target: str = "", handle: int = 0) -> list[dict]:
    script = (_SCRIPT.replace("__ACTION__", action).replace("__TARGET__", target.replace("'", "''"))
              .replace("__HANDLE__", str(int(handle))))
    text = _powershell(script)
    data = json.loads(text) if text else []
    return data if isinstance(data, list) else [data]


def _powershell(script: str, timeout: float = TIMEOUT_S) -> str:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    done = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if done.returncode != 0:
        raise RuntimeError(done.stderr.strip()[-500:] or f"PowerShell: код {done.returncode}")
    return done.stdout.strip()


def share_bounds(hwnd: int, timeout: float = TIMEOUT_S) -> tuple[tuple[float, float, float, float], bool] | None:
    """Область демонстрации в окне встречи: (доли окна x0, y0, x1, y1; точно ли это сам слайд). None — не показывают."""
    script = _SHARE_SCRIPT.replace("__HANDLE__", str(int(hwnd))).replace("__PATTERN__", SHARE_PATTERN)
    text = _powershell(script, timeout)
    return pick_share(json.loads(text)) if text else None


def _inside(inner: list, outer: list) -> bool:
    x, y, w, h = inner[2:6]
    ox, oy, ow, oh = outer[2:6]
    return x >= ox - 2 and y >= oy - 2 and x + w <= ox + ow + 2 and y + h <= oy + oh + 2


def pick_share(items: list[list]) -> tuple[tuple[float, float, float, float], bool] | None:
    """[["window", "", x, y, w, h], [тип, название, x, y, w, h], …] → (доли окна, точно ли слайд).

    Картинка слайда PowerPoint точнее всего; иначе «текущий слайд»; иначе вся область демонстрации экрана.
    Картинки вне демонстрации (камера, аватары) не берём.
    """
    if not items or items[0][0] != "window":
        return None
    window, rest = items[0], items[1:]
    _, _, wx, wy, ww, wh = window
    if ww <= 0 or wh <= 0:
        return None
    big = [r for r in rest if r[4] * r[5] >= ww * wh * MIN_SHARE_SHARE]
    shares = [r for r in big if SHARE_RE.search(r[1] or "") or SLIDE_RE.search(r[1] or "")]
    if not shares:
        return None
    images = [r for r in big if r[0] == "ControlType.Image" and any(_inside(r, s) for s in shares)]
    slides = [r for r in shares if SLIDE_RE.search(r[1] or "")]
    if images:
        best, exact = max(images, key=lambda r: r[4] * r[5]), True
    elif slides:
        best, exact = min(slides, key=lambda r: r[4] * r[5]), False  # самая тесная рамка вокруг слайда
    else:
        best, exact = max(shares, key=lambda r: r[4] * r[5]), False
    _, _, x, y, w, h = best
    clamp = lambda v: min(1.0, max(0.0, v))  # noqa: E731
    return (clamp((x - wx) / ww), clamp((y - wy) / wh), clamp((x + w - wx) / ww), clamp((y + h - wy) / wh)), exact


def scan() -> list[Control]:
    """Кнопки и переключатели в окнах встречи Teams (главное окно — календарь, чаты — не трогаем)."""
    return [Control(int(item["window"]), item["title"], item["name"], item.get("toggle") or "")
            for item in _run("scan") if lecture.is_meeting_title(item.get("title", ""))]


def press(control: Control) -> bool:
    """Нажимает кнопку с этим точным названием в этом окне. False — её там уже нет."""
    return bool(_run("press", control.name, control.window))


# ---------- что нажимать: решается по названиям, без Windows (проверяется тестами) ----------

JOIN_RE = re.compile(r"^(join now|join|jetzt teilnehmen|teilnehmen|присоединиться( сейчас)?|приєднатися( зараз)?|приєднатись( зараз)?)$", re.I)
LEAVE_RE = re.compile(r"^(leave|verlassen|покинуть|выйти|вийти|покинути|залишити)(\s*\(ctrl\+shift\+h\))?$", re.I)
MIC_RE = re.compile(r"микрофон|мікрофон|microphone|mikrofon|\bmic\b|\bаудио\b", re.I)
CAMERA_RE = re.compile(r"камер|camera|kamera|video|видео|відео", re.I)
# Кнопка, которая ВЫключает (значит, сейчас включено)
TURN_OFF_RE = re.compile(r"(turn (\w+ )?off|^mute|ausschalten|deaktivieren|stummschalten|выключить|отключить|вимкнути|відключити|вимкнути звук|выключить звук)", re.I)
TURN_ON_RE = re.compile(r"(turn on|unmute|einschalten|(?<!de)aktivieren|stummschaltung aufheben|включить|увімкнути|ввімкнути)", re.I)


def _device(name: str) -> str:
    if "," in name or len(name) > 60:  # плитки участников: «Имя, уведомления отключены, …»
        return ""
    if MIC_RE.search(name):
        return "mic"
    if CAMERA_RE.search(name):
        return "camera"
    return ""


def unknown_language(hwnd: int) -> bool:
    """В окне встречи есть кнопки, но ни одной знакомой: Teams на языке, которого мы не знаем."""
    names = [c.name.strip() for c in scan() if c.window == hwnd]
    known = any(_device(n) or LEAVE_RE.match(n) or JOIN_RE.match(n) for n in names)
    return len(names) >= 5 and not known


def in_meeting(controls: list[Control]) -> bool | None:
    """Человек уже на встрече (а не на экране входа и не в отдельном окне чата). None — по кнопкам не понять."""
    if leave_button(controls) is not None:
        return True
    if not any(_device(c.name) for c in controls):
        return None
    return join_button(controls) is None and any(_device(c.name) == "mic" for c in controls)


def switches_to_press(controls: list[Control]) -> list[Control]:
    """Микрофон и камера, которые сейчас включены: переключатели в «On» и кнопки «Выключить …»."""
    found = []
    for control in controls:
        if not _device(control.name):
            continue
        if control.toggle == "On" and not TURN_ON_RE.search(control.name):
            found.append(control)
        elif not control.toggle and TURN_OFF_RE.search(control.name) and not TURN_ON_RE.search(control.name):
            found.append(control)
    return found


def join_button(controls: list[Control]) -> Control | None:
    return next((c for c in controls if JOIN_RE.match(c.name.strip())), None)


def leave_button(controls: list[Control]) -> Control | None:
    return next((c for c in controls if LEAVE_RE.match(c.name.strip())), None)
