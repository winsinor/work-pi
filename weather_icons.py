"""Weather icons: image files from icons/, or simple drawn shapes without them."""
from __future__ import annotations

import io
import math
import os

from PIL import Image

try:
    import cairosvg
    _CAIROSVG_AVAILABLE = True
except ImportError:
    _CAIROSVG_AVAILABLE = False

_ICONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")

_STATIC_ICON_MAP: dict[str, str] = {
    "sun":           "clear-day.svg",
    "cloud":         "cloudy.svg",
    "partly_cloudy": "cloudy-2-day.svg",
    "rain":          "rainy-2.svg",
    "heavy_rain":    "rainy-3.svg",
    "thunderstorm":  "thunderstorms.svg",
    "snow":          "snowy-2.svg",
    "fog":           "fog.svg",
}
_static_icon_cache: dict = {}


def _center_icon(img_rgba: "Image.Image", target: int) -> "Image.Image":
    """Crop to the content bounding box, re-center in a square, resize to target×target.

    Each source PNG has different amounts of transparent padding, making the visual
    center land at different pixel offsets. This normalises all icons to a consistent
    centered square before they are pasted onto the display.
    """
    # Use the alpha channel bbox so transparent-but-coloured pixels don't count
    alpha_bbox = img_rgba.split()[3].getbbox()
    if alpha_bbox:
        img_rgba = img_rgba.crop(alpha_bbox)
    cw, ch = img_rgba.size
    sq = max(cw, ch)
    square = Image.new("RGBA", (sq, sq), (0, 0, 0, 0))
    square.paste(img_rgba, ((sq - cw) // 2, (sq - ch) // 2))
    return square.resize((target, target), Image.LANCZOS)


def _load_static_icon(name: str, r: int):
    filename = _STATIC_ICON_MAP.get(name)
    if not filename:
        return None
    cache_key = (name, r)
    if cache_key in _static_icon_cache:
        return _static_icon_cache[cache_key]

    # 1. Try pre-converted PNG first (e.g. icons/clear-day.png)
    png_filename = filename.rsplit(".", 1)[0] + ".png"
    png_path = os.path.join(_ICONS_DIR, png_filename)
    if os.path.exists(png_path):
        try:
            img = _center_icon(Image.open(png_path).convert("RGBA"), r * 2)
            _static_icon_cache[cache_key] = img
            return img
        except Exception as exc:
            print(f"[icon] {png_filename}: {exc}")

    # 2. Fall back to cairosvg (SVG → PNG in memory)
    if not _CAIROSVG_AVAILABLE:
        _static_icon_cache[cache_key] = None
        return None
    svg_path = os.path.join(_ICONS_DIR, filename)
    if not os.path.exists(svg_path):
        _static_icon_cache[cache_key] = None
        return None
    try:
        png = cairosvg.svg2png(url=svg_path, output_width=r * 2)
        img = _center_icon(Image.open(io.BytesIO(png)).convert("RGBA"), r * 2)
        _static_icon_cache[cache_key] = img
        return img
    except Exception as exc:
        print(f"[icon] {filename}: {exc}")
        _static_icon_cache[cache_key] = None
        return None


def draw_weather_icon(img, draw, name: str, cx: int, cy: int, r: int):
    if r < 6:   # size cleared or tiny in the layout editor — treat as hidden
        return
    static = _load_static_icon(name, r)
    if static is not None:
        iw, ih = static.size
        img.paste(static, (cx - iw // 2, cy - ih // 2), static)
        return

    sun_col   = (255, 200,  50)
    cloud_col = (190, 190, 190)
    rain_col  = ( 80, 150, 255)
    snow_col  = (220, 240, 255)
    fog_col   = (160, 160, 160)

    def circle(x, y, radius, fill):
        draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=fill)

    def line(x0, y0, x1, y1, fill, w=1):
        draw.line([(x0, y0), (x1, y1)], fill=fill, width=w)

    def cloud(ox, oy, cr):
        circle(ox,          oy,          cr,     cloud_col)
        circle(ox + cr,     oy,          cr - 2, cloud_col)
        circle(ox - cr + 2, oy,          cr - 3, cloud_col)
        circle(ox,          oy + cr - 2, cr - 2, cloud_col)

    if name == "sun":
        circle(cx, cy, r - 4, sun_col)
        for i in range(8):
            angle = math.radians(i * 45)
            ix = cx + int((r - 3) * math.cos(angle))
            iy = cy + int((r - 3) * math.sin(angle))
            ox = cx + int(r * math.cos(angle))
            oy = cy + int(r * math.sin(angle))
            line(ix, iy, ox, oy, sun_col, 2)
    elif name == "cloud":
        cloud(cx, cy, r // 2)
    elif name == "partly_cloudy":
        circle(cx - r // 4, cy - r // 4, r // 2, sun_col)
        cloud(cx + r // 6, cy + r // 6, r // 3)
    elif name in ("rain", "heavy_rain"):
        drops = 5 if name == "rain" else 7
        cloud(cx, cy - r // 4, r // 3)
        for i in range(drops):
            rx = cx - r // 2 + i * (r // (drops - 1))
            ry = cy + r // 4
            line(rx - 2, ry, rx + 2, ry + 5, rain_col, 2)
    elif name == "thunderstorm":
        cloud(cx, cy - r // 4, r // 3)
        bolt = [(cx, cy + 2), (cx - 4, cy + 10), (cx + 1, cy + 10), (cx - 3, cy + 18)]
        draw.line(bolt, fill=(255, 220, 0), width=3)
    elif name == "snow":
        cloud(cx, cy - r // 4, r // 3)
        for i in range(5):
            sx = cx - r // 2 + i * (r // 4)
            sy = cy + r // 4
            circle(sx, sy, 2, snow_col)
    elif name == "fog":
        for i in range(5):
            fy = cy - r // 2 + i * (r // 4)
            line(cx - r // 2, fy, cx + r // 2, fy, fog_col, 2)
