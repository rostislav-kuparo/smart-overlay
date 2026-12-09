"""Письмо на стекле: перевод координат, разбор ответа модели, выбор цвета меток."""

import copy

import pytest
from PIL import Image

from smart_overlay import glass
from smart_overlay.config import DEFAULTS, validate

PRIMARY = glass.Monitor(1, 0, 0, 3840, 2160)
SECOND = glass.Monitor(2, 3840, 705, 1920, 1080)


def capture(monitor: glass.Monitor, size: tuple[int, int] | None = None, color="white") -> glass.Capture:
    return glass.Capture(monitor, Image.new("RGB", size or (monitor.width, monitor.height), color))


# ---------- размер снимка ----------

def test_fit_size_keeps_aspect_and_max_side():
    assert glass.fit_size(3840, 2160, 2560, "gemini") == (2560, 1440)
    assert glass.fit_size(1920, 1080, 2560, "gemini") == (1920, 1080)  # не увеличиваем


def test_fit_size_respects_claude_limits():
    w, h = glass.fit_size(3840, 2160, 3840, "claude")
    assert max(w, h) <= glass.CLAUDE_MAX_SIDE
    assert w * h <= glass.CLAUDE_MAX_PIXELS * 1.001
    assert abs(w / h - 3840 / 2160) < 0.01


def test_prepare_remembers_scale():
    full = Image.new("RGB", (3840, 2160), "white")
    cap = glass.prepare(full, PRIMARY, 2560, "gemini")
    assert cap.image.size == (2560, 1440)
    assert cap.scale_x == pytest.approx(1.5) and cap.scale_y == pytest.approx(1.5)
    assert cap.jpeg[:2] == b"\xff\xd8"


# ---------- координаты ----------

def test_gemini_box_uses_monitor_size_and_offset():
    cap = capture(SECOND, (1280, 720))  # картинка меньше монитора — для 0–1000 это не важно
    assert glass.gemini_box_to_screen([500, 250, 600, 750], cap) == (3840 + 480, 705 + 540, 3840 + 1440, 705 + 648)


def test_pixel_box_scales_and_offsets():
    cap = capture(glass.Monitor(2, 3840, 705, 3840, 2160), (2560, 1440))
    assert glass.pixel_box_to_screen([100, 200, 300, 240], cap) == (3840 + 150, 705 + 300, 3840 + 450, 705 + 360)


def test_boxes_with_swapped_corners_and_outside_monitor_are_fixed():
    cap = capture(PRIMARY, (2560, 1440))
    x1, y1, x2, y2 = glass.pixel_box_to_screen([300, 240, -50, 5000], cap)
    assert (x1, y1, x2, y2) == (0, 360, 450, 2159)
    assert glass.gemini_box_to_screen([1100, -20, 900, 50], cap) == (0, 1944, 192, 2159)


def test_screen_to_image_is_inverse():
    cap = capture(glass.Monitor(2, 3840, 705, 3840, 2160), (2560, 1440))
    box = glass.pixel_box_to_screen([100, 200, 300, 240], cap)
    assert glass.screen_to_image(box[0], box[1], cap) == pytest.approx((100, 200))


def test_place_dot_per_kind():
    box = (100, 200, 300, 220)
    gap, text = glass.DOT_GAP, glass.TEXT_GAP
    assert glass.place("blank", box) == ((100 + gap, 210), (100 + gap + text, 210))  # ответ — внутри пропуска
    assert glass.place("choice", box) == ((100 - gap, 210), (300 + gap, 210))  # точка у кружка, буква после текста
    assert glass.place("question", box) == ((300 + gap, 210), (300 + gap + text, 210))  # после вопроса


def test_make_marks_both_conventions_agree():
    cap = capture(SECOND, (1280, 720))
    from_gemini = glass.make_marks([glass.RawItem("blank", (500, 250, 600, 750), "Au")], cap, "gemini")
    from_pixels = glass.make_marks([glass.RawItem("blank", (320, 360, 960, 432), "Au")], cap, "pixels")
    assert from_gemini[0].box == from_pixels[0].box
    assert from_gemini[0].dot == (3840 + 480 + glass.DOT_GAP, 705 + 594)


# ---------- монитор ----------

def test_pick_monitor():
    monitors = [PRIMARY, SECOND]
    assert glass.pick_monitor(monitors, 0, (4000, 800)) == SECOND
    assert glass.pick_monitor(monitors, "cursor", (100, 100)) == PRIMARY
    assert glass.pick_monitor(monitors, 0, None) == PRIMARY  # курсор неизвестен — основной
    assert glass.pick_monitor(monitors, 2, (100, 100)) == SECOND
    assert glass.pick_monitor(monitors, 7, (100, 100)) == PRIMARY  # такого монитора нет


# ---------- ответ модели ----------

def test_parse_items_from_fenced_json_with_text_around():
    text = 'Вот ответ:\n```json\n{"items": [{"kind": "blank", "box_2d": [1, 2, 3, 4], "answer": " Au "}]}\n```'
    assert glass.parse_items(text, "box_2d") == [glass.RawItem("blank", (1.0, 2.0, 3.0, 4.0), "Au")]


