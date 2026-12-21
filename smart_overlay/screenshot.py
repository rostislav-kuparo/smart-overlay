"""Снимок экрана в JPEG для отправки модели ИИ."""

import io
import sys

import mss
from PIL import Image

from .i18n import msg

if sys.platform == "darwin":
    from .capture_macos import grab_area

_MSS = getattr(mss, "MSS", None) or mss.mss  # в mss 10 класс переименован, старое имя устарело


def list_monitors() -> list[dict]:
    with _MSS() as sct:
        monitors = sct.monitors
    result = [{"index": 0, "label": msg("monitor.all", w=monitors[0]["width"], h=monitors[0]["height"])}]
    for index, m in enumerate(monitors[1:], start=1):
        primary = msg("monitor.primary") if m["left"] == 0 and m["top"] == 0 else ""
        result.append({"index": index, "label": msg("monitor.one", n=index, w=m["width"], h=m["height"]) + primary})
    return result


def grab_screen(monitor: int = 1, max_side: int = 1600, quality: int = 80, hide_own_windows: bool = True) -> bytes:
    """monitor: 0 — все мониторы одной картинкой, 1 — основной, 2… — остальные.

    hide_own_windows нужен только на macOS: на Windows окна сами скрыты от захвата (см. native_window).
    """
    with _MSS() as sct:
        monitors = sct.monitors
        area = monitors[monitor if 0 <= monitor < len(monitors) else 1]
        shot = None if sys.platform == "darwin" else sct.grab(area)
    if shot is None:
        image = grab_area(area, max_side, hide_own_windows)
    else:
        image = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()
