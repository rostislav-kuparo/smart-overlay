"""Конспект урока: пока идёт запись, программа сохраняет слайды (снимок, когда картинка на экране сменилась),
распознанную речь с метками времени и важные моменты. После остановки из этого собирается конспект
(lecture_notes.py).

Всё пишется сразу в папку урока, в журнал events.jsonl (по строке на событие): если программа упадёт посреди урока,
слайды и текст не пропадут, а конспект можно собрать заново.

Время в журнале — секунды от начала записи. Формат журнала (schema 2) — в docs/bot-contract.md: по нему же записи
читает сервер бота.
"""

import ctypes
import ctypes.wintypes as wt
import io
import json
import logging
import os
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

import numpy as np
from PIL import Image

from . import __version__
from .screenshot import _MSS

log = logging.getLogger(__name__)

JOURNAL = "events.jsonl"
SCHEMA = 2
SLIDES_DIR = "slides"
MARKS_DIR = "marks"
SLIDE_MAX_SIDE = 1920
SLIDE_QUALITY = 85
SIGNATURE_SIZE = (128, 72)  # мельче — не видно дописанного на доске  # с таким уменьшенным серым снимком сравниваются кадры
TEAMS_PROCESSES = ("ms-teams.exe", "teams.exe")
FIRST_SLIDE_S = 12
SHARE_NOW_S = 6  # столько ждём ответа Teams, когда снимок нужен к вопросу
MIN_WINDOW_SIDE = 300  # меньше — это не окно встречи, а всплывающее уведомление

# Откуда снимок. В группу уходят только share_*: на остальных может оказаться что угодно с экрана пользователя.
# Окно встречи целиком программа больше не снимает, но в журналах прежних версий такие снимки есть.
SHARE_EXACT = "share_exact"  # сам слайд из демонстрации
SHARE_TRIMMED = "share_trimmed"  # область демонстрации, поля срезаны
TEAMS_WINDOW = "teams_window"  # окно встречи целиком: лица, имена, чат
MONITOR = "monitor"


class Shot(NamedTuple):
    image: Image.Image
    origin: str
    hwnd: int = 0
    share: tuple | None = None  # область, по которой вырезан снимок: ((доли окна), точно ли это слайд)


def is_share(origin: str) -> bool:
    return origin in (SHARE_EXACT, SHARE_TRIMMED)


# ---------- папки ----------

def documents_dir() -> Path:
    """Папка «Документы» — с учётом переноса в OneDrive или на другой диск."""
    folder_id = ctypes.create_string_buffer(bytes.fromhex("D09AD3FD8F23AF46ADB46C85480369C7"), 16)  # FOLDERID_Documents
    path = ctypes.c_wchar_p()
    try:
        if ctypes.windll.shell32.SHGetKnownFolderPath(folder_id, 0, None, ctypes.byref(path)) == 0:
            try:
                return Path(path.value)
            finally:
                ctypes.windll.ole32.CoTaskMemFree(path)
    except (AttributeError, OSError):
        pass
    return Path.home() / "Documents"


def lectures_root(cfg: dict) -> Path:
    custom = cfg["lecture"]["folder"].strip()
    return Path(os.path.expandvars(custom)) if custom else documents_dir() / "Smart Overlay" / "Конспекты"


