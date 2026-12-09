"""Точность «письма на стекле»: рисует тестовые задания с известными местами ответов, отправляет их Gemini и Claude
и меряет, насколько метки промахиваются (в пикселях экрана).

    python tools/glass_accuracy.py --out <папка> [--providers gemini claude] [--claude-model claude-sonnet-5-5]

Ключи берутся из настроек программы (config.toml) или переменных окружения. Без --run только рисует картинки.
Для каждого случая в --out кладутся картинка и она же с метками: зелёные рамки — где должно быть, цветные точки —
куда попала модель.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from smart_overlay import glass  # noqa: E402

FONT_DIR = Path("C:/Windows/Fonts")


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for name in (("segoeuib.ttf", "arialbd.ttf") if bold else ("segoeui.ttf", "arial.ttf")):
        if (FONT_DIR / name).exists():
            return ImageFont.truetype(str(FONT_DIR / name), size)
    return ImageFont.load_default(size)


# ---------- задания ----------

CHOICES = [
    ("Яка столиця Франції?", ["Берлін", "Мадрид", "Париж", "Рим"], "C"),
    ("2 + 2 × 2 = ?", ["6", "8", "4", "10"], "A"),
    ("Which planet is known as the Red Planet?", ["Venus", "Mars", "Jupiter", "Saturn"], "B"),
    ("H₂O — це…", ["сіль", "кислота", "вода", "метан"], "C"),
]
BLANKS = [  # (до пропуска, после, правильные ответы)
    ("The chemical symbol for gold is", ".", ["au"]),
    ("Столиця України —", ".", ["київ", "киев", "kyiv"]),
    ("7 × 8 =", "", ["56"]),
    ("Water boils at", "°C at sea level.", ["100"]),
]
QUESTIONS = [
    ("Хто написав «Кобзар»?", ["шевченко"]),
    ("Скільки днів у високосному році?", ["366"]),
    ("What is the square root of 81?", ["9"]),
]


@dataclass
class Truth:
    kind: str
    box: tuple[int, int, int, int]  # пиксели картинки (= пиксели монитора)
    answers: list[str]
    options: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)  # для choice: буква → рамка


@dataclass
class Case:
    name: str
    width: int
    height: int
    text_px: int  # размер шрифта на экране
    dark: bool = False
    horizontal_options: bool = False
    margin: int = 0  # левый отступ содержимого, как у страницы в браузере
    monitor_offset: tuple[int, int] = (0, 0)  # где монитор на общем рабочем столе


CASES = [
    Case("1080p", 1920, 1080, 17, margin=160),
    Case("1366x768_small", 1366, 768, 15, margin=60, horizontal_options=True),
    Case("1440p_dark", 2560, 1440, 24, dark=True, margin=400),
    Case("4k_150pct", 3840, 2160, 33, margin=700, horizontal_options=True),
    Case("4k_100pct_small", 3840, 2160, 22, margin=300),
    Case("second_monitor", 1920, 1080, 20, margin=40, monitor_offset=(3840, 705), horizontal_options=True),
]


def render(case: Case) -> tuple[Image.Image, list[Truth]]:
    bg, fg, muted, line = ("#1e1f22", "#dcdcdc", "#8a8a8a", "#5a5a5a") if case.dark else \
        ("#ffffff", "#1a1a1a", "#666666", "#9a9a9a")
    image = Image.new("RGB", (case.width, case.height), bg)
    draw = ImageDraw.Draw(image)
    s = case.text_px
    regular, bold = font(s), font(s, bold=True)
    title = font(round(s * 1.4), bold=True)
    x0 = case.margin + s
    y = round(s * 1.5)
    # «Шапка» браузера, чтобы модель видела и не-задания
    draw.rectangle((0, 0, case.width, round(s * 2.2)), fill="#2b2d31" if case.dark else "#eef0f3")
    draw.text((s, round(s * 0.5)), "<  >  C   https://quiz.example.edu/test/42", font=font(round(s * 0.8)), fill=muted)
    y += round(s * 2)
    draw.text((x0, y), "Тест / Quiz — варіант 3", font=title, fill=fg)
    y += round(s * 2.6)
    truths: list[Truth] = []
    number = 1
    step = round(s * 1.75)

    draw.text((x0, y), "Частина 1. Оберіть правильну відповідь", font=bold, fill=fg)
    y += step
    for question, options, correct in CHOICES:
        draw.text((x0, y), f"{number}. {question}", font=regular, fill=fg)
        y += step
        boxes: dict[str, tuple[int, int, int, int]] = {}
        x = x0 + 2 * s
        for letter, option in zip("ABCD", options):
            text = f"{letter}) {option}"
            # Кружок перед вариантом, как в тестах
            r = s // 3
            cy = y + s * 0.62
            draw.ellipse((x, cy - r, x + 2 * r, cy + r), outline=line, width=max(1, s // 12))
            tx = x + 2 * r + s // 2
            draw.text((tx, y), text, font=regular, fill=fg)
            l, t, rr, b = draw.textbbox((tx, y), text, font=regular)
            boxes[letter] = (x, min(t, round(cy - r)), rr, max(b, round(cy + r)))
            if case.horizontal_options:
                x = rr + 3 * s
            else:
                y += round(s * 1.5)
        if case.horizontal_options:
            y += round(s * 1.5)
        truths.append(Truth("choice", boxes[correct], [correct.lower()], boxes))
        y += round(s * 0.6)
        number += 1

    y += round(s * 0.6)
    draw.text((x0, y), "Частина 2. Заповніть пропуски", font=bold, fill=fg)
    y += step
    for i, (before, after, answers) in enumerate(BLANKS):
        prefix = f"{number}. {before} "
        draw.text((x0, y), prefix, font=regular, fill=fg)
        bx = draw.textbbox((x0, y), prefix, font=regular)[2] + s // 4
        width = round(s * 5.5)
        if i == 2:  # пустое поле в рамке, как в онлайн-тестах
            box = (bx, y - s // 6, bx + width, y + round(s * 1.25))
            draw.rectangle(box, outline=line, width=max(1, s // 12))
        else:  # линия подчёркивания
            base = y + round(s * 1.1)
            draw.line((bx, base, bx + width, base), fill=fg, width=max(1, s // 14))
            box = (bx, y, bx + width, base + 2)
        draw.text((bx + width + s // 4, y), after, font=regular, fill=fg)
        truths.append(Truth("blank", box, answers))
        y += step
        number += 1

    y += round(s * 0.6)
    draw.text((x0, y), "Частина 3. Дайте коротку відповідь", font=bold, fill=fg)
    y += step
    for question, answers in QUESTIONS:
        text = f"{number}. {question}"
        draw.text((x0, y), text, font=regular, fill=fg)
        truths.append(Truth("question", draw.textbbox((x0, y), text, font=regular), answers))
        y += step
        number += 1
    if y > case.height:
        raise ValueError(f"{case.name}: content does not fit ({y} > {case.height})")
    return image, truths


# ---------- оценка ----------

def center(box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def distance(a, b) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def evaluate(truths: list[Truth], marks: list[glass.Mark], offset: tuple[int, int]) -> list[dict]:
    """Каждому заданию — ближайшая метка (метка достаётся одному заданию). Ошибка — в пикселях экрана."""
    ox, oy = offset
    shift = lambda box: (box[0] + ox, box[1] + oy, box[2] + ox, box[3] + oy)  # noqa: E731
    free = list(marks)
    rows = []
    for truth in truths:
        target = shift(truth.box)
        if truth.kind == "choice":  # ищем метку рядом с любым вариантом этого вопроса
            candidates = [(min(distance(center(m.box), center(shift(b))) for b in truth.options.values()), m)
                          for m in free]
        else:
            candidates = [(distance(center(m.box), center(target)), m) for m in free]
        candidates = [c for c in candidates if c[0] < 6 * (truth.box[3] - truth.box[1]) + 40]
        if not candidates:
            rows.append({"kind": truth.kind, "found": False})
            continue
        _, mark = min(candidates, key=lambda c: c[0])
        free.remove(mark)
        answer = mark.answer.strip().lower().rstrip(").")
        correct = any(a in answer for a in truth.answers) if truth.kind != "choice" else \
            answer[:1] == truth.answers[0]
        if truth.kind == "choice":  # место сравниваем с вариантом, который выбрала модель
            chosen = truth.options.get(answer[:1].upper())
            target = shift(chosen) if chosen else target
        expected_dot, _ = glass.place(truth.kind, target)
        line = max(12, target[3] - target[1])
        rows.append({
            "kind": truth.kind, "found": True, "correct": correct, "answer": mark.answer,
            "center_err": distance(center(mark.box), center(target)),
            "dot_err": distance(mark.dot, expected_dot),
            # «Попала»: точка на той же строке (по вертикали — не дальше половины строки) и рядом по горизонтали
            "inside": abs(mark.dot[1] - expected_dot[1]) <= 0.5 * line
            and abs(mark.dot[0] - expected_dot[0]) <= 1.5 * line,
        })
    return rows


def annotate(image: Image.Image, truths: list[Truth], marks: list[glass.Mark], offset) -> Image.Image:
    out = image.copy()
    draw = ImageDraw.Draw(out)
    for truth in truths:
        draw.rectangle(truth.box, outline="#00c853", width=2)
    small = font(max(12, image.height // 70), bold=True)
    for mark in marks:
        x, y = mark.dot[0] - offset[0], mark.dot[1] - offset[1]
        box = (mark.box[0] - offset[0], mark.box[1] - offset[1], mark.box[2] - offset[0], mark.box[3] - offset[1])
        draw.rectangle(box, outline=mark.color, width=1)
        draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=mark.color, outline=mark.outline)
        tx = mark.text_at[0] - offset[0]
        draw.text((tx, y - small.size * 0.6), mark.answer, font=small, fill=mark.color,
                  stroke_width=2, stroke_fill=mark.outline)
    return out


def summarize(rows: list[dict]) -> dict:
    found = [r for r in rows if r["found"]]
    errs = sorted(r["center_err"] for r in found)
    dots = sorted(r["dot_err"] for r in found)
    pct = lambda v, q: v[min(len(v) - 1, int(q * len(v)))] if v else float("nan")  # noqa: E731
    return {
        "items": len(rows), "found": len(found),
        "correct": sum(r["correct"] for r in found),
        "inside": sum(r["inside"] for r in found),
        "center_median": pct(errs, 0.5), "center_p90": pct(errs, 0.9), "center_max": errs[-1] if errs else math.nan,
        "dot_median": pct(dots, 0.5), "dot_p90": pct(dots, 0.9),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--providers", nargs="*", default=["gemini", "claude"])
    parser.add_argument("--cases", nargs="*", help="только эти случаи")
    parser.add_argument("--gemini-model")
    parser.add_argument("--claude-model")
    parser.add_argument("--claude-effort")
    parser.add_argument("--max-side", type=int, default=2560)
    parser.add_argument("--run", action="store_true", help="отправить моделям (иначе только нарисовать)")
    args = parser.parse_args()

    from smart_overlay.config import load_config
    from smart_overlay.llm import resolve_api_key

    cfg = load_config()
    cfg["presets"]["active"] = ""  # чистый замер: без контекста и файлов пресета
    if args.gemini_model:
        cfg["gemini"]["answer_model"] = args.gemini_model
    if args.claude_model:
        cfg["claude"]["answer_model"] = args.claude_model
    if args.claude_effort:
        cfg["glass"]["claude_effort"] = args.claude_effort
    args.out.mkdir(parents=True, exist_ok=True)
    results: dict[str, list[dict]] = {}
    for case in CASES:
        if args.cases and case.name not in args.cases:
            continue
        image, truths = render(case)
        image.save(args.out / f"{case.name}.png")
        if not args.run:
            continue
        monitor = glass.Monitor(1, case.monitor_offset[0], case.monitor_offset[1], case.width, case.height)
        for provider in args.providers:
            if not resolve_api_key(cfg, provider):
                print(f"{provider}: нет ключа — пропускаю")
                continue
            capture = glass.prepare(image, monitor, args.max_side, provider)
            try:
                result = glass.ask(cfg, capture, provider, use_files=False)
            except Exception as e:  # noqa: BLE001
                print(f"{case.name} / {provider}: ошибка {e}")
                continue
            rows = evaluate(truths, result.marks, case.monitor_offset)
            for row in rows:
                row["case"] = case.name
            results.setdefault(f"{provider}:{result.model}", []).extend(rows)
            summary = summarize(rows)
            print(f"{case.name:18} {result.model:20} {capture.image.width}x{capture.image.height} "
                  f"найдено {summary['found']}/{summary['items']}, верно {summary['correct']}, "
                  f"попала {summary['inside']}, ошибка центра: медиана {summary['center_median']:.0f} "
                  f"p90 {summary['center_p90']:.0f} макс {summary['center_max']:.0f} px, "
                  f"{result.seconds:.1f} с, {result.cost_text or 'бесплатно'}", flush=True)
            annotate(image, truths, result.marks, case.monitor_offset).save(
                args.out / f"{case.name}.{provider}.png")
    if results:
        print("\nИтого:")
        totals = {}
        for key, rows in results.items():
            totals[key] = summarize(rows)
            s = totals[key]
            by_kind = {kind: summarize([r for r in rows if r["kind"] == kind]) for kind in glass.KINDS}
            print(f"{key}: найдено {s['found']}/{s['items']}, верно {s['correct']}, попала {s['inside']}; "
                  f"ошибка центра медиана {s['center_median']:.0f}, p90 {s['center_p90']:.0f}, "
                  f"макс {s['center_max']:.0f} px; точки медиана {s['dot_median']:.0f}, p90 {s['dot_p90']:.0f} px")
            for kind, k in by_kind.items():
                print(f"    {kind:9} найдено {k['found']}/{k['items']}, медиана {k['center_median']:.0f}, "
                      f"p90 {k['center_p90']:.0f} px")
        (args.out / "results.json").write_text(json.dumps({"totals": totals, "rows": results}, ensure_ascii=False,
                                                          indent=1, default=float), encoding="utf-8")


if __name__ == "__main__":
    main()