def test_parse_items_skips_malformed():
    text = """{"items": [
        {"kind": "choice", "box": [10, 20, 30, 40], "answer": "C"},
        {"kind": "blank", "answer": "нет рамки"},
        {"kind": "blank", "box": [1, 2, 3], "answer": "три числа"},
        {"kind": "blank", "box": ["a", 2, 3, 4], "answer": "буквы"},
        {"kind": "blank", "box": [1, 2, 3, NaN], "answer": "NaN"},
        {"kind": "blank", "box": [1, 2, 3, 4], "answer": ""},
        {"kind": "blank", "box": [1, 2, 3, 4], "answer": true},
        {"kind": "blank", "box": [1, 2, 3, 4]},
        "строка",
        {"kind": "weird", "box": {"x1": 5, "y1": 6, "x2": 7, "y2": 8}, "answer": 56}
    ]}"""
    items = glass.parse_items(text, "box")
    assert items == [
        glass.RawItem("choice", (10.0, 20.0, 30.0, 40.0), "C"),
        glass.RawItem("question", (5.0, 6.0, 7.0, 8.0), "56"),  # неизвестный вид → question, число → текст
    ]


def test_parse_items_accepts_bare_list_and_truncates_long_answers():
    text = '[{"kind": "question", "box": [1, 2, 3, 4], "answer": "' + "слово " * 20 + '"}]'
    (item,) = glass.parse_items(text, "box")
    assert len(item.answer) == glass.ANSWER_MAX_CHARS and item.answer.endswith("…")


def test_parse_items_empty_and_broken():
    assert glass.parse_items('{"items": []}', "box") == []
    assert glass.parse_items('{"items": "нет"}', "box") == []
    with pytest.raises(ValueError):
        glass.parse_items("модель ответила текстом", "box")


# ---------- цвет ----------

@pytest.mark.parametrize("background", [(255, 255, 255), (0, 0, 0), (128, 128, 128), (30, 31, 34), (240, 240, 230),
                                        (250, 200, 230), (60, 50, 0), (0, 0, 90), (255, 230, 0)])
def test_colors_contrast_with_background(background):
    fill, outline = glass.pick_colors(background)
    fill_rgb, outline_rgb = glass._hex_rgb(fill), glass._hex_rgb(outline)
    # Заливка отличается от фона по яркости или по оттенку, а обводка — противоположной яркости к заливке
    assert glass._contrast(fill_rgb, background) >= 2.5 or glass._hue_distance(fill_rgb, background) >= 0.25
    assert glass._contrast(fill_rgb, outline_rgb) >= 4


def test_colors_light_vs_dark():
    assert glass.pick_colors((255, 255, 255))[0] in ("#ff1fa8", "#0090ff")  # на белом — маджента или синий
    assert glass.pick_colors((0, 0, 0))[0] in ("#ffe600", "#00f0ff", "#39ff14")  # на чёрном — яркий светлый
    assert glass.pick_colors((60, 50, 0))[0] != "#ffe600"  # на тёмно-жёлтом — не жёлтый
    assert glass.pick_colors((250, 160, 220))[0] != "#ff1fa8"  # на розовом — не маджента


def test_mark_color_follows_local_background():
    image = Image.new("RGB", (200, 100), "white")
    image.paste((0, 0, 0), (100, 0, 200, 100))  # правая половина чёрная
    cap = glass.Capture(glass.Monitor(1, 0, 0, 200, 100), image)
    items = [glass.RawItem("blank", (10, 40, 60, 60), "a"), glass.RawItem("blank", (120, 40, 180, 60), "b")]
    light, dark = glass.make_marks(items, cap, "pixels", text_px=10)
    assert light.color == glass.pick_colors((255, 255, 255))[0]
    assert dark.color == glass.pick_colors((0, 0, 0))[0]


def test_background_color_outside_image():
    image = Image.new("RGB", (10, 10), (10, 20, 30))
    assert glass.background_color(image, (2, 2, 6, 6)) == pytest.approx((10, 20, 30))
    assert glass.background_color(image, (50, 50, 60, 60)) == (255.0, 255.0, 255.0)


# ---------- сервис и настройки ----------

def test_choose_provider_falls_back_when_claude_limit_reached(monkeypatch):
    cfg = copy.deepcopy(DEFAULTS)
    cfg["ai"]["provider"] = "claude"
    cfg["claude"]["daily_limit"] = 1.0
    cfg["gemini"]["api_key"] = "AIza-test"
    assert glass.choose_provider(cfg, 0.5) == "claude"
    assert glass.choose_provider(cfg, 1.0) == "gemini"
    cfg["gemini"]["api_key"] = ""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    assert glass.choose_provider(cfg, 1.0) == "claude"  # без ключа Gemini — пусть Claude скажет про лимит сам


def test_default_hotkeys_do_not_clash():
    _, errors = validate({"hotkeys": dict(DEFAULTS["hotkeys"])}, DEFAULTS)
    assert errors == {}
    assert DEFAULTS["hotkeys"]["glass"] and DEFAULTS["hotkeys"]["glass_rescan"]
    assert DEFAULTS["glass"]["enabled"] is True