def safe_name(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    return re.sub(r"\s+", " ", text).strip(" .")[:60]


def new_lecture_dir(root: Path, title: str, now: datetime | None = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y-%m-%d %H-%M")
    base = root / " ".join(part for part in (stamp, safe_name(title)) if part)
    folder, n = base, 2
    while folder.exists():
        folder = base.with_name(f"{base.name} ({n})")
        n += 1
    (folder / SLIDES_DIR).mkdir(parents=True)
    return folder


# ---------- важные фразы ----------

def _normalize(text: str) -> str:
    text = text.lower().replace("ё", "е").replace("’", "'").replace("ʼ", "'").replace("`", "'")
    return " ".join(re.findall(r"[\w']+", text))


def parse_keyphrases(raw: str) -> list[str]:
    return [p for p in (_normalize(part) for part in re.split(r"[,;\n]", raw)) if p]


def find_keyphrase(text: str, keyphrases: list[str]) -> str:
    """Ключевая фраза, которая прозвучала в тексте (целыми словами), или пустая строка."""
    words = f" {_normalize(text)} "
    return next((p for p in keyphrases if f" {p} " in words), "")


# ---------- смена слайда ----------

class SlideDetector:
    """Решает по уменьшенным серым кадрам, когда на экране новый слайд.

    - Кадр сохраняется, только когда картинка устоялась: STABLE_FRAMES снимков подряд почти без изменений.
      Так не попадают середина анимации перехода и прокрутка.
    - Места, которые меняются постоянно (видео преподавателя, плитки участников, часы), замечаются сами и при
      сравнении не учитываются: иначе картинка никогда бы не считалась устоявшейся.
    - feed() возвращает "new" — новый слайд; "update" — тот же слайд дополнился (появился пункт, дописали на
      доске): его снимок стоит заменить на свежий; None — ничего не делать.
    - Сдвиг картинки на точку (Teams чуть изменил масштаб демонстрации) изменением не считается.
    - Если всё изменившееся только отошло от цвета фона — на доске дописали: это тот же слайд, сколько бы ни
      дописали. А если с последнего сохранённого снимка заметная часть записей вернулась к цвету фона
      (стёрли доску, перелистнули на чистую страницу) — новый слайд, даже если изменилось мало: тонкие линии —
      малая доля кадра. Исправленное слово — не новый слайд: стёрто слишком мало.
    """

    PIXEL_DELTA = 24  # насколько (из 255) должна измениться яркость точки, чтобы считать её изменившейся
    STABLE_EPS = 0.004  # доля изменившихся точек, при которой кадр считается неподвижным (курсор — меньше)
    STABLE_FRAMES = 2
    HISTORY = 12
    MIN_HISTORY = 6
    CELL = 4  # «живые» места ищутся по клеткам 4×4 точки уменьшенного кадра
    CELL_ACTIVE = 0.1  # клетка «шевельнулась» в кадре, если в ней изменилась хотя бы десятая часть точек
    DYNAMIC_SHARE = 0.5  # клетка «живая» (видео), если шевелилась хотя бы в половине последних кадров:
    #                      смена слайда — это один-два кадра, видео — почти каждый
    MIN_STATIC_AREA = 0.25  # если «живого» почти весь экран (показывают только камеру) — сравниваем целиком
    ADDED_SHARE = 0.7  # такая доля изменившихся точек отошла от цвета фона — значит, дописали
    ADDED_MAX = 0.3  # но не больше этой доли кадра: смена белого слайда на тёмный тоже «всё ушло от фона»
    ERASED_SHARE = 0.8  # такая доля изменившихся точек вернулась к фону — стирали, а не писали
    ERASED_MIN = 0.005  # и стёрто не меньше этой доли кадра (строчка формулы на доске — меньше)

    def __init__(self, threshold: float = 0.05):
        self.threshold = threshold
        self._prev: np.ndarray | None = None
        self._history: list[np.ndarray] = []
        self.stable = 0
        self._anchor: np.ndarray | None = None  # первый кадр текущего слайда: с ним решаем, новый ли слайд
        self._latest: np.ndarray | None = None  # последний сохранённый кадр текущего слайда

    def _cells(self, changed: np.ndarray) -> np.ndarray:
        h, w = changed.shape
        c = self.CELL
        cells = changed[:h - h % c, :w - w % c].reshape(h // c, c, w // c, c).mean(axis=(1, 3))
        return cells >= self.CELL_ACTIVE

    def _mask(self, shape: tuple[int, int]) -> np.ndarray | None:
        if len(self._history) < self.MIN_HISTORY:
            return None
        dynamic = np.mean(self._history, axis=0) >= self.DYNAMIC_SHARE
        if not dynamic.any():
            return None
        static = np.ones(shape, bool)
        c = self.CELL
        static[:dynamic.shape[0] * c, :dynamic.shape[1] * c] = ~np.kron(dynamic, np.ones((c, c), bool))
        return static if static.mean() >= self.MIN_STATIC_AREA else None

    def _changed(self, old: np.ndarray, new: np.ndarray) -> np.ndarray:
        """Изменившиеся точки с допуском на сдвиг в одну точку в любую сторону.

        В обе стороны: точка нового кадра, которой нет рядом в старом (дописали), и точка старого, которой нет
        рядом в новом (стёрли), — иначе тонкая стёртая линия терялась бы среди светлых соседей.
        """
        def missing(src: np.ndarray, dst: np.ndarray) -> np.ndarray:
            # Точка не изменилась, если её яркость — между самой тёмной и самой светлой точками по соседству:
            # при сдвиге на долю точки край в уменьшенном кадре даёт промежуточный оттенок
            a = np.pad(src.astype(np.int16), 1, mode="edge")
            b = dst.astype(np.int16)
            h, w = b.shape
            around = np.stack([a[1 + dy:1 + dy + h, 1 + dx:1 + dx + w] for dy in (-1, 0, 1) for dx in (-1, 0, 1)])
            return (b < around.min(axis=0) - self.PIXEL_DELTA) | (b > around.max(axis=0) + self.PIXEL_DELTA)

        return missing(old, new) | missing(new, old)

    def _diff(self, a: np.ndarray, b: np.ndarray, mask: np.ndarray | None) -> float:
        changed = self._changed(a, b)
        return float(changed[mask].mean() if mask is not None else changed.mean())

    def _ink(self, old: np.ndarray, new: np.ndarray, mask: np.ndarray | None):
        """(изменившиеся точки, отошли от фона, вернулись к фону); фон — самый частый цвет старого кадра."""
        changed = self._changed(old, new)
        if mask is not None:
            changed &= mask
        background = int(np.median(old))
        old_away = np.abs(old.astype(np.int16) - background)
        new_away = np.abs(new.astype(np.int16) - background)
        return changed, changed & (new_away > old_away), changed & (new_away < old_away)

    def _added(self, old: np.ndarray, new: np.ndarray, mask: np.ndarray | None) -> bool:
        """На том же слайде дописали: всё изменившееся отошло от цвета фона."""
        changed, added, _ = self._ink(old, new, mask)
        share = changed.mean()
        if not share or share > self.ADDED_MAX:
            return False
        return added.sum() / changed.sum() >= self.ADDED_SHARE

    def _erased(self, old: np.ndarray, new: np.ndarray, mask: np.ndarray | None) -> bool:
        """С сохранённого снимка стёрли заметную часть записей (доску очистили, чистая страница)."""
        changed, _, removed = self._ink(old, new, mask)
        return removed.mean() >= self.ERASED_MIN and removed.sum() >= changed.sum() * self.ERASED_SHARE

    def feed(self, frame: np.ndarray) -> str | None:
        if self._prev is None or self._prev.shape != frame.shape:
            self._prev, self._history, self.stable = frame, [], 0
            return None
        changed = np.abs(frame.astype(np.int16) - self._prev.astype(np.int16)) > self.PIXEL_DELTA
        self._history.append(self._cells(changed))
        del self._history[:-self.HISTORY]
        self._prev = frame
        mask = self._mask(frame.shape)
        moving = float(changed[mask].mean() if mask is not None else changed.mean())
        if moving > self.STABLE_EPS:
            self.stable = 0
            return None
        self.stable += 1
        if self.stable < self.STABLE_FRAMES:
            return None
        if self._anchor is None or self._erased(self._latest, frame, mask) or (
                self._diff(self._anchor, frame, mask) > self.threshold and not self._added(self._anchor, frame, mask)):
            self._anchor = self._latest = frame
            return "new"
        if self._diff(self._latest, frame, mask) > self.STABLE_EPS:
            self._latest = frame
            return "update"
        return None


def signature(image: Image.Image) -> np.ndarray:
    return np.asarray(image.convert("L").resize(SIGNATURE_SIZE, Image.Resampling.BOX), dtype=np.uint8)


# ---------- снимок окна Teams ----------

class _Rect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _process_name(pid: int) -> str:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    rect = _Rect()
    # Границы без невидимой рамки-тени (DWMWA_EXTENDED_FRAME_BOUNDS); если не вышло — обычные
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) != 0:
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
    return rect.left, rect.top, rect.right, rect.bottom


class _BitmapInfo(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long), ("biPlanes", wt.WORD),
                ("biBitCount", wt.WORD), ("biCompression", wt.DWORD), ("biSizeImage", wt.DWORD),
                ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


def capture_window(hwnd: int) -> Image.Image | None:
    """Снимок окна целиком, даже если его перекрывают другие окна (PrintWindow с PW_RENDERFULLCONTENT)."""
    user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
    outer = _Rect()
    if not user32.GetWindowRect(hwnd, ctypes.byref(outer)):
        return None
    width, height = outer.right - outer.left, outer.bottom - outer.top
    if width <= 0 or height <= 0:
        return None
    window_dc = user32.GetWindowDC(hwnd)
    memory_dc = gdi32.CreateCompatibleDC(window_dc)
    bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
    try:
        gdi32.SelectObject(memory_dc, bitmap)
        if not user32.PrintWindow(hwnd, memory_dc, 2):
            return None
        info = _BitmapInfo(ctypes.sizeof(_BitmapInfo), width, -height, 1, 32)  # сверху вниз, BGRX
        buf = ctypes.create_string_buffer(width * height * 4)
        if not gdi32.GetDIBits(memory_dc, bitmap, 0, height, buf, ctypes.byref(info), 0):
            return None
    finally:
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(memory_dc)
        user32.ReleaseDC(hwnd, window_dc)
    image = Image.frombuffer("RGB", (width, height), buf, "raw", "BGRX", 0, 1)
    if image.convert("L").getextrema()[1] < 8:  # окно не нарисовалось (бывает у свёрнутых и аппаратных окон)
        return None
    inner = _window_rect(hwnd)  # без невидимой рамки-тени
    if inner:
        box = (inner[0] - outer.left, inner[1] - outer.top, inner[2] - outer.left, inner[3] - outer.top)
        if 0 <= box[0] < box[2] <= width and 0 <= box[1] < box[3] <= height:
            image = image.crop(box)
    return image


# Главное окно Teams называется по разделу («Календарь | Microsoft Teams», «Chat | …»), окно встречи — по встрече
MAIN_SECTIONS = {
    "microsoft teams", "activity", "chat", "teams", "calendar", "calls", "files", "onedrive", "apps", "assignments",
    "grades", "help", "copilot", "communities", "people", "search", "settings", "notifications",
    "действие", "действия", "активность", "чат", "команды", "календарь", "звонки", "вызовы", "файлы", "приложения",
    "задания", "оценки", "справка", "сообщества", "люди", "поиск", "параметры", "настройки", "уведомления",
    "дії", "активність", "команди", "календар", "виклики", "дзвінки", "файли", "програми", "застосунки", "завдання",
    "оцінки", "довідка", "спільноти", "люди", "пошук", "настройки", "параметри", "сповіщення",
}


class MeetingHidden(Exception):
    """Окно встречи Teams свёрнуто: снимать нечего (главное окно Teams — не слайды)."""


def _window_title(hwnd: int) -> str:
    user32 = ctypes.windll.user32
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def is_meeting_title(title: str) -> bool:
    section = title.split("|")[0].strip().lower()
    return bool(section) and section not in MAIN_SECTIONS


def _meeting_windows() -> tuple[list[tuple[int, int]], list[int]]:
    """Окна встреч Teams: открытые (площадь, hwnd) и свёрнутые. Компактное окошко, которое Teams показывает при
    свёрнутой встрече, слишком мало для слайдов — его пропускаем."""
    user32 = ctypes.windll.user32
    found: list[tuple[int, int]] = []
    minimized: list[int] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if _process_name(pid.value) not in TEAMS_PROCESSES or not is_meeting_title(_window_title(hwnd)):
            return True
        if user32.IsIconic(hwnd):
            minimized.append(hwnd)
            return True
        rect = _window_rect(hwnd)
        if rect:
            width, height = rect[2] - rect[0], rect[3] - rect[1]
            if width >= MIN_WINDOW_SIDE and height >= MIN_WINDOW_SIDE:
                found.append((width * height, hwnd))
        return True

    try:
        user32.EnumWindows(visit, 0)
    except OSError:
        return [], []
    return found, minimized


def find_meeting_window() -> tuple[int | None, bool]:
    """Окно встречи Teams (самое большое, если их несколько) и свёрнута ли встреча, когда окна нет."""
    found, minimized = _meeting_windows()
    return (max(found)[1], False) if found else (None, bool(minimized))


def window_center(hwnd: int) -> tuple[int, int] | None:
    """Середина окна в физических пикселях — чтобы открыть своё окно на том же мониторе."""
    rect = _window_rect(hwnd)
    return ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2) if rect else None


def restore_meeting() -> bool:
    """Разворачивает свёрнутое окно встречи. False — такого нет."""
    _, minimized = _meeting_windows()
    for hwnd in minimized:
        ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        ctypes.windll.user32.SetForegroundWindow(hwnd)
    return bool(minimized)


def _grab_region(region: dict) -> Image.Image:
    with _MSS() as sct:
        shot = sct.grab(region)
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def grab_monitor(cfg: dict) -> Shot:
    """Монитор целиком — только если человек сам выбрал «Весь монитор» (встреча не в Teams)."""
    with _MSS() as sct:
        monitors = sct.monitors
    index = cfg["screenshot"]["monitor"]
    return Shot(_grab_region(monitors[index if 0 <= index < len(monitors) else 1]), MONITOR)


def grab_share(hwnd: int, share: tuple) -> Shot | None:
    """Демонстрация из окна встречи. Окно снимается само по себе: можно работать в других окнах поверх него — в снимок
    они не попадут."""
    image, origin = capture_window(hwnd), ""
    if image is None:
        # Окно не отдало картинку — берём то же место на экране. Поверх может лежать чужое окно, поэтому это снимок
        # монитора, и в группу он не уйдёт
        rect = _window_rect(hwnd)
        if rect is None:
            return None
        left, top, right, bottom = rect
        image, origin = _grab_region({"left": left, "top": top, "width": right - left, "height": bottom - top}), MONITOR
    (x0, y0, x1, y1), exact = share
    w, h = image.size
    crop = image.crop((round(x0 * w), round(y0 * h), round(x1 * w), round(y1 * h)))
    if not exact:
        crop = trim_borders(crop)
    return Shot(crop, origin or (SHARE_EXACT if exact else SHARE_TRIMMED), hwnd, share)


def grab_now(cfg: dict) -> Shot | None:
    """Один снимок того, что показывают прямо сейчас; None — в Teams ничего не демонстрируют. Около секунды."""
    if cfg["lecture"]["source"] != "teams":
        return grab_monitor(cfg)
    from . import teams_ui

    hwnd, _ = find_meeting_window()
    share = teams_ui.share_bounds(hwnd, SHARE_NOW_S) if hwnd else None
    return grab_share(hwnd, share) if share else None


def save_jpeg(image: Image.Image, path: Path) -> None:
    image = image.copy()
    image.thumbnail((SLIDE_MAX_SIDE, SLIDE_MAX_SIDE), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=SLIDE_QUALITY)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(buf.getvalue())
    for attempt in range(6):  # снимок «дополнившегося» слайда заменяется целиком, без полузаписанного файла
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # прежний файл сейчас читают (промежуточный конспект, антивирус)
            if attempt == 5:
                raise
            time.sleep(0.05)


# ---------- запись урока ----------

class LectureRecorder:
    """Одна запись урока. start() — сразу при создании; phrase(), mark(), set_subject(), set_meeting() — из любого потока.

    Заканчивается в два шага: cut() — нажали «Стоп» (слайды больше не снимаются, но фразы, сказанные до этого момента,
    ещё принимаются: они могут стоять в очереди распознавания), потом stop() — закрыть журнал.
    """

    def __init__(self, cfg: dict, title: str, root: Path | None = None, grabber=None, *, trigger: str = "manual",
                 meeting: str = "", asr_model: str | None = None, asr_device: str | None = None):
        self._cfg = cfg
        self.title = title
        self.trigger = trigger  # manual | auto | schedule
        self.meeting = meeting  # название встречи Teams
        self.recording_id = str(uuid.uuid4())
        # Предмет записи: к этому пресету прикрепляется готовый конспект
        self.preset_id = ""
        self.subject_id: str | None = None  # предмет группы, если пресет с ним связан
        self.subject_name = ""
        self.subject_source = "unconfirmed"
        self.folder = new_lecture_dir(root or lectures_root(cfg), title)
        self._grab = grabber or MeetingGrabber()
        self._keyphrases = parse_keyphrases(cfg["lecture"]["keyphrases"])
        self._detector = SlideDetector(cfg["lecture"]["sensitivity"] / 100)
        self._lock = threading.Lock()
        self._mark_lock = threading.Lock()
        self._journal = (self.folder / JOURNAL).open("a", encoding="utf-8")
        self._stop = threading.Event()
        self._started = time.monotonic()
        self._cut: float | None = None  # когда нажали «Стоп»
        self.started_at = datetime.now().astimezone()
        self.slides = 0
        self.marks = 0
        self.meeting_hidden = False  # окно встречи свёрнуто — слайды сейчас не снимаются
        self.sharing = False  # сейчас что-то показывают
        self._slide_origin = ""
        whisper = cfg["whisper"]
        self._write({
            "type": "start", "t": 0, "title": title,
            "wall": self.started_at.replace(tzinfo=None).isoformat(timespec="seconds"),
            "schema": SCHEMA, "recording_id": self.recording_id,
            "started_utc": self.started_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "tz_offset_min": round(self.started_at.utcoffset().total_seconds() / 60),
            "meeting_name": meeting, "trigger": trigger, "language": cfg["language"]["speech"],
            # Чем распознаётся на самом деле; пусто — речь на этом ПК не распознаётся, только слайды и отметки
            "asr_model": whisper["model"] if asr_model is None else asr_model,
            "asr_device": whisper["device"] if asr_device is None else asr_device, "app_version": __version__,
        })
        self._thread = threading.Thread(target=self._run, name="lecture", daemon=True)
        self._thread.start()
        log.info("Запись урока «%s» → %s", title, self.folder)

    @property
    def elapsed(self) -> float:
        return (self._cut or time.monotonic()) - self._started

    @property
    def share_hidden(self) -> bool:
        """Окно встречи свернули во время демонстрации: слайды пропадают."""
        return bool(getattr(self._grab, "share_hidden", False)) and not self._stop.is_set()

    @property
    def unknown_language(self) -> bool:
        return bool(getattr(self._grab, "unknown_language", False))

    @property
    def confirmed(self) -> bool:
        return self.subject_source != "unconfirmed"

    def _t(self, moment: float) -> float:
        return round(moment - self._started, 2)

    def _write(self, event: dict) -> None:
        with self._lock:
            if self._journal.closed:
                return
            self._journal.write(json.dumps(event, ensure_ascii=False) + "\n")
            self._journal.flush()

    # ---------- события ----------

    def set_subject(self, preset: dict | None, source: str) -> None:
        """Предмет записи — пресет из настроек (None — без предмета). Действует последний выбранный.

        source: picked | schedule | remembered | default | unconfirmed — предложен, но никто не подтвердил.
        """
        self.preset_id = preset["id"] if preset else ""
        self.subject_id = (preset.get("subject_id") if preset else None) or None
        self.subject_name = preset["name"] if preset else ""
        self.subject_source = source
        self._write({"type": "subject", "t": self._t(time.monotonic()), "preset_id": self.preset_id,
                     "subject_id": self.subject_id,
                     "name": self.subject_name, "source": source})

    def set_meeting(self, name: str) -> bool:
        """Название встречи Teams, какое оно сейчас. True — сменилось."""
        if not name or name == self.meeting or self._stop.is_set():
            return False
        self.meeting = name
        self._write({"type": "meeting", "t": self._t(time.monotonic()), "name": name})
        return True

    def phrase(self, text: str, started: float, ended: float, speaker: str = "",
               quality: tuple[float, float] | None = None) -> None:
        """Распознанная фраза; started и ended — time.monotonic() начала и конца речи.

        quality — уверенность распознавания: (avg_logprob, no_speech_prob).
        """
        if ended < self._started or self._cut is not None and started >= self._cut:
            return
        if self._cut is not None:
            ended = min(ended, self._cut)
        event = {"type": "phrase", "t": max(0.0, self._t(started)), "end": self._t(ended), "text": text}
        if speaker:
            event["speaker"] = speaker
        if key := find_keyphrase(text, self._keyphrases):
            event["key"] = key
        if quality is not None:
            event["lp"], event["nsp"] = (round(value, 3) for value in quality)
        self._write(event)

    def mark(self) -> None:
        """Отметка горячей клавишей: важный момент + снимок экрана в этот момент."""
        with self._lock:
            self.marks += 1
            number = self.marks
        event = {"type": "mark", "t": self._t(time.monotonic())}
        with self._mark_lock:  # stop() дождётся, пока отметка запишется
            try:
                shot = self._grab(self._cfg)
                if shot is not None:
                    shot = self._confirm(shot, retake=False)
                if shot is not None:  # не показывают — отметка остаётся, просто без снимка
                    (self.folder / MARKS_DIR).mkdir(exist_ok=True)
                    name = f"{MARKS_DIR}/{number:03d}.jpg"
                    save_jpeg(shot.image, self.folder / name)
                    event.update(file=name, origin=shot.origin)
            except MeetingHidden:
                pass  # отметка остаётся, просто без снимка
            except Exception:
                log.exception("Конспект: не удалось снять экран для отметки")
            self._write(event)

    def cut(self) -> None:
        """Нажали «Стоп»: слайды больше не снимаются, фразы принимаются только сказанные до этого момента."""
        if self._cut is None:
            self._cut = time.monotonic()
            self._stop.set()

    def stop(self, reason: str = "user") -> Path:
        """reason: user | meeting_ended | schedule | app_exit."""
        self.cut()
        self._thread.join(timeout=5)
        if self._mark_lock.acquire(timeout=5):
            self._mark_lock.release()
        with self._lock:
            if self._journal.closed:
                return self.folder
            self._journal.write(json.dumps({"type": "stop", "t": self._t(self._cut), "reason": reason}) + "\n")
            self._journal.close()
        log.info("Запись урока остановлена: %d слайдов, %d отметок, %.0f мин", self.slides, self.marks,
                 self.elapsed / 60)
        return self.folder

    # ---------- слайды ----------

    def _confirm(self, shot: Shot, retake: bool = True) -> Shot | None:
        confirm = getattr(self._grab, "confirm", None)
        return confirm(shot, self._cfg, retake) if confirm is not None else shot

    def _run(self) -> None:
        interval = self._cfg["lecture"]["interval_s"]
        first_seen = None  # когда картинка начала меняться: время слайда — момент смены, а не момент сохранения
        pending = None  # слайд замечен, но снимок не подтвердился: сохраним, когда снова увидим
        while not self._stop.wait(interval):
            moment = time.monotonic()
            try:
                shot = self._grab(self._cfg)
            except MeetingHidden:
                if not self.meeting_hidden:
                    log.info("Конспект: окно встречи свёрнуто или закрыто — слайды не снимаются")
                self.meeting_hidden, self.sharing = True, False
                continue
            except Exception:
                log.exception("Конспект: снимок экрана не удался")
                continue
            self.meeting_hidden, self.sharing = False, shot is not None
            if shot is None:
                continue
            result = self._detector.feed(signature(shot.image))
            settled = result is not None or self._detector.stable >= SlideDetector.STABLE_FRAMES
            if result is None or pending == "new":
                result = pending if settled else None
            if self._detector.stable == 0 and first_seen is None:
                first_seen = moment
            try:
                confirmed = self._confirm(shot) if result is not None else None
                pending = result if result is not None and confirmed is None else pending if not settled else None
                if confirmed is not None:
                    shot = confirmed
                    # Файл слайда не меняет происхождения: снимок окна или монитора никогда не ложится поверх
                    # снимка демонстрации (и наоборот) — иначе чужое ушло бы в группу под видом слайда
                    if result == "new" or not self.slides or is_share(shot.origin) != is_share(self._slide_origin):
                        self._save_slide(shot, first_seen or moment)
                    else:
                        self._update_slide(shot)
            except Exception:
                log.exception("Конспект: не удалось сохранить слайд")
            if settled and pending is None:
                first_seen = None

    def _save_slide(self, shot: Shot, moment: float) -> None:
        if not self.slides and moment - self._started < FIRST_SLIDE_S:
            moment = self._started  # уже был на экране, когда запись началась: столько ушло на поиск демонстрации
        self.slides += 1
        self._slide_origin = shot.origin
        name = f"{SLIDES_DIR}/{self.slides:03d}.jpg"
        save_jpeg(shot.image, self.folder / name)
        self._write({"type": "slide", "t": self._t(moment), "file": name, "origin": shot.origin})
        log.info("Конспект: слайд %d (%s)", self.slides, shot.origin)

    def _update_slide(self, shot: Shot) -> None:
        self._slide_origin = shot.origin
        name = f"{SLIDES_DIR}/{self.slides:03d}.jpg"
        save_jpeg(shot.image, self.folder / name)
        self._write({"type": "slide_update", "t": self._t(time.monotonic()), "file": name, "origin": shot.origin})


# ---------- чтение журнала и восстановление после сбоя ----------

def read_events(folder: Path) -> list[dict]:
    """События журнала; недописанная строка (программа упала) и всё непонятное пропускаются."""
    events = []
    for line in (folder / JOURNAL).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and isinstance(event.get("type"), str):
            events.append(event)
    return events


def _shared(folder: Path) -> list[str]:
    origins: dict[str, list[str]] = {}
    for event in read_events(folder):
        if event["type"] in ("slide", "slide_update"):
            origins.setdefault(str(event.get("file", "")), []).append(str(event.get("origin", "")))
    return [name for name, seen in origins.items() if re.fullmatch(rf"{SLIDES_DIR}/\d{{3,}}\.jpg", name)
            and all(map(is_share, seen))]


def shareable_files(folder: Path) -> list[str]:
    """Снимки, которые можно отправить в группу: только слайды, снятые с демонстрации, и только если файл никогда не
    был ничем другим. У журналов без происхождения (до schema 2) таких нет."""
    return [name for name in _shared(folder) if (folder / name).is_file()]


def can_share(folder: Path, name: str) -> bool:
    """То же для одного файла, по журналу на диске, — последняя проверка прямо перед отправкой."""
    return name in _shared(folder) and (folder / name).is_file()


def is_closed(folder: Path) -> bool:
    """Запись закончена: в журнале есть stop и никто в него больше не пишет."""
    return any(e["type"] == "stop" for e in read_events(folder)) and not _in_use(folder / JOURNAL)


def _in_use(journal: Path) -> bool:
    """Журнал сейчас открыт на запись (идёт урок — в этой программе или в другой): Windows не даёт его переименовать."""
    try:
        os.rename(journal, journal)
        return False
    except OSError:
        return True


def unfinished(root: Path) -> list[Path]:
    """Папки уроков, запись которых оборвалась: в журнале нет события stop. Папка идущей записи сюда не попадает."""
    folders = []
    for journal in sorted(root.glob(f"*/{JOURNAL}")):
        try:
            with journal.open("rb") as f:  # stop — последнее событие: целиком читаем только журналы без него
                f.seek(max(0, journal.stat().st_size - 4096))
                tail = f.read().decode("utf-8", errors="replace").splitlines()
            if tail and re.search(r'"type":\s*"stop"', tail[-1]) or _in_use(journal):
                continue
            events = read_events(journal.parent)
            if any(e["type"] == "start" for e in events) and not any(e["type"] == "stop" for e in events):
                folders.append(journal.parent)
        except OSError:
            log.exception("Не удалось прочитать журнал %s", journal)
    return folders


def mark_recovered(folder: Path) -> None:
    """Дописывает в оборванный журнал stop — временем последнего события."""
    last = max((float(e.get("end") or e.get("t") or 0) for e in read_events(folder)), default=0.0)
    journal = folder / JOURNAL
    torn = not journal.read_bytes().endswith(b"\n")  # последняя строка недописана — начинаем новую
    with journal.open("a", encoding="utf-8") as f:
        f.write(("\n" if torn else "") + json.dumps({"type": "stop", "t": last, "reason": "recovered"}) + "\n")


# ---------- только то, что демонстрируют ----------

TRIM_TOLERANCE = 18  # насколько точка может отличаться от цвета полей, чтобы считаться полем
TRIM_ROW_SHARE = 0.15  # строка или столбец — поле, если «не поля» в них меньше этой доли (подпись с именем — меньше)
TRIM_MIN_SIDE = 0.4  # обрезанное не меньше этой доли — иначе тёмный слайд на тёмном фоне срезали бы целиком
TRIM_MAX_BACKGROUND = 70  # срезаем только тёмные поля (сцена Teams): белые поля слайда — часть слайда


def trim_borders(image: Image.Image) -> Image.Image:
    """Срезает однотонные поля вокруг демонстрации (фон сцены Teams, чёрные полосы)."""
    gray = np.asarray(image.convert("L"), dtype=np.int16)
    edge = np.concatenate([gray[0], gray[-1], gray[:, 0], gray[:, -1]])
    background = int(np.median(edge))
    if background > TRIM_MAX_BACKGROUND:
        return image
    content = np.abs(gray - background) > TRIM_TOLERANCE
    rows = np.flatnonzero(content.mean(axis=1) >= TRIM_ROW_SHARE)
    cols = np.flatnonzero(content.mean(axis=0) >= TRIM_ROW_SHARE)
    if not len(rows) or not len(cols):
        return image
    top, bottom, left, right = rows[0], rows[-1] + 1, cols[0], cols[-1] + 1
    height, width = gray.shape
    if bottom - top < height * TRIM_MIN_SIDE or right - left < width * TRIM_MIN_SIDE:
        return image
    return image.crop((int(left), int(top), int(right), int(bottom)))


class MeetingGrabber:
    """Снимки для конспекта: только демонстрация из окна встречи Teams. Не показывают — None, снимка нет.

    Где в окне демонстрация, говорит сам Teams (UI Automation, teams_ui.share_bounds); спрашиваем в фоне раз в
    SHARE_REFRESH_S (пока её нет — чаще, чтобы не пропустить начало): это секунда PowerShell, а снимок нужен каждые
    полторы. Окно свёрнуто или встреча закрылась — MeetingHidden.
    """

    SHARE_REFRESH_S = 15
    SHARE_SEARCH_S = 6
    LANGUAGE_CHECK_S = 45  # столько не видно демонстрации — проверяем, понимаем ли мы вообще язык этого Teams
    SHARE_TOLERANCE = 0.005  # на столько долей окна может отличаться та же самая область

    def __init__(self):
        self._share: tuple[int, tuple | None] | None = None  # (hwnd, (доли окна, точно ли слайд))
        self._share_at = 0.0
        self._refreshing = threading.Event()
        self._searching_since: float | None = None
        self._language_checked = False
        self.unknown_language = False  # Teams на языке, которого программа не знает: демонстрацию не узнать
        self.share_hidden = False  # окно свернули, пока в нём показывали

    def __call__(self, cfg: dict) -> Shot | None:
        if cfg["lecture"]["source"] != "teams":
            return grab_monitor(cfg)
        hwnd, minimized = find_meeting_window()
        if not hwnd:
            # Последнее, что мы видели в этом окне, — демонстрация: значит, слайды сейчас пропадают
            self.share_hidden = minimized and self._share is not None and self._share[1] is not None
            if not minimized:
                self._share = None
            raise MeetingHidden
        self.share_hidden = False
        self._refresh_share(hwnd)
        share = self._share[1] if self._share and self._share[0] == hwnd else None
        return grab_share(hwnd, share) if share is not None else None

    def confirm(self, shot: Shot, cfg: dict, retake: bool = True) -> Shot | None:
        """Проверяет, что на снимке правда демонстрация: область, по которой он вырезан, могла устареть на
        SHARE_REFRESH_S — демонстрацию закончили, а на её месте уже лица. Спрашивает Teams ещё раз (около секунды):
        область та же — она была такой и в момент снимка. Сдвинулась — переснимает. Не подтвердилось — None.
        """
        if shot.share is None:  # монитор, выбранный человеком: подтверждать нечего
            return shot
        for last in (not retake, True):
            try:
                share = self._ask_share(shot.hwnd)
            except Exception:
                log.debug("Не удалось перепроверить область демонстрации", exc_info=True)
                return None
            if self._same_share(share, shot.share):
                return shot
            if last:
                return None
            try:
                shot = self(cfg)
            except MeetingHidden:
                return None
            if shot is None:
                return None
        return None

    def _same_share(self, a: tuple | None, b: tuple | None) -> bool:
        return (a is not None and b is not None and a[1] == b[1]
                and all(abs(x - y) <= self.SHARE_TOLERANCE for x, y in zip(a[0], b[0])))

    def _ask_share(self, hwnd: int) -> tuple | None:
        from . import teams_ui

        try:
            share = teams_ui.share_bounds(hwnd)
        except Exception:
            self._share = (hwnd, None)
            raise
        finally:
            self._share_at = time.monotonic()
        self._share = (hwnd, share)
        if share is not None:
            self._searching_since, self._language_checked, self.unknown_language = None, False, False
        return share

    def _refresh_share(self, hwnd: int) -> None:
        pause = self.SHARE_REFRESH_S if self._share and self._share[1] else self.SHARE_SEARCH_S
        stale = not self._share or self._share[0] != hwnd or time.monotonic() - self._share_at > pause
        if not stale or self._refreshing.is_set():
            return
        self._refreshing.set()

        def ask() -> None:
            try:
                if self._ask_share(hwnd) is None:
                    self._check_language(hwnd)
            except Exception:
                log.debug("Не удалось узнать область демонстрации", exc_info=True)
            finally:
                self._refreshing.clear()

        threading.Thread(target=ask, name="teams-share", daemon=True).start()

    def _check_language(self, hwnd: int) -> None:
        """Один раз за поиск: если в окне нет ни одной знакомой кнопки, дело в языке, а не в том, что не показывают."""
        from . import teams_ui

        now = time.monotonic()
        if self._searching_since is None:
            self._searching_since = now
        if self._language_checked or now - self._searching_since < self.LANGUAGE_CHECK_S:
            return
        self._language_checked = True
        self.unknown_language = teams_ui.unknown_language(hwnd)
        if self.unknown_language:
            log.warning("Teams на незнакомом языке — демонстрацию не узнать, слайдов не будет")


def meeting_name() -> str:
    """Название идущей встречи Teams из заголовка её окна («Екологія (лекція)»), даже свёрнутой; "" — встречи нет."""
    user32 = ctypes.windll.user32
    names: list[str] = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def visit(hwnd, _lparam):
        title = _window_title(hwnd)
        if not user32.IsWindowVisible(hwnd) or not is_meeting_title(title):
            return True
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if _process_name(pid.value) in TEAMS_PROCESSES:
            names.append(meeting_name_from_title(title))
        return True

    try:
        user32.EnumWindows(visit, 0)
    except OSError:
        pass
    return next((name for name in names if name), "")


def meeting_name_from_title(title: str) -> str:
    parts = [p.strip() for p in title.split("|") if p.strip() and p.strip().lower() != "microsoft teams"]
    # «Компактное представление собрания | Вища математика (лекція) | Microsoft Teams»
    if len(parts) > 1 and parts[0].lower().startswith(("компактн", "compact")):
        parts = parts[1:]
    return parts[0] if parts else ""
