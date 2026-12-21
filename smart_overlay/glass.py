"""«Письмо на стекле»: снимок монитора → модель находит на нём пропуски, вопросы и варианты ответа → короткие ответы
с координатами в пикселях экрана. Рисует их окно Electron (electron_ui.ElectronGlass) — здесь Qt нет.

Координаты. mss снимает монитор в физических пикселях; положение монитора (left, top) — на общем «виртуальном»
рабочем столе Windows, тоже в физических пикселях. Модели уходит уменьшенный снимок, поэтому её координаты
переводятся обратно: Gemini отдаёт рамку box_2d = [ymin, xmin, ymax, xmax], нормированную к 0–1000 (так модель
обучена), Claude — [x1, y1, x2, y2] в пикселях присланной картинки (у текущих моделей координаты совпадают
с пикселями 1:1, если картинка не больше 2576 px по длинной стороне и 3,75 Мп).
"""

from __future__ import annotations

import base64
import colorsys
import ctypes
import io
import json
import logging
import re
import sys
from collections.abc import Callable
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Literal

import mss
from PIL import Image, ImageStat
from pydantic import BaseModel

from .usage import Usage, format_cost

log = logging.getLogger(__name__)

_MSS = getattr(mss, "MSS", None) or mss.mss
KINDS = ("blank", "question", "choice")
ANSWER_MAX_CHARS = 40
MAX_ITEMS = 60
# У текущих моделей Claude картинка больше этого уменьшается на сервере — тогда его пиксели не совпали бы с нашими
CLAUDE_MAX_SIDE = 2576
CLAUDE_MAX_PIXELS = 3_750_000
GEMINI_SCALE = 1000
MAX_TOKENS = 8000
DOT_GAP = 10  # от рамки до точки, пиксели экрана
TEXT_GAP = 14  # от точки до текста

SYSTEM_PROMPT = """\
Ты помогаешь решать задания, которые сейчас на экране пользователя. На скриншоте найди все места, где нужен ответ:
- blank — пропуск в тексте или пустое поле для ответа (подчёркивание ____, многоточие, пустые скобки, пустая клетка, \
поле ввода у вопроса);
- choice — вопрос с вариантами ответа (A/B/C/D, 1/2/3, кружки или галочки): отметь правильный вариант;
- question — открытый вопрос или задача без поля для ответа.
Для каждого места дай ОЧЕНЬ короткий ответ: слово, число, формулу или 2–4 слова. Для choice ответ — только буква или \
номер правильного варианта (если букв нет — первые 1–3 слова варианта). Если правильных вариантов несколько — \
отдельный элемент на каждый. Отвечай на языке задания.
Рамка (location) показывает, где написать ответ:
- blank — рамка самого пропуска или пустого поля;
- choice — рамка правильного варианта: его буква/кружок и текст;
- question — рамка текста вопроса (последней его строки).
Рамка должна плотно охватывать этот объект — она нужна, чтобы нарисовать ответ точно поверх экрана.
Пропускай меню, кнопки, панели программ и уже решённые задания. Ничего не выдумывай: нет заданий — пустой список."""

GEMINI_LOCATION = "Рамка — поле box_2d: [ymin, xmin, ymax, xmax], координаты нормированы к 0–1000."
CLAUDE_LOCATION = (
    "Рамка — поле box: [x1, y1, x2, y2] в пикселях этого изображения: {w}×{h}, начало (0, 0) — левый верхний угол."
)


# ---------- снимок ----------

@dataclass(frozen=True)
class Monitor:
    """Монитор в физических пикселях на общем рабочем столе Windows."""

    index: int
    left: int
    top: int
    width: int
    height: int

    def contains(self, x: int, y: int) -> bool:
        return self.left <= x < self.left + self.width and self.top <= y < self.top + self.height


@dataclass
class Capture:
    """Снимок монитора и то, что ушло модели. scale — во сколько раз монитор больше присланной картинки."""

    monitor: Monitor
    image: Image.Image  # уменьшенная картинка RGB — ровно то, что видит модель
    jpeg: bytes = b""

    @property
    def scale_x(self) -> float:
        return self.monitor.width / self.image.width

    @property
    def scale_y(self) -> float:
        return self.monitor.height / self.image.height


