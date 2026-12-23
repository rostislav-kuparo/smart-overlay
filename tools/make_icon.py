"""Рисует значок приложения: облачко с вопросом из «жидкого стекла» на прозрачном фоне.

Результат — smart_overlay/assets/icon.png и icon.ico. Запуск: python tools/make_icon.py [папка]
Стекло считается по форме: расстояние до края → выпуклость → наклон поверхности → преломление цвета, блики и кромка.
"""

import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

SIZE = 1024  # рисуем крупно и уменьшаем — так края получаются сглаженными
ASSETS = Path(__file__).resolve().parent.parent / "smart_overlay" / "assets"
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
SMALL = 32  # до этого размера знак вопроса крупнее, а стекло плотнее: иначе в трее его не разобрать

PALETTE = np.array([(214, 112, 255), (128, 92, 255), (40, 132, 255), (24, 226, 255)], float) / 255
LIGHT = np.array((-0.45, -0.75, 0.55)) / np.linalg.norm((-0.45, -0.75, 0.55))


def smoothstep(low: float, high: float, value: np.ndarray) -> np.ndarray:
    t = np.clip((value - low) / (high - low), 0, 1)
    return t * t * (3 - 2 * t)


def bubble_distance(x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Расстояние до края облачка (внутри — отрицательное). Хвостик перетекает в тело, как капля."""
    dx, dy, radius = np.abs(x - 512) - (456 - 330), np.abs(y - 440) - (384 - 330), 330
    body = np.hypot(np.maximum(dx, 0), np.maximum(dy, 0)) + np.minimum(np.maximum(dx, dy), 0) - radius
    ax, ay, ar, bx, by, br = 330, 700, 120, 205, 948, 34  # капсула, сужающаяся к кончику
    t = np.clip(((x - ax) * (bx - ax) + (y - ay) * (by - ay)) / ((bx - ax) ** 2 + (by - ay) ** 2), 0, 1)
    tail = np.hypot(x - ax - t * (bx - ax), y - ay - t * (by - ay)) - (ar + (br - ar) * t)
    k = 90.0
    h = np.clip(0.5 + 0.5 * (tail - body) / k, 0, 1)
    return tail * (1 - h) + body * h - k * h * (1 - h)


def slopes(height: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    gy, gx = np.gradient(height)
    length = np.sqrt(gx**2 + gy**2 + 1)
    return -gx / length, -gy / length, 1 / length


def palette(t: np.ndarray) -> np.ndarray:
    t = np.clip(t, 0, 1) * (len(PALETTE) - 1)
    return np.stack([np.interp(t, range(len(PALETTE)), PALETTE[:, c]) for c in range(3)], axis=-1)


def soften(values: np.ndarray, radius: int) -> np.ndarray:
    """Размытие без потери точности (три прохода среднего): убирает залом там, где сходятся склоны."""
    for _ in range(3):
        for axis in (0, 1):
            total = np.cumsum(np.pad(values, [(radius + 1, radius) if a == axis else (0, 0) for a in (0, 1)], "edge"), axis)
            width, length = 2 * radius + 1, values.shape[axis]
            values = (np.take(total, range(width, width + length), axis) - np.take(total, range(length), axis)) / width
    return values


def blur(values: np.ndarray, radius: float) -> np.ndarray:
    image = Image.fromarray((np.clip(values, 0, 1) * 255).astype(np.uint8))
    return np.asarray(image.filter(ImageFilter.GaussianBlur(radius)), float) / 255


def render(small: bool = False) -> Image.Image:
    y, x = np.mgrid[0:SIZE, 0:SIZE].astype(float)
    distance = bubble_distance(x, y)
    inside = np.clip(0.5 - distance, 0, 1)
    bevel = 210.0
    edge = 1 - np.clip(-distance / bevel, 0, 1)  # 1 у края, 0 в плоской середине
    edge = soften(edge, 12)
    height = soften(np.sqrt(np.clip(1 - edge**2, 0, 1)) * bevel * 0.62, 12)
    nx, ny, nz = slopes(height)

    # Цвет: у наклонных краёв стекло «загибает» то, что за ним, — градиент смещается по наклону
    t = -0.06 + 1.12 * (0.34 * x + 0.66 * y) / SIZE - 0.30 * ny - 0.14 * nx
    color = palette(t)
    alpha = (0.88 if small else 0.70) + (0.10 if small else 0.27) * edge**2.2

    def light(amount: np.ndarray, tint=(1.0, 1.0, 1.0)) -> None:
        nonlocal color, alpha
        amount = np.clip(amount, 0, 1)
        color = color * (1 - amount[..., None]) + np.array(tint) * amount[..., None]
        alpha = np.maximum(alpha, amount * 0.98)

    # Глубина: снизу изнутри темнее, у нижней кромки собирается прошедший свет
    color = color * (1 - 0.30 * (smoothstep(0.35, 1, edge) * np.clip(-ny * -1, 0, 1)))[..., None]
    caustic = np.exp(-(((x - 610) / 300) ** 2 + ((y - 716) / 62) ** 2))
    light(0.62 * caustic * smoothstep(20, 70, -distance), (0.72, 0.97, 1.0))
    # Блик-полумесяц сверху: отражение неба на выпуклости, снизу его обрезает дуга
    arc = np.hypot((x - 512) / 1.75, y - 640) - 330
    crescent = smoothstep(30, 44, -distance) * smoothstep(-8, 60, arc) * (1 - smoothstep(90, 400, y))
    light((0.50 if small else 0.66) * crescent)
    # Острый блик от лампы и кромка: ярче там, где край повёрнут к свету, и с обратной стороны
    facing = nx * LIGHT[0] + ny * LIGHT[1] + nz * LIGHT[2]
    light(0.85 * np.clip(facing, 0, 1) ** 26 * smoothstep(8, 40, -distance))
    ex, ey = np.gradient(distance)[1], np.gradient(distance)[0]
    turn = ex * LIGHT[0] + ey * LIGHT[1]
    rim = np.exp(-(((-distance - 13) / 9) ** 2))
    light(rim * (0.22 + 0.78 * smoothstep(0.1, 0.9, turn) + 0.45 * smoothstep(0.35, 0.9, -turn)))

    # Знак вопроса — толстое молочное стекло: своя выпуклость и тень на облачко
    font = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf", 660 if small else 560)
    layer = Image.new("L", (SIZE, SIZE), 0)
    ImageDraw.Draw(layer).text((512, 440), "?", font=font, fill=255, anchor="mm",
                               stroke_width=22 if small else 10, stroke_fill=255)
    sign = np.asarray(layer, float) / 255
    shadow = np.roll(blur(sign, 20), (20, 10), (0, 1)) * (1 - sign)
    color = color * (1 - 0.50 * shadow[..., None]) + np.array((0.16, 0.10, 0.55)) * 0.50 * shadow[..., None]
    alpha = np.maximum(alpha, 0.85 * shadow * inside)
    swell = blur(sign, 16) * sign
    sx, sy, _ = slopes(swell * 60)
    lit = np.clip(sx * LIGHT[0] + sy * LIGHT[1], -1, 1)
    milk = np.array((0.95, 0.965, 1.0)) + 0.35 * np.clip(lit, 0, 1)[..., None] \
        - np.array((0.42, 0.34, 0.10)) * np.clip(-lit, 0, 1)[..., None]
    milk = milk - np.array((0.16, 0.11, 0.0)) * smoothstep(250, 680, y)[..., None]
    color = color * (1 - sign[..., None]) + np.clip(milk, 0, 1) * sign[..., None]
    alpha = np.maximum(alpha, 0.98 * sign)

    pixels = np.dstack([np.clip(color, 0, 1), np.clip(alpha, 0, 1) * inside])
    return Image.fromarray((pixels * 255 + 0.5).astype(np.uint8), "RGBA")


def shrink(image: Image.Image, size: int) -> Image.Image:
    """Уменьшение с умноженной прозрачностью — иначе по краям вылезла бы кайма."""
    return image.convert("RGBa").resize((size, size), Image.Resampling.LANCZOS).convert("RGBA")


def main() -> None:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else ASSETS
    folder.mkdir(parents=True, exist_ok=True)
    large, small = render(), render(small=True)
    shrink(large, 256).save(folder / "icon.png")
    frames = [shrink(small if size <= SMALL else large, size) for size in ICO_SIZES]
    frames[-1].save(folder / "icon.ico", sizes=[(size, size) for size in ICO_SIZES], append_images=frames[:-1])


if __name__ == "__main__":
    main()