def list_monitors() -> list[Monitor]:
    """Отдельные мониторы (без общего «все сразу»), нумерация как в mss и настройках: 1, 2…"""
    with _MSS() as sct:
        return [Monitor(i, m["left"], m["top"], m["width"], m["height"]) for i, m in enumerate(sct.monitors) if i]


def cursor_position() -> tuple[int, int] | None:
    if sys.platform == "darwin":
        from . import macos

        return macos.cursor_position()
    point = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(point)):
        return None
    return point.x, point.y


def pick_monitor(monitors: list[Monitor], choice: str | int, cursor: tuple[int, int] | None) -> Monitor:
    """choice: 0 или "cursor" — монитор под курсором мыши, число — номер монитора (1 — основной)."""
    if not monitors:
        raise RuntimeError("no monitors")
    if choice in (0, "0", "cursor") and cursor is not None:
        for monitor in monitors:
            if monitor.contains(*cursor):
                return monitor
    if isinstance(choice, int) or (isinstance(choice, str) and choice.isdigit()):
        number = int(choice)
        for monitor in monitors:
            if monitor.index == number:
                return monitor
    return monitors[0]


def fit_size(width: int, height: int, max_side: int, provider: str) -> tuple[int, int]:
    """Размер картинки для модели: не больше max_side по длинной стороне, для Claude — и в пределах его лимитов."""
    scale = min(1.0, max_side / max(width, height))
    if provider == "claude":
        scale = min(scale, CLAUDE_MAX_SIDE / max(width, height), (CLAUDE_MAX_PIXELS / (width * height)) ** 0.5)
    return max(1, round(width * scale)), max(1, round(height * scale))


def prepare(full: Image.Image, monitor: Monitor, max_side: int, provider: str, quality: int = 85) -> Capture:
    """Уменьшает снимок монитора для модели и запоминает масштаб."""
    size = fit_size(full.width, full.height, max_side, provider)
    image = full.convert("RGB")
    if size != image.size:
        image = image.resize(size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality)
    return Capture(monitor, image, buf.getvalue())


def grab(monitor: Monitor, max_side: int, provider: str, quality: int = 85) -> Capture:
    area = {"left": monitor.left, "top": monitor.top, "width": monitor.width, "height": monitor.height}
    if sys.platform == "darwin":
        from .capture_macos import grab_area

        return prepare(grab_area(area, max_side, True), monitor, max_side, provider, quality)
    with _MSS() as sct:
        shot = sct.grab(area)
    full = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    return prepare(full, monitor, max_side, provider, quality)


# ---------- ответ модели ----------

class GlassItem(BaseModel):
    kind: Literal["blank", "question", "choice"]
    box_2d: list[int]
    answer: str


class GlassItems(BaseModel):
    items: list[GlassItem]


CLAUDE_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(KINDS)},
                    "box": {"type": "array", "items": {"type": "number"}},
                    "answer": {"type": "string"},
                },
                "required": ["kind", "box", "answer"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["items"],
    "additionalProperties": False,
}


def _json_payload(text: str):
    """JSON из ответа модели: без обёртки ```json, с лишним текстом до и после."""
    text = re.sub(r"```(?:json)?", "", text or "").strip()
    # Что раньше — объект {"items": …} или голый список [...]
    pairs = sorted((("{", "}"), ("[", "]")), key=lambda pair: (text.find(pair[0]) % (len(text) + 1)))
    for opener, closer in pairs:
        start, end = text.find(opener), text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                continue
    raise ValueError("no JSON in model output")


def _numbers(raw) -> list[float] | None:
    if isinstance(raw, dict):  # {"x1":…} / {"ymin":…} — бывает у моделей
        keys = [("x1", "y1", "x2", "y2"), ("xmin", "ymin", "xmax", "ymax"), ("left", "top", "right", "bottom")]
        for names in keys:
            if all(name in raw for name in names):
                raw = [raw[name] for name in names]
                break
        else:
            return None
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        return None
    try:
        values = [float(v) for v in raw]
    except (TypeError, ValueError):
        return None
    return values if all(v == v and abs(v) < 1e7 for v in values) else None  # отсекаем NaN и мусор


@dataclass(frozen=True)
class RawItem:
    kind: str
    box: tuple[float, float, float, float]  # как прислала модель
    answer: str


def parse_items(text: str, box_key: str) -> list[RawItem]:
    """Разбирает ответ модели. Битые элементы пропускаются, а не ломают весь ответ.

    box_key: "box_2d" (Gemini, [ymin, xmin, ymax, xmax] из 0–1000) или "box" (Claude, [x1, y1, x2, y2]).
    """
    data = _json_payload(text)
    items = data.get("items", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    result = []
    for item in items[:MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        box = _numbers(item.get(box_key, item.get("box", item.get("box_2d"))))
        answer = item.get("answer")
        if box is None or not isinstance(answer, (str, int, float)) or isinstance(answer, bool):
            continue
        answer = " ".join(str(answer).split())
        if not answer:
            continue
        if len(answer) > ANSWER_MAX_CHARS:
            answer = answer[:ANSWER_MAX_CHARS - 1] + "…"
        kind = item.get("kind") if item.get("kind") in KINDS else "question"
        result.append(RawItem(kind, tuple(box), answer))
    return result


# ---------- координаты ----------

Box = tuple[int, int, int, int]  # x1, y1, x2, y2 в физических пикселях рабочего стола


def _clamp_box(x1: float, y1: float, x2: float, y2: float, monitor: Monitor) -> Box | None:
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    right, bottom = monitor.left + monitor.width - 1, monitor.top + monitor.height - 1
    x1, x2 = min(max(x1, monitor.left), right), min(max(x2, monitor.left), right)
    y1, y2 = min(max(y1, monitor.top), bottom), min(max(y2, monitor.top), bottom)
    return round(x1), round(y1), round(x2), round(y2)


def gemini_box_to_screen(box_2d, capture: Capture) -> Box | None:
    """[ymin, xmin, ymax, xmax] из 0–1000 → пиксели экрана. Нормировка — к присланной картинке, а у неё
    те же пропорции, что у монитора, так что множитель — размер монитора."""
    ymin, xmin, ymax, xmax = box_2d
    m = capture.monitor
    to_x = lambda v: m.left + v / GEMINI_SCALE * m.width  # noqa: E731
    to_y = lambda v: m.top + v / GEMINI_SCALE * m.height  # noqa: E731
    return _clamp_box(to_x(xmin), to_y(ymin), to_x(xmax), to_y(ymax), m)


def pixel_box_to_screen(box, capture: Capture) -> Box | None:
    """[x1, y1, x2, y2] в пикселях присланной картинки → пиксели экрана."""
    x1, y1, x2, y2 = box
    m = capture.monitor
    return _clamp_box(m.left + x1 * capture.scale_x, m.top + y1 * capture.scale_y,
                      m.left + x2 * capture.scale_x, m.top + y2 * capture.scale_y, m)


def screen_to_image(x: float, y: float, capture: Capture) -> tuple[float, float]:
    return (x - capture.monitor.left) / capture.scale_x, (y - capture.monitor.top) / capture.scale_y


# ---------- цвет ----------

# Яркие цвета для меток. Обводка — чёрная или белая, какая контрастнее с заливкой: так буквы отделяются от фона.
PALETTE = (
    "#ff1fa8",  # маджента — на светлом
    "#0090ff",  # синий — на светлом розово-красном
    "#ffe600",  # жёлтый — на тёмном
    "#00f0ff",  # циан — на тёмном жёлто-красном
    "#39ff14",  # салатовый — на тёмном синем
)


def _luminance(rgb: tuple[float, float, float]) -> float:
    def channel(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def _hex_rgb(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def _hue_distance(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    """0…0.5 по кругу оттенков; для серого фона оттенка нет — считаем максимальным расстоянием."""
    ha, _, sa = colorsys.rgb_to_hls(*(c / 255 for c in a))
    hb, _, sb = colorsys.rgb_to_hls(*(c / 255 for c in b))
    if sa < 0.15 or sb < 0.15:
        return 0.5
    d = abs(ha - hb) % 1.0
    return min(d, 1 - d)


def pick_colors(background: tuple[float, float, float]) -> tuple[str, str]:
    """Цвет метки (заливка, обводка) под средний цвет фона: контраст по яркости плюс отличие по оттенку."""
    def score(color: str) -> float:
        fill = _hex_rgb(color)
        return _contrast(fill, background) + 4 * _hue_distance(fill, background)

    fill = max(PALETTE, key=score)
    black, white = (0, 0, 0), (255, 255, 255)
    outline = "#000000" if _contrast(_hex_rgb(fill), black) >= _contrast(_hex_rgb(fill), white) else "#ffffff"
    return fill, outline


def background_color(image: Image.Image, box: tuple[float, float, float, float]) -> tuple[float, float, float]:
    """Средний цвет области картинки (x1, y1, x2, y2), обрезанной по краям."""
    x1, x2 = sorted((box[0], box[2]))
    y1, y2 = sorted((box[1], box[3]))
    x1, x2 = max(0, int(x1)), min(image.width, int(x2) + 1)
    y1, y2 = max(0, int(y1)), min(image.height, int(y2) + 1)
    if x2 <= x1 or y2 <= y1:
        return 255.0, 255.0, 255.0
    mean = ImageStat.Stat(image.crop((x1, y1, x2, y2)).convert("RGB")).mean
    return mean[0], mean[1], mean[2]


# ---------- метки ----------

@dataclass(frozen=True)
class Mark:
    """Что нарисовать: точку в dot и ответ, начиная с text_at (левый край, середина строки). Пиксели экрана."""

    kind: str
    answer: str
    box: Box
    dot: tuple[int, int]
    text_at: tuple[int, int]
    color: str
    outline: str


def place(kind: str, box: Box) -> tuple[tuple[int, int], tuple[int, int]]:
    """Где точка и где начинается текст ответа:
    пропуск — точка у левого края пропуска, ответ вписывается в него; вариант — точка слева от варианта (у кружка),
    буква — после текста варианта (слева могут быть соседние варианты); открытый вопрос — точка и ответ после вопроса."""
    x1, y1, x2, y2 = box
    cy = (y1 + y2) // 2
    if kind == "blank":
        return (x1 + DOT_GAP, cy), (x1 + DOT_GAP + TEXT_GAP, cy)
    if kind == "choice":
        return (x1 - DOT_GAP, cy), (x2 + DOT_GAP, cy)
    return (x2 + DOT_GAP, cy), (x2 + DOT_GAP + TEXT_GAP, cy)


def make_marks(items: list[RawItem], capture: Capture, convention: str, text_px: int = 14) -> list[Mark]:
    """convention: "gemini" (box_2d 0–1000) или "pixels" (пиксели присланной картинки)."""
    convert = gemini_box_to_screen if convention == "gemini" else pixel_box_to_screen
    marks = []
    for item in items:
        box = convert(item.box, capture)
        if box is None:
            continue
        dot, text_at = place(item.kind, box)
        # Цвет — по фону там, где будет текст: полоса высотой в строку от точки до конца текста
        width = text_px * (len(item.answer) * 0.6 + 2)
        x_from, x_to = min(dot[0], text_at[0]), max(dot[0], text_at[0] + width)
        ix1, iy1 = screen_to_image(x_from, dot[1] - text_px, capture)
        ix2, iy2 = screen_to_image(x_to, dot[1] + text_px, capture)
        color, outline = pick_colors(background_color(capture.image, (ix1, iy1, ix2, iy2)))
        marks.append(Mark(item.kind, item.answer, box, dot, text_at, color, outline))
    return marks


# ---------- запрос к модели ----------

@dataclass
class ScanResult:
    marks: list[Mark] = field(default_factory=list)
    provider: str = ""
    model: str = ""
    usage: Usage | None = None
    seconds: float = 0.0

    @property
    def cost_text(self) -> str:
        cost = self.usage.cost if self.usage else None
        return format_cost(cost) if cost else ""


def _instructions(cfg: dict, pack) -> str:
    from .config import active_preset

    text = SYSTEM_PROMPT
    preset = active_preset(cfg)
    if preset and preset.get("context"):
        text += f"\n\nКонтекст от пользователя (пресет «{preset['name']}»):\n{preset['context']}"
    if pack is not None and pack.whole:
        text += "\n\nК запросу приложены файлы пользователя: " + ", ".join(f"«{f.name}»" for f in pack.whole) + \
                ". Если задания связаны с ними — опирайся на них."
    return text


def _ask_gemini(cfg: dict, capture: Capture, pack, on_usage: Callable[[Usage], None]) -> tuple[str, str]:
    from google import genai
    from google.genai import types

    from .gemini_client import _file_parts, _thinking, _usage
    from .llm import resolve_api_key

    model = cfg["gemini"]["answer_model"]
    config = types.GenerateContentConfig(
        system_instruction=_instructions(cfg, pack) + "\n" + GEMINI_LOCATION,
        response_mime_type="application/json",
        response_schema=GlassItems,
        thinking_config=_thinking(cfg["gemini"]["answer_thinking"]),
    )
    contents = [*(_file_parts(pack.whole) if pack else []),
                types.Part.from_bytes(data=capture.jpeg, mime_type="image/jpeg"),
                "Найди задания на этом снимке экрана и ответь на них."]
    client = genai.Client(api_key=resolve_api_key(cfg, "gemini"))
    try:
        response = client.models.generate_content(model=model, contents=contents, config=config)
    finally:
        client.close()
    if (usage := _usage(model, response.usage_metadata)) is not None:
        on_usage(usage)
    return response.text or "", model


def _ask_claude(cfg: dict, capture: Capture, pack, on_usage: Callable[[Usage], None]) -> tuple[str, str]:
    from .claude_client import _client, _file_blocks, _usage
    from .llm import resolve_api_key

    model = cfg["claude"]["answer_model"]
    location = CLAUDE_LOCATION.format(w=capture.image.width, h=capture.image.height)
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(capture.jpeg).decode("ascii")}}
    content = [*(_file_blocks(pack.whole) if pack else []), image,
               {"type": "text", "text": f"Найди задания на этом снимке экрана и ответь на них. {location}"}]
    with _client(resolve_api_key(cfg, "claude")) as client:
        response = client.messages.create(
            model=model, max_tokens=MAX_TOKENS,
            system=[{"type": "text", "text": _instructions(cfg, pack) + "\n" + location}],
            output_config={"effort": cfg["glass"]["claude_effort"] or "medium",
                           "format": {"type": "json_schema", "schema": CLAUDE_SCHEMA}},
            messages=[{"role": "user", "content": content}],
        )
    on_usage(_usage(response.model or model, response.usage))
    if response.stop_reason == "refusal":
        from .i18n import msg

        raise RuntimeError(msg("error.refusal"))
    return "".join(block.text for block in response.content if block.type == "text"), model


def ask(cfg: dict, capture: Capture, provider: str, on_usage: Callable[[Usage], None] | None = None,
        use_files: bool = True) -> ScanResult:
    """Один запрос к модели → метки на экране. Бросает исключение при ошибке сети или ключа."""
    import time

    from .llm import build_pack

    on_usage = on_usage or (lambda usage: None)
    pack = build_pack(cfg) if use_files else None
    recorded: list[Usage] = []

    def record(usage: Usage) -> None:
        recorded.append(usage)
        on_usage(usage)

    started = time.monotonic()
    if provider == "claude":
        text, model = _ask_claude(cfg, capture, pack, record)
        items = parse_items(text, "box")
        marks = make_marks(items, capture, "pixels")
    else:
        text, model = _ask_gemini(cfg, capture, pack, record)
        items = parse_items(text, "box_2d")
        marks = make_marks(items, capture, "gemini")
    log.info("Стекло: %s нашёл %d меток за %.1f с", model, len(marks), time.monotonic() - started)
    return ScanResult(marks, provider, model, recorded[-1] if recorded else None, time.monotonic() - started)


def choose_provider(cfg: dict, spent_today_claude: float) -> str:
    """Сервис из настроек; если у Claude исчерпан дневной лимит и есть ключ Gemini — Gemini."""
    from .llm import provider, resolve_api_key

    name = provider(cfg)
    limit = cfg["claude"]["daily_limit"]
    if name == "claude" and limit and spent_today_claude >= limit and resolve_api_key(cfg, "gemini"):
        return "gemini"
    return name
