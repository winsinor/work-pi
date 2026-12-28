"""PIL rendering pipeline — page dict → RGB image → RGB565 bytes."""
from __future__ import annotations

import copy
import io
import json
import math
import os
import threading as _threading
import time as _time_mod

try:
    import requests as _requests
    _REQUESTS_OK = True
except ImportError:
    _REQUESTS_OK = False

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
    _PIL_AVAILABLE = True
except ImportError:
    _PIL_AVAILABLE = False

try:
    import cairosvg
    _CAIROSVG_AVAILABLE = True
except ImportError:
    _CAIROSVG_AVAILABLE = False

try:
    import numpy as _np
    _NUMPY = True
except ImportError:
    _np = None
    _NUMPY = False

_BASE = os.path.dirname(os.path.abspath(__file__))
_ICONS_DIR = os.path.join(_BASE, "icons")
_LAYOUT_FILE = os.path.join(_BASE, "work_layout.json")

# Serialises page rendering across threads. render_page_pil/render_page_rgb565
# share mutable module state (_current_scroll_zones, _page_bg_cache,
# _page_strip_cache, _spotify_render_cache) and are called concurrently by the
# main display loop, the pre-render thread, and the setup-server preview
# endpoint — unsynchronised, one page's scroll zones can be baked into
# another page's cache. RLock: render_page_rgb565 calls render_page_pil.
_render_lock = _threading.RLock()


# ── Layout ────────────────────────────────────────────────────────────────────────

LAYOUT_DEFAULTS: dict = {
    "canvas":  {"width": 320, "height": 240},
    "header":  {"height": 0, "bg": [0, 0, 80], "title_color": "white"},
    "footer":  {"height": 0},
    "content": {"left_margin": 6, "right_margin": 6, "line_gap_min": 2},
    "icon":    {"radius": 76, "gap": 7, "x": 260, "y": 80},
    "aqi":     {"cx": 154, "y": 12, "label_size": 15, "value_size": 25},
    "grid":    {"height": 65, "columns": 5,
                "label_size": 13, "temp_size": 17, "rain_size": 13,
                "hum_size": 8, "wind_size": 8},
    "font":    {"path": "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"},
    "pages": {
        "clock":          {"enabled": True},
        "forecast":       {"enabled": True},
        "calendar":       {"enabled": True},
        "calendar_empty": {"enabled": True},
        "commute":        {"enabled": True},
        "wfh":            {"enabled": True},
        "ooo":            {"enabled": True},
        "holiday":        {"enabled": True},
        "setup":          {"enabled": True},
        "loading":        {"enabled": True},
        "custom_image":   {"enabled": True},
    },
    "line_positions": {
        "clock": [
            {"x": None, "y": 110, "h": 66},
            {"x": None, "y": 173, "h": 27},
            {"x": None, "y": 55,  "h": 27},
        ],
        "forecast": [
            {"x": 65,  "y": 27,  "h": 45},
            {"x": 7,   "y": 95,  "h": 23},
            {"x": 7,   "y": 65,  "h": 19},
            {"x": 7,   "y": 163, "h": 19},
            {"x": 223, "y": 122, "h": 17},
            {"x": 226, "y": 144, "h": 17},
            {"x": 7,   "y": 149, "h": 19},
        ],
        "calendar": [
            {"x": None, "y": 48,  "h": 28},
            {"x": None, "y": 105, "h": 34},
            {"x": None, "y": 156, "h": 23},
            {"x": None, "y": 179, "h": 13},
            {"x": None, "y": 201, "h": 13},
        ],
        "calendar_empty": [
            {"x": None, "y": 38,  "h": 28},
            {"x": None, "y": 68,  "h": 28},
            {"x": None, "y": 116, "h": 21},
            {"x": None, "y": 145, "h": 16},
            {"x": None, "y": 182, "h": 21},
            {"x": None, "y": 210, "h": 16},
        ],
        "commute": [
            {"x": None, "y": None, "h": 23},
            {"x": None, "y": None, "h": 30},
            {"x": None, "y": None, "h": 15},
            {"x": None, "y": None, "h": 23},
            {"x": None, "y": None, "h": 30},
            {"x": None, "y": None, "h": 15},
        ],
        "wfh":      [{"x": 160, "y": None, "h": 28}],
        "ooo":      [{"x": None, "y": 110, "h": 34}, {"x": None, "y": 147, "h": 13}],
        "holiday":  [{"x": None, "y": None, "h": 26}],
        "travel":   [{"x": None, "y": None, "h": 34}, {"x": None, "y": None, "h": 20}, {"x": None, "y": None, "h": 13}],
        "setup":    [{"x": None, "y": None, "h": 17}, {"x": None, "y": None, "h": 17}, {"x": None, "y": None, "h": 23}, {"x": None, "y": None, "h": 13}],
        "loading":  [{"x": None, "y": None, "h": 17}],
        "error":    [{"x": None, "y": None, "h": 17}],
        "shutdown": [{"x": None, "y": None, "h": 28}],
    },
}

_layout_cache: dict = {
    "raw":        None,   # merged LAYOUT_DEFAULTS + file, un-scaled
    "mtime":      0.0,
    "scaled":     None,   # ready-to-use layout after scaling + font_path applied
    "scaled_key": None,   # (display_w, display_h, font_path) for the scaled entry
}


def apply_layout_overrides(overrides) -> dict:
    """Merge a saved or posted layout over LAYOUT_DEFAULTS and return a new dict.

    Also repairs shapes that would otherwise crash the renderer: line_positions
    saved as {"0": {...}} objects, and null entries.
    """
    if not isinstance(overrides, dict):
        raise ValueError("layout must be a JSON object")
    merged = copy.deepcopy(LAYOUT_DEFAULTS)
    for k, v in overrides.items():
        if k in merged and isinstance(merged[k], dict):
            if isinstance(v, dict):
                merged[k].update(copy.deepcopy(v))
        else:
            merged[k] = copy.deepcopy(v)

    positions = merged["line_positions"]
    for name, entries in positions.items():
        if isinstance(entries, dict):
            last = max((int(k) for k in entries if k.isdigit()), default=-1)
            entries = [entries.get(str(i)) for i in range(last + 1)]
        elif not isinstance(entries, list):
            entries = []
        positions[name] = [e if isinstance(e, dict) else {} for e in entries]

    # Layouts saved before the calendar page gained a location line have four
    # entries, the last being "Then: …". Without this, that line has no position
    # and is drawn over the countdown.
    calendar = positions.get("calendar", [])
    if len(calendar) == 4:
        calendar.insert(3, copy.deepcopy(LAYOUT_DEFAULTS["line_positions"]["calendar"][3]))
    return merged


def load_layout(font_path: str | None = None,
                display_w: int | None = None,
                display_h: int | None = None) -> dict:
    """Merge work_layout.json over LAYOUT_DEFAULTS; cache by file mtime.

    If display_w/display_h are provided and differ from the canvas size in the
    layout file, every numeric position/size value is scaled proportionally so
    the layout fits the actual framebuffer without overflowing.

    Returns a shared reference. Callers must not mutate the returned dict.
    The scaled+font layout is cached separately so repeated calls with the same
    parameters incur no copy overhead.
    """
    with _render_lock:   # the web server can invalidate the cache at any moment
        return _load_layout_locked(font_path, display_w, display_h)


def _load_layout_locked(font_path: str | None, display_w: int | None,
                        display_h: int | None) -> dict:
    try:
        mtime = os.path.getmtime(_LAYOUT_FILE)
    except OSError:
        mtime = 0.0

    if _layout_cache["raw"] is None or mtime != _layout_cache["mtime"]:
        try:
            with open(_LAYOUT_FILE) as f:
                overrides = json.load(f)
            merged = apply_layout_overrides(overrides)
            _layout_cache["raw"]   = merged
            _layout_cache["mtime"] = mtime
        except Exception as exc:
            print(f"[layout] load failed: {exc}")
            _layout_cache["raw"]   = copy.deepcopy(LAYOUT_DEFAULTS)
            _layout_cache["mtime"] = mtime
        _layout_cache["scaled"]     = None  # invalidate on raw reload
        _layout_cache["scaled_key"] = None

    scaled_key = (display_w, display_h, font_path)
    if _layout_cache["scaled"] is None or _layout_cache["scaled_key"] != scaled_key:
        layout = copy.deepcopy(_layout_cache["raw"])  # deep-copy once for scaling/mutation
        if display_w and display_h:
            cw = layout["canvas"]["width"]
            ch = layout["canvas"]["height"]
            if cw != display_w or ch != display_h:
                sx = display_w / cw
                sy = display_h / ch
                sf = (sx * sy) ** 0.5  # geometric mean for font sizes
                layout = _scale_layout(layout, sx, sy, sf, display_w, display_h)
        if font_path:
            layout["font"]["path"] = font_path
        _layout_cache["scaled"]     = layout
        _layout_cache["scaled_key"] = scaled_key

    return _layout_cache["scaled"]  # shared reference; do not mutate


def _scale_layout(layout: dict, sx: float, sy: float, sf: float,
                  w: int, h: int) -> dict:
    """Return a copy of layout with all positions/sizes scaled."""
    layout["canvas"]["width"]  = w
    layout["canvas"]["height"] = h

    def sx_(v): return round(v * sx) if v is not None else None
    def sy_(v): return round(v * sy) if v is not None else None
    def sf_(v): return max(8, round(v * sf)) if v is not None else None

    ic = layout.get("icon", {})
    grid_h = sy_(layout.get("grid", {}).get("height", 0)) or 0
    max_r  = min(
        (h - grid_h) // 2 - 4,       # fit vertically above the grid
        w // 4,                        # at most a quarter of display width
    )
    ic["radius"] = min(sf_(ic.get("radius") or 0), max_r) if ic.get("radius") else 0
    ic["gap"]    = sx_(ic.get("gap"))
    ic["x"]      = sx_(ic.get("x"))
    ic["y"]      = sy_(ic.get("y"))

    aq = layout.get("aqi", {})
    aq["cx"]         = sx_(aq.get("cx"))
    aq["y"]          = sy_(aq.get("y"))
    aq["label_size"] = sf_(aq.get("label_size"))
    aq["value_size"] = sf_(aq.get("value_size"))

    gr = layout.get("grid", {})
    gr["height"]    = sy_(gr.get("height"))
    gr["label_size"] = sf_(gr.get("label_size"))
    gr["temp_size"]  = sf_(gr.get("temp_size"))
    gr["rain_size"]  = sf_(gr.get("rain_size"))
    gr["hum_size"]   = sf_(gr.get("hum_size"))
    gr["wind_size"]  = sf_(gr.get("wind_size"))

    for page_lines in layout.get("line_positions", {}).values():
        for line in page_lines:
            line["x"] = sx_(line.get("x"))
            line["y"] = sy_(line.get("y"))
            line["h"] = sf_(line.get("h"))

    return layout


def get_raw_layout() -> dict:
    """Return the raw (unscaled) merged layout, or defaults if not yet loaded.

    Used for boolean flag checks (e.g. page enabled) that don't need scaling.
    Does not disturb the scaled-layout cache.
    """
    return _layout_cache.get("raw") or LAYOUT_DEFAULTS


def invalidate_layout_cache() -> None:
    with _render_lock:
        _layout_cache["raw"]        = None
        _layout_cache["mtime"]      = 0.0
        _layout_cache["scaled"]     = None
        _layout_cache["scaled_key"] = None
        # Font sizes / positions may have changed — clear derived render caches
        _page_bg_cache.clear()
        _page_strip_cache.clear()
        _spotify_render_cache["key"] = None


# ── Colors ────────────────────────────────────────────────────────────────────────

_PIL_COLORS: dict = {
    "white":    (255, 255, 255),
    "cyan":     (0,   200, 220),
    "green":    (0,   210,  80),
    "yellow":   (255, 204,   0),
    "red":      (220,  50,  50),
    "orange":   (255, 140,   0),
    "darkgrey": (155, 155, 155),
    "grey":     (155, 155, 155),
    "black":    (  0,   0,   0),
    "magenta":  (220,  50, 220),
    "blue":     ( 40,  80, 220),
    "brown":    (160,  80,   0),
}


def _pil_color(name: str) -> tuple:
    return _PIL_COLORS.get(name, (255, 255, 255))


def _fill_gradient(img: "Image.Image", top: tuple, bottom: tuple) -> None:
    """Paint a vertical top→bottom gradient over the whole image, in place."""
    W, H = img.size
    if H <= 1:
        return
    if _NUMPY:
        t = _np.array(top, _np.float32)
        b = _np.array(bottom, _np.float32)
        f = _np.linspace(0.0, 1.0, H, dtype=_np.float32).reshape(H, 1)
        rows = t * (1.0 - f) + b * f                        # H×3
        arr = _np.repeat(rows[:, None, :], W, axis=1)       # H×W×3
        img.paste(Image.fromarray(arr.astype(_np.uint8), "RGB"))
    else:
        d = ImageDraw.Draw(img)
        for y in range(H):
            f = y / (H - 1)
            d.line([(0, y), (W, y)],
                   fill=tuple(int(top[i] * (1 - f) + bottom[i] * f) for i in range(3)))


# Vignette band width as a divisor of the short display dimension: the coloured
# edge fades fully to the center colour over (min(W,H) / _VIGNETTE_BAND_DIV) px.
# 8.0 → a ~30px glow on a 240px-tall display, leaving the middle solid center.
_VIGNETTE_BAND_DIV = 8.0


def _vignette_t(x: int, y: int, W: int, H: int) -> float:
    """0.0 at the nearest display edge → 1.0 once past the glow band.

    Distance to the nearest edge, normalised by the band width, so the coloured
    edge fades to the center colour over a thin border and the middle stays the
    flat center colour. Corners use a Euclidean (rounded-rectangle) falloff so
    the inner edge of the glow is rounded instead of a hard square.
    """
    band = max(1.0, min(W, H) / _VIGNETTE_BAND_DIV)
    cx = max(0.0, band - min(x, W - 1 - x))
    cy = max(0.0, band - min(y, H - 1 - y))
    return max(0.0, 1.0 - math.hypot(cx, cy) / band)


def _vignette_at(edge: tuple, center: tuple, x: int, y: int, W: int, H: int) -> tuple:
    """Interpolated vignette colour at pixel (x, y): edge→center by distance."""
    t = _vignette_t(x, y, W, H)
    return tuple(int(edge[i] * (1 - t) + center[i] * t) for i in range(3))


def _fill_vignette(img: "Image.Image", edge: tuple, center: tuple) -> None:
    """Paint a vignette: saturated `edge` colour around the border fading inward
    to a dark `center` colour, in place. Keeps the readable dark core for text
    while making the page's status colour pop at the display edges.
    """
    W, H = img.size
    if W <= 1 or H <= 1:
        return
    if _NUMPY:
        ys = _np.arange(H).reshape(H, 1)
        xs = _np.arange(W).reshape(1, W)
        dx = _np.minimum(xs, W - 1 - xs)
        dy = _np.minimum(ys, H - 1 - ys)
        band = max(1.0, min(W, H) / _VIGNETTE_BAND_DIV)
        # Rounded-rectangle falloff: Euclidean distance from the inset core so
        # the inner edge of the glow has rounded corners, not square ones.
        cx = _np.clip(band - dx, 0, None).astype(_np.float32)
        cy = _np.clip(band - dy, 0, None).astype(_np.float32)
        t = _np.clip(1.0 - _np.hypot(cx, cy) / band, 0.0, 1.0)  # H×W
        e = _np.array(edge, _np.float32)
        c = _np.array(center, _np.float32)
        arr = e * (1.0 - t)[..., None] + c * t[..., None]   # H×W×3
        img.paste(Image.fromarray(arr.astype(_np.uint8), "RGB"))
    else:
        d = ImageDraw.Draw(img)
        for y in range(H):
            for x in range(W):
                d.point((x, y), fill=_vignette_at(edge, center, x, y, W, H))


# ── Fonts ────────────────────────────────────────────────────────────────────────

_pil_font_cache: dict = {}


def _get_font(pt_size, layout: dict):
    path = layout["font"]["path"]
    pt   = max(6, int(pt_size or 14))
    key  = (path, pt)
    if len(_pil_font_cache) > 80:
        _pil_font_cache.clear()
    if key not in _pil_font_cache:
        try:
            _pil_font_cache[key] = ImageFont.truetype(path, pt)
        except Exception:
            _pil_font_cache[key] = ImageFont.load_default()
    return _pil_font_cache[key]


# ── Icons ────────────────────────────────────────────────────────────────────────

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
    if not _PIL_AVAILABLE:
        return None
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


def _draw_weather_icon(img, draw, name: str, cx: int, cy: int, r: int):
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


# ── Text helpers ───────────────────────────────────────────────────────────────────────

def _text_size(draw, text: str, font) -> tuple:
    bb = draw.textbbox((0, 0), text, font=font)
    return bb[2] - bb[0], bb[3] - bb[1]


def _truncate_to_fit(draw, text: str, font, max_w: int) -> str:
    if not text or _text_size(draw, text, font)[0] <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi - 1:
        mid = (lo + hi) // 2
        if _text_size(draw, text[:mid] + "..", font)[0] <= max_w:
            lo = mid
        else:
            hi = mid
    return (text[:lo] + "..") if lo > 0 else ".."


def _shrink_to_fit(draw, text: str, base_pt: int, max_shrink: float,
                   max_w: int, layout: dict) -> tuple:
    """Return (font, text), shrinking up to max_shrink before truncating."""
    if not text:
        return _get_font(base_pt, layout), text
    min_pt = max(8, round(base_pt * (1.0 - max_shrink)))
    for pt in range(base_pt, min_pt - 1, -1):
        f = _get_font(pt, layout)
        if _text_size(draw, text, f)[0] <= max_w:
            return f, text
    f = _get_font(min_pt, layout)
    return f, _truncate_to_fit(draw, text, f, max_w)


import re as _re
_ARTIST_SPLIT_RE = _re.compile(r',| feat\.?| ft\.?| \(feat', _re.IGNORECASE)

def _primary_artist(artist: str) -> str:
    """Return the text before the first comma or featuring marker."""
    m = _ARTIST_SPLIT_RE.search(artist)
    return artist[:m.start()].strip() if m else artist


def _fit_text(draw, text: str, f, pos_h: int, max_w: int, layout: dict):
    tw = _text_size(draw, text, f)[0]
    if tw <= max_w:
        return f, text, tw
    sf = _get_font(max(6, round(pos_h * 0.8)), layout)
    stw = _text_size(draw, text, sf)[0]
    if stw <= max_w:
        return sf, text, stw
    text = _truncate_to_fit(draw, text, sf, max_w)
    return sf, text, _text_size(draw, text, sf)[0]


# ── Overlay renderers ────────────────────────────────────────────────────────────────────

def _aqi_center(layout: dict) -> int:
    cx = layout["aqi"].get("cx")   # None when set to "auto" in the editor
    return int(cx) if cx is not None else layout["canvas"]["width"] // 2


def _render_aqi_overlay(draw, aqi: dict, layout: dict):
    cx    = _aqi_center(layout)
    y0    = int(layout["aqi"].get("y") or 2)
    val   = str(aqi.get("value", ""))
    color = _pil_color(aqi.get("color", "green"))
    lbl_f = _get_font(layout["aqi"]["label_size"], layout)
    val_f = _get_font(layout["aqi"]["value_size"], layout)
    lw, lh = _text_size(draw, "AQI", lbl_f)
    draw.text((cx - lw // 2, y0), "AQI", font=lbl_f, fill=(255, 255, 255))
    vw, _  = _text_size(draw, val, val_f)
    draw.text((cx - vw // 2, y0 + lh + 2), val, font=val_f, fill=color)


def _render_hourly_grid(draw, items: list, grid_top: int, layout: dict, img=None, _bg=None):
    W    = layout["canvas"]["width"]
    H    = layout["canvas"]["height"]
    cols = min(layout["grid"]["columns"], len(items)) if items else layout["grid"]["columns"]
    if not items or cols == 0:
        return
    col_w   = W // cols
    sep_col = (50, 50, 50)
    # Grid background: if the page has a sky gradient, continue it darkened rather
    # than cutting to hard black — eliminates the jarring "black bar" look.
    if _bg and img is not None:
        sky_at_top = _bg_row(_bg, grid_top, H)
        # 40% of sky color at top, fading to black at bottom
        grid_top_c = tuple(int(c * 0.40) for c in sky_at_top)
        rows = H - grid_top
        if _NUMPY:
            t = _np.array(grid_top_c, _np.float32)
            f = _np.linspace(0.0, 1.0, rows, dtype=_np.float32).reshape(rows, 1)
            arr_row = (t * (1 - f)).clip(0, 255).astype(_np.uint8)  # (rows, 3)
            arr = _np.repeat(arr_row[:, _np.newaxis, :], W, axis=1)  # (rows, W, 3)
            img.paste(Image.fromarray(arr, "RGB"), (0, grid_top))
        else:
            for row_y in range(grid_top, H):
                f = (row_y - grid_top) / max(1, rows - 1)
                c = tuple(int(grid_top_c[i] * (1 - f)) for i in range(3))
                draw.line([(0, row_y), (W, row_y)], fill=c)
    else:
        draw.rectangle([0, grid_top, W, H], fill=(0, 0, 0))
    draw.line([(0, grid_top), (W, grid_top)], fill=sep_col, width=1)
    lbl_f = _get_font(layout["grid"]["label_size"], layout)
    tmp_f = _get_font(layout["grid"]["temp_size"], layout)
    rn_f  = _get_font(layout["grid"]["rain_size"], layout)

    _, lh = _text_size(draw, "12AM", lbl_f)
    _, th = _text_size(draw, "72\xb0", tmp_f)
    _, rh = _text_size(draw, "99%",   rn_f)
    gap     = 4
    total_h = lh + gap + th + gap + rh
    cell_h  = H - grid_top
    margin  = max(4, (cell_h - total_h) // 2)
    y0      = grid_top + margin - 2  # time row raised 2px above the centered block
    y_tmp   = grid_top + margin + lh + gap
    y_rain  = y_tmp + th + gap

    for i, item in enumerate(items[:cols]):
        x = i * col_w
        if i > 0:
            draw.line([(x, grid_top + 4), (x, H - 4)], fill=sep_col, width=1)
        cx  = x + col_w // 2
        lbl = item.get("label", "")
        tmp = item.get("temp", "")
        rn  = item.get("rain", "")
        rc  = _pil_color(item.get("rain_color", "white"))

        lw, _ = _text_size(draw, lbl, lbl_f)
        tw, _ = _text_size(draw, tmp, tmp_f)
        rw, _ = _text_size(draw, rn,  rn_f)

        draw.text((cx - lw // 2, y0),     lbl, font=lbl_f, fill=(200, 200, 200))
        draw.text((cx - tw // 2, y_tmp),  tmp, font=tmp_f, fill=(255, 255, 255))
        draw.text((cx - rw // 2, y_rain), rn,  font=rn_f,  fill=rc)


# ── Custom image page ────────────────────────────────────────────────────────────────────

_custom_image_cache: dict = {}  # (path, mtime, W, H) → PIL Image


def render_custom_image_page(image_path: str, layout: dict) -> "Image.Image":
    """Open image_path, resize/crop to canvas size using ImageOps.fit, return PIL image.

    Result is cached by (path, mtime, W, H) so repeated renders of the same
    image at the same size are free after the first load.
    """
    W = layout["canvas"]["width"]
    H = layout["canvas"]["height"]
    try:
        mtime = os.path.getmtime(image_path)
    except OSError:
        mtime = 0.0
    key = (image_path, mtime, W, H)
    if key not in _custom_image_cache:
        if len(_custom_image_cache) >= 8:
            _custom_image_cache.clear()
        img = Image.open(image_path)
        # Let the JPEG decoder shrink large photos while reading — a 12 MP photo
        # is slow and memory-hungry on the Pi 1. No effect on other formats.
        side = 2 * max(W, H)
        img.draft("RGB", (side, side))
        img = ImageOps.exif_transpose(img).convert("RGB")   # phone photos store rotation as a tag
        _custom_image_cache[key] = ImageOps.fit(img, (W, H), Image.LANCZOS)
    return _custom_image_cache[key]


# ── Spotify renderer ────────────────────────────────────────────────────────────────────

_spotify_art_cache: dict = {}  # (url, size) → PIL Image (resized)
_art_fail_at: dict = {}        # url → timestamp of last failed fetch
_ART_RETRY_S = 60.0            # back off this long before retrying a failed URL


def _fetch_album_art(url: str, size: int) -> "Image.Image | None":
    if (url, size) in _spotify_art_cache:
        return _spotify_art_cache[(url, size)]
    if not _REQUESTS_OK:
        return None
    # Negative cache: without it a failing URL is re-fetched (6 s timeout) on
    # every render tick, freezing the display loop while the network is down.
    if _time_mod.time() - _art_fail_at.get(url, 0.0) < _ART_RETRY_S:
        return None
    try:
        r = _requests.get(url, timeout=6)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content)).convert("RGB")
        img = ImageOps.fit(img, (size, size), Image.LANCZOS)
        if len(_spotify_art_cache) >= 30:
            _spotify_art_cache.clear()
        _spotify_art_cache[(url, size)] = img
        _art_fail_at.pop(url, None)
        return img
    except Exception:
        if len(_art_fail_at) >= 30:
            _art_fail_at.clear()
        _art_fail_at[url] = _time_mod.time()
        return None


def prefetch_spotify_art(url: str, size: int = 150) -> None:
    """Fetch and cache album art before the Spotify page first renders."""
    if url:
        _fetch_album_art(url, size)


def _album_bg_color(art_img: "Image.Image") -> tuple:
    """Sample album art and return a darkened tint safe for white text."""
    import colorsys
    r, g, b = art_img.resize((1, 1), Image.LANCZOS).getpixel((0, 0))
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    v2 = min(v * 0.5, 0.28)
    s2 = min(s * 1.2, 1.0)
    r2, g2, b2 = colorsys.hsv_to_rgb(h, s2, v2)
    return (int(r2 * 255), int(g2 * 255), int(b2 * 255))


def _wcag_lum(r: int, g: int, b: int) -> float:
    def ch(c):
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b)


def _min_gray_for_contrast(bg_lum: float, ratio: float) -> int:
    target = ratio * (bg_lum + 0.05) - 0.05
    if target <= 0:
        return 0
    if target >= 1.0:
        return 255
    if target <= 0.00313:
        return int(target * 12.92 * 255)
    return int((target ** (1.0 / 2.4) * 1.055 - 0.055) * 255)


def _bg_row(bg, y: int, H: int) -> tuple:
    """Return the gradient's interpolated RGB at row y (top→bottom), or black."""
    if not bg:
        return (0, 0, 0)
    top, bottom = tuple(bg[0]), tuple(bg[1])
    f = 0.0 if H <= 1 else max(0.0, min(1.0, y / (H - 1)))
    return tuple(int(top[i] * (1 - f) + bottom[i] * f) for i in range(3))


def _contrast_ratio(lum_a: float, lum_b: float) -> float:
    hi, lo = (lum_a, lum_b) if lum_a >= lum_b else (lum_b, lum_a)
    return (hi + 0.05) / (lo + 0.05)


def _hue_dist(h1: float, h2: float) -> float:
    """Circular distance between two hues in [0, 1] (wraps at 1.0)."""
    d = abs(h1 - h2)
    return min(d, 1.0 - d)


# Chromatic-collision tuning. Same-hue text on a coloured background reads poorly
# even when its luminance contrast is technically adequate (e.g. cyan on a blue
# sky). When the text and background hues are within HUE_TOL and both are
# saturated, the text is blended toward white until it either clears COMFORT_RATIO
# or is muted below SAT_TARGET — whichever comes first.
_HUE_TOL      = 0.14   # ~50° on the colour wheel
_TEXT_SAT_MIN = 0.25   # only colourful text can "collide"
_BG_SAT_MIN   = 0.12   # only colourful backgrounds cause a collision
_SAT_TARGET   = 0.25   # mute the tint down to roughly this once corrected
_COMFORT_RATIO = 7.0   # extra luminance margin sought when hues collide


def _contrast_safe(color: tuple, bg: tuple, min_ratio: float = 4.5) -> tuple:
    """Make `color` readable against `bg`, blending toward white only as needed.

    Two passes:
      1. Luminance floor — lift toward white until WCAG contrast ≥ min_ratio.
         Fixes dim neutrals (grey/darkgrey) on bright backgrounds while leaving
         them dim on dark ones (hierarchy preserved).
      2. Chromatic collision — if the (corrected) text shares a hue with a
         saturated background, blend further toward white until it separates.
         Fixes cyan-on-blue, which passes pass 1 yet still reads poorly.

    Status hues (yellow/green/orange) sit far from the cool page backgrounds in
    hue, so they skip pass 2 and pass through unchanged.
    """
    import colorsys
    bg_lum = _wcag_lum(*bg)

    # ── Pass 1: luminance floor ──────────────────────────────────────────────
    out  = color
    need = min_ratio * (bg_lum + 0.05) - 0.05
    if need > 0 and _wcag_lum(*out) < need:
        lo, hi = 0.0, 1.0
        for _ in range(12):
            t    = (lo + hi) / 2
            cand = tuple(int(color[i] * (1 - t) + 255 * t) for i in range(3))
            if _wcag_lum(*cand) >= need:
                hi = t
            else:
                lo = t
        out = tuple(int(color[i] * (1 - hi) + 255 * hi) for i in range(3))

    # ── Pass 2: chromatic collision ──────────────────────────────────────────
    hb, sb, _ = colorsys.rgb_to_hsv(bg[0] / 255, bg[1] / 255, bg[2] / 255)
    hc, sc, _ = colorsys.rgb_to_hsv(out[0] / 255, out[1] / 255, out[2] / 255)
    if (sc > _TEXT_SAT_MIN and sb > _BG_SAT_MIN
            and _hue_dist(hc, hb) < _HUE_TOL
            and _contrast_ratio(_wcag_lum(*out), bg_lum) < _COMFORT_RATIO):
        base = out
        lo, hi = 0.0, 1.0
        for _ in range(12):
            t    = (lo + hi) / 2
            cand = tuple(int(base[i] * (1 - t) + 255 * t) for i in range(3))
            cand_sat = colorsys.rgb_to_hsv(cand[0] / 255, cand[1] / 255, cand[2] / 255)[1]
            if (_contrast_ratio(_wcag_lum(*cand), bg_lum) >= _COMFORT_RATIO
                    or cand_sat <= _SAT_TARGET):
                hi = t
            else:
                lo = t
        out = tuple(int(base[i] * (1 - hi) + 255 * hi) for i in range(3))

    return out


def _adaptive_text_colors(bg: tuple) -> tuple:
    """Return (title_color, artist_color, album_color) with readable contrast against bg."""
    bg_lum = _wcag_lum(*bg)
    if bg_lum >= 0.179:
        return (15, 15, 15), (50, 50, 50), (80, 80, 80)
    title = (255, 255, 255)
    v_artist = max(160, _min_gray_for_contrast(bg_lum, 4.5))
    v_album  = max(130, _min_gray_for_contrast(bg_lum, 3.0))
    return title, (v_artist, v_artist, v_artist), (v_album, v_album, v_album)


_spotify_logo_cache: dict = {}  # h → PIL Image (RGBA, aspect-preserved)
_SPOTIFY_LOGO_FILE = os.path.join(_BASE, "icons", "spotify_logo.png")


def _load_spotify_logo(target_h: int) -> "Image.Image | None":
    """Load icons/spotify_logo.png scaled to target_h, preserving aspect ratio."""
    if not _PIL_AVAILABLE:
        return None
    if target_h in _spotify_logo_cache:
        return _spotify_logo_cache[target_h]
    if not os.path.exists(_SPOTIFY_LOGO_FILE):
        return None
    try:
        src = Image.open(_SPOTIFY_LOGO_FILE).convert("RGBA")
        ow, oh = src.size
        target_w = max(1, round(ow * target_h / oh))
        out = src.resize((target_w, target_h), Image.LANCZOS)
        _spotify_logo_cache[target_h] = out
        return out
    except Exception as exc:
        print(f"[render] spotify_logo.png: {exc}")
        return None


def _draw_spotify_icon(draw, x: int, y: int, size: int, green):
    """Fallback drawn Spotify circle icon (used when spotify_logo.png is absent)."""
    draw.ellipse([x, y, x + size - 1, y + size - 1], fill=green)
    w = max(1, size // 7)
    ac_x = x + size // 5
    ac_y = y + (size * 4) // 5
    for arc_r in [size * 10 // 22, size * 14 // 22, size * 18 // 22]:
        bb = [ac_x - arc_r, ac_y - arc_r, ac_x + arc_r, ac_y + arc_r]
        draw.arc(bb, start=265, end=325, fill=(255, 255, 255), width=w)


# ── Numpy fast-path helpers ───────────────────────────────────────────────────────────────

# Per-page scroll strip cache: slot → {key, strip_pil, arr, tw_gap, strip_w, strip_h, max_w, color}
_page_strip_cache: dict = {}
# Per-page static background cache: page_name → {data_key, bg_arr, zones}
_page_bg_cache:    dict = {}
# Populated by render_page_pil; consumed by render_page_rgb565 for the fast path
_current_scroll_zones: list = []

# Spotify fast-path cache (separate from general page cache due to progress zone)
_spotify_render_cache: dict = {
    "key": None,    # (track, artist, album, art_url, playlist, ART_SIZE, W, H)
    "bg_arr": None, # uint16 H×W — complete static frame (title already drawn)
    "had_art": False,  # frame includes album art (rebuild when art arrives late)
    "BAR_Y": 0, "T_Y": 0, "EDGE": 0,
    "f_time": None, "BG": None, "GREEN": None, "MUTED": None, "DIM": None,
}


def _pil_to_arr(img: "Image.Image") -> "_np.ndarray":
    """Convert PIL RGB image to H×W uint16 numpy array in little-endian RGB565."""
    a = _np.frombuffer(img.tobytes(), _np.uint8).reshape(-1, 3).astype(_np.uint16)
    p = ((a[:, 0] & 0xF8) << 8) | ((a[:, 1] & 0xFC) << 3) | (a[:, 2] >> 3)
    return p.astype('<u2').reshape(img.height, img.width)


_SCROLL_GAP = 40  # px gap between end of text and start of repeat

# ── Spotify scroll state ──────────────────────────────────────────────────────────────────

_scroll_states: dict[str, dict] = {}
_SCROLL_SPEED   = 30.0  # pixels per second
_SCROLL_PAUSE_S = 1.5   # seconds to hold before starting to scroll


def _make_scroll_slot() -> dict:
    return {"key": "", "offset": 0.0, "needs_scroll": False,
            "entered_at": 0.0, "last_tick": 0.0, "cycles": 0}


def _tick_scroll(slot: str, key: str, title_w: int, text_w: int) -> tuple:
    """Advance scroll offset for a named slot. Returns (pixel_offset, needs_scroll)."""
    now   = _time_mod.time()
    needs = title_w > text_w
    state = _scroll_states.setdefault(slot, _make_scroll_slot())
    state["needs_scroll"] = needs
    if not needs:
        return 0, False
    if key != state["key"]:
        state.update(key=key, offset=0.0, needs_scroll=True,
                     entered_at=now, last_tick=now, cycles=0)
        return 0, True
    # Gap > 1s means the page was navigated away and is now re-entering
    if state["last_tick"] > 0 and now - state["last_tick"] > 1.0:
        state.update(offset=0.0, entered_at=now, last_tick=now, cycles=0)
        return 0, True
    if now - state["entered_at"] < _SCROLL_PAUSE_S:
        state["last_tick"] = now
        return 0, True
    dt    = now - state["last_tick"]
    state["last_tick"] = now
    gap   = _SCROLL_GAP
    total = title_w + gap
    raw   = state["offset"] + dt * _SCROLL_SPEED
    if raw >= total:
        state["cycles"] += 1
    state["offset"] = raw % total
    return int(state["offset"]), True


def _stop_scroll(slot: str) -> None:
    """Forget scrolling for a line whose current text fits."""
    if slot in _scroll_states:
        _scroll_states[slot] = _make_scroll_slot()


def spotify_needs_scroll() -> bool:
    return bool(_scroll_states.get("spotify", {}).get("needs_scroll"))


def spotify_scroll_complete() -> bool:
    s = _scroll_states.get("spotify", {})
    return not s.get("needs_scroll") or s.get("cycles", 0) >= 1


def calendar_needs_scroll() -> bool:
    return bool(_scroll_states.get("calendar_0", {}).get("needs_scroll"))


def calendar_scroll_complete() -> bool:
    s = _scroll_states.get("calendar_0", {})
    return not s.get("needs_scroll") or s.get("cycles", 0) >= 1


# ── Spotify progress interpolation ───────────────────────────────────────────────────

_spotify_progress: dict = {"track": "", "base_ms": 0, "received_at": 0.0, "last_api_ms": -1}


def _interpolate_progress(track: str, progress_ms: int, duration_ms: int) -> int:
    """Return progress_ms advanced by wall-clock time since last API update.

    progress_ms from the page dict is frozen between track changes, so we must
    not compare it against the growing estimate on every tick — that always
    triggers a reset after 5 s. Instead we only run the seek-detection check
    when the API has actually delivered a *new* value (last_api_ms changes).
    For a constant progress_ms we just interpolate forward indefinitely.
    """
    now = _time_mod.time()
    sp  = _spotify_progress
    if track != sp["track"] or sp["received_at"] == 0.0:
        sp.update(track=track, base_ms=progress_ms, received_at=now, last_api_ms=progress_ms)
    elif progress_ms != sp["last_api_ms"]:
        # A genuinely new value arrived from the API poll — check for seek
        estimated = sp["base_ms"] + int((now - sp["received_at"]) * 1000)
        if abs(progress_ms - estimated) > 5000:
            sp.update(base_ms=progress_ms, received_at=now)
        sp["last_api_ms"] = progress_ms
    # else: same value as last tick — just keep interpolating, touch nothing
    elapsed_ms = int((now - sp["received_at"]) * 1000)
    current    = sp["base_ms"] + elapsed_ms
    return min(current, duration_ms) if duration_ms > 0 else current


def _wrap_title(draw, track: str, TEXT_W: int, layout: dict):
    """Word-wrap track title to 2 lines, trying 24pt down to 14pt.

    Stops as soon as both lines fit without truncation. If no size avoids truncation,
    accepts it at 14pt.
    Returns (font, line1, line2, line_height).
    """
    BASE_PT = 24
    MIN_PT  = 14
    for pt in range(BASE_PT, MIN_PT - 1, -1):
        f        = _get_font(pt, layout)
        tw, th   = _text_size(draw, track, f)
        if tw <= TEXT_W:
            return f, track, "", th
        words = track.split()
        last_fit = 0
        for i in range(1, len(words) + 1):
            if _text_size(draw, " ".join(words[:i]), f)[0] <= TEXT_W:
                last_fit = i
            else:
                break
        if last_fit == 0:
            continue   # first word is too wide — a smaller size may fit it
        remainder = " ".join(words[last_fit:])
        if _text_size(draw, remainder, f)[0] <= TEXT_W:
            return f, " ".join(words[:last_fit]), remainder, th
        # line 2 overflows — try a smaller size
    # Smallest size still overflows — truncate line 2
    f       = _get_font(MIN_PT, layout)
    _, th   = _text_size(draw, track, f)
    words = track.split()
    last_fit = 0
    for i in range(1, len(words) + 1):
        if _text_size(draw, " ".join(words[:i]), f)[0] <= TEXT_W:
            last_fit = i
        else:
            break
    if last_fit == 0:
        return f, _truncate_to_fit(draw, track, f, TEXT_W), "", th
    return (f, " ".join(words[:last_fit]),
            _truncate_to_fit(draw, " ".join(words[last_fit:]), f, TEXT_W), th)


def render_spotify_page(page: dict, layout: dict) -> "Image.Image":
    W = layout["canvas"]["width"]
    H = layout["canvas"]["height"]

    SPOTIFY_DARK = (25,  20,  20)
    GREEN        = (29, 185,  84)
    DIM          = (51,  51,  51)

    HEADER_H  = 42
    BAR_ZONE  = 34   # px reserved at bottom (bar + time labels + edge clearance)
    EDGE      = 8    # minimum margin from display edges
    CONTENT_Y = HEADER_H + 1
    CONTENT_H = H - CONTENT_Y - BAR_ZONE

    # ── Album art (left edge, fetch early for bg color) ──────────────────────────
    ART_SIZE = min(CONTENT_H, 150)
    art_x    = 0
    art_y    = CONTENT_Y
    art_url  = page.get("art_url")
    art_img  = _fetch_album_art(art_url, ART_SIZE) if art_url else None

    BG = _album_bg_color(art_img) if art_img else SPOTIFY_DARK
    WHITE, MUTED, ALB_COLOR = _adaptive_text_colors(BG)

    img  = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # ── Header ─────────────────────────────────────────────────────────────────────────
    LOGO_H   = round((HEADER_H - 10) * 0.8)   # 20% smaller than before
    logo_img = _load_spotify_logo(LOGO_H)
    if logo_img is not None:
        lw, lh  = logo_img.size
        logo_x  = W - 3 - lw
        logo_y  = (HEADER_H - lh) // 2
        img.paste(logo_img, (logo_x, logo_y), logo_img)
    else:
        # Fallback: drawn icon + "Spotify" text
        ICON_SIZE = 28
        f_logo    = _get_font(14, layout)
        spot_text = "Spotify"
        sw, sh    = _text_size(draw, spot_text, f_logo)
        logo_x    = W - 8 - sw - 6 - ICON_SIZE
        icon_y    = (HEADER_H - ICON_SIZE) // 2
        _draw_spotify_icon(draw, logo_x, icon_y, ICON_SIZE, GREEN)
        draw.text((logo_x + ICON_SIZE + 6, (HEADER_H - sh) // 2),
                  spot_text, font=f_logo, fill=WHITE)

    playlist = page.get("playlist", "") or ""
    if playlist:
        f_pl    = _get_font(14, layout)
        pl_text = _truncate_to_fit(draw, playlist, f_pl, logo_x - 16)
        _, pl_h = _text_size(draw, pl_text, f_pl)
        draw.text((12, (HEADER_H - pl_h) // 2), pl_text, font=f_pl, fill=MUTED)

    # ── Album art ───────────────────────────────────────────────────────────────────────
    draw.rectangle([art_x, art_y, art_x + ART_SIZE - 1, art_y + ART_SIZE - 1],
                   fill=(35, 35, 35), outline=DIM)
    if art_img:
        img.paste(art_img, (art_x, art_y))

    # ── Track / artist / album (right of art) ────────────────────────────────────
    TEXT_X    = art_x + ART_SIZE + 8
    TEXT_W    = W - TEXT_X - EDGE
    GAP       = 11   # 1.5× the previous 7px gap between title/artist/album
    TITLE_GAP = 3    # gap between title line 1 and line 2

    track  = page.get("track",  "") or ""
    _artist_raw = page.get("artist", "") or ""
    f_artist, artist = _shrink_to_fit(draw, _artist_raw, 18, 0.25, TEXT_W, layout)
    # If full text was truncated, try showing just the primary artist at a larger size
    if artist != _artist_raw:
        _primary = _primary_artist(_artist_raw)
        if _primary and _primary != _artist_raw:
            _f_p, _p_text = _shrink_to_fit(draw, _primary, 18, 0.25, TEXT_W, layout)
            if _p_text == _primary:  # fits without truncation
                f_artist, artist = _f_p, _p_text
    artist_pt = getattr(f_artist, "size", 18)
    f_album,  album  = _shrink_to_fit(draw, page.get("album",  "") or "", artist_pt, 0, TEXT_W, layout)

    title_line1 = title_line2 = ""
    if track:
        f_track, title_line1, title_line2, th = _wrap_title(draw, track, TEXT_W, layout)
    else:
        f_track = _get_font(14, layout)
        th = _text_size(draw, "Ag", f_track)[1]
    _, ah = _text_size(draw, artist or " ", f_artist)
    _, lh = _text_size(draw, album  or " ", f_album)

    # Compute true block height so 2-line title is accounted for before positioning.
    if title_line2:
        block_h = th + TITLE_GAP + th + GAP + ah + GAP + lh
    else:
        block_h = th + GAP + ah + GAP + lh

    # Center block within the art area; clamp so it never overlaps the header.
    ty0 = art_y + max(0, (ART_SIZE - block_h) // 2)
    ty0 = max(ty0, CONTENT_Y + 2)

    if title_line2:
        draw.text((TEXT_X, ty0),                    title_line1, font=f_track, fill=WHITE)
        draw.text((TEXT_X, ty0 + th + TITLE_GAP),   title_line2, font=f_track, fill=WHITE)
        artist_y = ty0 + th + TITLE_GAP + th + GAP
    else:
        if title_line1:
            draw.text((TEXT_X, ty0), title_line1, font=f_track, fill=WHITE)
        artist_y = ty0 + th + GAP

    album_y = artist_y + ah + GAP

    if artist:
        draw.text((TEXT_X, artist_y + 5), artist, font=f_artist, fill=WHITE)
    if album:
        draw.text((TEXT_X, album_y  + 2), album,  font=f_album,  fill=WHITE)

    # ── Progress bar with elapsed / remaining ───────────────────────────────────
    BAR_Y       = H - BAR_ZONE + 6   # bar sits near top of the reserved zone
    T_Y         = BAR_Y + 8          # time text sits just below the bar
    f_time      = _get_font(14, layout)
    duration_ms = page.get("duration_ms") or 0
    current_ms  = _interpolate_progress(track, page.get("progress_ms") or 0, duration_ms)

    def _fmt_ms(ms: int) -> str:
        s = max(0, ms) // 1000
        return f"{s // 60}:{s % 60:02d}"

    BAR_X0, BAR_X1 = EDGE, W - EDGE
    draw.line([(BAR_X0, BAR_Y), (BAR_X1, BAR_Y)], fill=DIM, width=4)
    if duration_ms > 0:
        fill_x = BAR_X0 + int((BAR_X1 - BAR_X0) * min(current_ms / duration_ms, 1.0))
        if fill_x > BAR_X0:
            draw.line([(BAR_X0, BAR_Y), (fill_x, BAR_Y)], fill=GREEN, width=4)
        pos_str = _fmt_ms(current_ms)
        rem_str = _fmt_ms(max(0, duration_ms - current_ms))
        rw, _   = _text_size(draw, rem_str, f_time)
        draw.text((EDGE, T_Y), pos_str, font=f_time, fill=MUTED)
        draw.text((W - rw - EDGE, T_Y), rem_str, font=f_time, fill=MUTED)

    return img


# ── Spotify numpy fast-path renderer ────────────────────────────────────────────────────



def _render_spotify_fast(page: dict, layout: dict) -> "bytes | None":
    """Render Spotify page via numpy array cache. Returns RGB565 bytes or None on error."""
    if not _NUMPY:
        return None
    try:
        W = layout["canvas"]["width"]
        H = layout["canvas"]["height"]
        HEADER_H  = 42
        BAR_ZONE  = 34
        EDGE      = 8
        CONTENT_Y = HEADER_H + 1
        CONTENT_H = H - CONTENT_Y - BAR_ZONE
        ART_SIZE  = min(CONTENT_H, 150)

        track   = page.get("track",  "") or ""
        artist  = page.get("artist", "") or ""
        album   = page.get("album",  "") or ""
        art_url = page.get("art_url")

        playlist  = page.get("playlist", "") or ""
        cache_key = (track, artist, album, art_url, playlist, ART_SIZE, W, H)
        sc = _spotify_render_cache

        # If the cached frame was built while the art fetch was failing and the
        # art has since arrived (prefetched by the Spotify thread), rebuild it.
        if (sc["key"] == cache_key and not sc.get("had_art")
                and art_url and (art_url, ART_SIZE) in _spotify_art_cache):
            sc["key"] = None

        if sc["key"] != cache_key:
            # Only touch the art cache / network on a rebuild — never per tick
            art_img = _fetch_album_art(art_url, ART_SIZE) if art_url else None
            BG      = _album_bg_color(art_img) if art_img else (25, 20, 20)
            img = render_spotify_page(page, layout)
            _, ARTIST_C, _ = _adaptive_text_colors(BG)
            sc.update(
                key=cache_key, bg_arr=_pil_to_arr(img),
                had_art=art_img is not None,
                BAR_Y=H - BAR_ZONE + 6, T_Y=H - BAR_ZONE + 6 + 8, EDGE=EDGE,
                f_time=_get_font(14, layout),
                BG=BG, GREEN=(29, 185, 84), MUTED=ARTIST_C, DIM=(51, 51, 51),
            )

        # Compose frame from cache — title is static, only progress zone updates
        frame = sc["bg_arr"].copy()

        # Progress zone (small PIL image, height = BAR_ZONE rows)
        BAR_ZONE_ = BAR_ZONE
        bar_y_z   = sc["BAR_Y"] - (H - BAR_ZONE_)
        t_y_z     = sc["T_Y"]   - (H - BAR_ZONE_)
        EDGE_     = sc["EDGE"]
        DIM_      = sc["DIM"];   GREEN_ = sc["GREEN"];  MUTED_ = sc["MUTED"]
        f_time_   = sc["f_time"]

        prog = Image.new("RGB", (W, BAR_ZONE_), sc["BG"])
        pdraw = ImageDraw.Draw(prog)
        duration_ms = page.get("duration_ms") or 0
        current_ms  = _interpolate_progress(
            track, page.get("progress_ms") or 0, duration_ms)

        def _fmt(ms):
            s = max(0, ms) // 1000
            return f"{s // 60}:{s % 60:02d}"

        pdraw.line([(EDGE_, bar_y_z), (W - EDGE_, bar_y_z)], fill=DIM_, width=4)
        if duration_ms > 0:
            fill_x = EDGE_ + int((W - 2 * EDGE_) * min(current_ms / duration_ms, 1.0))
            if fill_x > EDGE_:
                pdraw.line([(EDGE_, bar_y_z), (fill_x, bar_y_z)], fill=GREEN_, width=4)
            pos_str = _fmt(current_ms)
            rem_str = _fmt(max(0, duration_ms - current_ms))
            rw, _   = _text_size(pdraw, rem_str, f_time_)
            pdraw.text((EDGE_, t_y_z),        pos_str, font=f_time_, fill=MUTED_)
            pdraw.text((W - rw - EDGE_, t_y_z), rem_str, font=f_time_, fill=MUTED_)

        frame[H - BAR_ZONE_:, :] = _pil_to_arr(prog)
        return frame.tobytes()
    except Exception as exc:
        print(f"[render] spotify fast path: {exc}")
        return None


# ── Main renderer ────────────────────────────────────────────────────────────────────

def render_page_pil(page: dict, layout: dict | None = None,
                    _out: dict | None = None) -> "Image.Image":
    with _render_lock:
        return _render_page_pil_locked(page, layout, _out)


def _render_page_pil_locked(page: dict, layout: dict | None = None,
                            _out: dict | None = None) -> "Image.Image":
    global _current_scroll_zones
    _current_scroll_zones = []

    if layout is None:
        layout = load_layout()

    # Spotify now-playing — bypass normal text renderer
    if page.get("_name") == "spotify":
        try:
            return render_spotify_page(page, layout)
        except Exception as exc:
            print(f"[render] spotify page: {exc}")

    # Custom image page — bypass normal text renderer
    if page.get("_name") == "custom_image" and page.get("image_path"):
        try:
            return render_custom_image_page(page["image_path"], layout)
        except Exception as exc:
            print(f"[render] custom_image {page['image_path']}: {exc}")
            # Fall through to blank black frame on error

    W  = layout["canvas"]["width"]
    H  = layout["canvas"]["height"]
    hh = layout["header"]["height"]
    fh = layout["footer"]["height"]
    lm = layout["content"]["left_margin"]
    rm = layout["content"]["right_margin"]
    gap_min = layout["content"]["line_gap_min"]

    img  = Image.new("RGB", (W, H), (0, 0, 0))
    _bg  = page.get("bg")            # vertical [top, bottom] gradient (sky)
    _bgv = page.get("bg_vignette")   # edge→center [edge, center] vignette (status)
    if _bgv:
        try:
            _fill_vignette(img, tuple(_bgv[0]), tuple(_bgv[1]))
        except Exception as exc:
            print(f"[render] vignette: {exc}")
    elif _bg:
        try:
            _fill_gradient(img, tuple(_bg[0]), tuple(_bg[1]))
        except Exception as exc:
            print(f"[render] gradient: {exc}")

    def _bg_sample(y: int) -> "tuple | None":
        """Background colour beneath a (horizontally-centered) line at row y."""
        if _bgv:
            return _vignette_at(tuple(_bgv[0]), tuple(_bgv[1]), W // 2, y, W, H)
        if _bg:
            return _bg_row(_bg, y, H)
        return None

    draw = ImageDraw.Draw(img)

    if hh > 0:
        draw.rectangle([0, 0, W, hh], fill=tuple(layout["header"]["bg"]))
        title   = page.get("title", "")
        title_f = _get_font(20, layout)
        tw, th  = _text_size(draw, title, title_f)
        draw.text(((W - tw) // 2, (hh - th) // 2), title,
                  font=title_f, fill=_pil_color(layout["header"]["title_color"]))
        draw.line([(0, hh), (W, hh)], fill=(60, 60, 60), width=1)

    if fh > 0:
        draw.rectangle([0, H - fh, W, H], fill=(0, 0, 30))
        draw.line([(0, H - fh), (W, H - fh)], fill=(60, 60, 60), width=1)

    grid_items = page.get("hourly_grid") or []
    gh         = layout["grid"]["height"] if grid_items else 0
    grid_top   = H - fh - gh
    content_y0 = hh + (1 if hh > 0 else 0)
    content_h  = grid_top - content_y0

    lines      = list(page.get("lines") or [])
    page_name  = page.get("_name", "")
    positions  = layout.get("line_positions", {}).get(page_name, [])
    if page.get("notice"):   # error/loading text has nothing to do with the usual lines
        positions = []
    positions  = [(p if isinstance(p, dict) else {}) for p in positions]  # guard null entries
    # When _out is provided (layout editor), record the center-Y actually used
    # for each line so the editor can freeze auto positions without guessing.
    line_centers = [None] * len(lines) if _out is not None else None
    icon_name  = page.get("weather_icon")
    icon_r    = int(layout["icon"].get("radius") or 0)
    icon_gap  = int(layout["icon"].get("gap") or 0)
    _ix = layout["icon"].get("x")
    _iy = layout["icon"].get("y")
    icon_cx = int(_ix) if _ix is not None else (lm + icon_r)
    icon_cy = int(_iy) if _iy is not None else (content_y0 + content_h // 2)

    line_fonts   = []
    line_heights = []
    for i, ln in enumerate(lines):
        pos = positions[i] if i < len(positions) else {}
        h   = max(6, int(pos.get("h") or 14))
        f   = _get_font(h, layout)
        _, lh = _text_size(draw, ln.get("text", "") or " ", f)
        line_fonts.append(f)
        line_heights.append(max(lh, h // 2))

    total_text_h = sum(lh for i, lh in enumerate(line_heights)
                       if (positions[i].get("y") if i < len(positions) else None) is None
                       and (positions[i].get("visible", True) if i < len(positions) else True))
    n_auto = sum(1 for i in range(len(lines))
                 if (positions[i].get("y") if i < len(positions) else None) is None
                 and (positions[i].get("visible", True) if i < len(positions) else True))
    gap    = max(gap_min, (content_h - total_text_h) // (n_auto + 1)) if n_auto > 0 else gap_min
    auto_y = content_y0 + gap

    for i, ln in enumerate(lines):
        pos        = positions[i] if i < len(positions) else {}
        if not pos.get("visible", True):
            continue
        explicit_y = pos.get("y")
        explicit_x = pos.get("x")
        f          = line_fonts[i]
        lh         = line_heights[i]
        text       = ln.get("text", "")
        color      = _pil_color(ln.get("color", "white"))
        right      = ln.get("right", "")
        rc         = _pil_color(ln.get("rightColor") or ln.get("color", "white"))

        pos_h    = max(6, int(pos.get("h") or 14))
        y_top    = (int(explicit_y) - pos_h // 2) if explicit_y is not None else auto_y
        if line_centers is not None:
            # Same value whether auto or explicit: storing this as an explicit
            # `y` reproduces the identical y_top on the next render.
            line_centers[i] = y_top + pos_h // 2
        # Adaptive contrast: brighten text toward white only as much as the local
        # background (gradient row or vignette) requires. Large text (≥19px bold)
        # uses the 3:1 WCAG threshold; smaller text uses 4.5:1.
        bg_here = _bg_sample(y_top + pos_h // 2)
        if bg_here:
            min_ratio = 3.0 if pos_h >= 19 else 4.5
            color = _contrast_safe(color, bg_here, min_ratio)
            rc    = _contrast_safe(rc, bg_here, min_ratio)
        right_bound = W - rm
        tw, _ = _text_size(draw, text, f)

        if ln.get("wrap") and not right and not (i == 0 and icon_name):
            max_w  = W - lm - rm
            pos_h  = max(6, int(pos.get("h") or 14))
            active_font = f
            for pct in range(0, 21, 5):
                pt = max(6, round(pos_h * (100 - pct) / 100))
                candidate = _get_font(pt, layout)
                active_font = candidate
                if _text_size(draw, text, candidate)[0] <= max_w:
                    break
            # Editor previews (_out given) must not disturb the live page's scrolling
            scroll_slot = f"{page_name}_{i}" if _out is None else f"preview:{page_name}_{i}"
            tw_full, th_sub = _text_size(draw, text, active_font)
            if tw_full <= max_w:
                _stop_scroll(scroll_slot)
                cx = int(explicit_x) if explicit_x is not None else W // 2
                draw.text((cx - tw_full // 2, y_top), text, font=active_font, fill=color)
            else:
                words = text.split()
                last_mid = 0
                for mid in range(1, len(words) + 1):
                    if _text_size(draw, " ".join(words[:mid]), active_font)[0] <= max_w:
                        last_mid = mid
                    else:
                        break
                if last_mid == 0:
                    needs_marquee = True
                    l1, l2 = text, ""
                else:
                    l1     = " ".join(words[:last_mid])
                    l2_raw = " ".join(words[last_mid:])
                    needs_marquee = bool(l2_raw and _text_size(draw, l2_raw, active_font)[0] > max_w)
                    if not needs_marquee:
                        l2 = _truncate_to_fit(draw, l2_raw, active_font, max_w) if l2_raw else ""

                if not needs_marquee:
                    _stop_scroll(scroll_slot)
                if needs_marquee:
                    tw_s, th_s = _text_size(draw, text, active_font)
                    offset, _  = _tick_scroll(scroll_slot, text, tw_s, max_w)
                    center_y   = y_top + lh // 2
                    scroll_y   = center_y - th_s // 2
                    cx         = int(explicit_x) if explicit_x is not None else W // 2
                    paste_x    = cx - max_w // 2
                    if tw_s > 0:
                        gap_px  = _SCROLL_GAP
                        tw_gap  = tw_s + gap_px
                        strip_w = tw_gap + tw_s
                        # Build/update strip cache (expensive text draw, only on content change)
                        sc = _page_strip_cache.get(scroll_slot)
                        if sc is None or sc["key"] != text or sc.get("color") != color:
                            strip_pil = Image.new("RGB", (strip_w, th_s + 2), (0, 0, 0))
                            sd        = ImageDraw.Draw(strip_pil)
                            sd.text((0, 0),      text, font=active_font, fill=color)
                            sd.text((tw_gap, 0), text, font=active_font, fill=color)
                            _page_strip_cache[scroll_slot] = {
                                "key": text, "color": color,
                                "strip_pil": strip_pil,
                                "arr": _pil_to_arr(strip_pil) if _NUMPY else None,
                                "title_w": tw_s, "tw_gap": tw_gap, "strip_w": strip_w,
                                "strip_h": th_s + 2, "max_w": max_w,
                            }
                        else:
                            strip_pil = sc["strip_pil"]
                        # Record zone for bg cache (used by render_page_rgb565 fast path).
                        # Includes the text so compose can verify the strip cache
                        # still holds THIS text (another thread may replace it).
                        _current_scroll_zones.append(
                            (scroll_slot, text, paste_x, scroll_y, max_w, th_s + 2))
                        # PIL paste for correctness (also used by non-numpy callers)
                        off    = int(offset) % tw_gap
                        crop_w = min(max_w, strip_w - off)
                        if crop_w > 0:
                            img.paste(strip_pil.crop((off, 0, off + crop_w, th_s + 2)),
                                      (paste_x, scroll_y))
                        # Wrap: continue from the strip start so the marquee never
                        # blanks at the end of a cycle (matches the numpy path)
                        if 0 < crop_w < max_w:
                            img.paste(strip_pil.crop((0, 0, max_w - crop_w, th_s + 2)),
                                      (paste_x + crop_w, scroll_y))
                else:
                    n_sub       = 2 if l2 else 1
                    gap2        = 2
                    total_block = th_sub * n_sub + gap2 * (n_sub - 1)
                    center_y    = y_top + lh // 2
                    sub_y       = center_y - total_block // 2
                    cx          = int(explicit_x) if explicit_x is not None else W // 2
                    for sub_text in ([l1, l2] if l2 else [l1]):
                        stw = _text_size(draw, sub_text, active_font)[0]
                        draw.text((cx - stw // 2, sub_y), sub_text, font=active_font, fill=color)
                        sub_y += th_sub + gap2

        elif ln.get("wrap_left") and not right and not (i == 0 and icon_name):
            x_start = int(explicit_x) if explicit_x is not None else lm
            max_w   = W - x_start - rm
            tw_full, th_sub = _text_size(draw, text, f)
            if tw_full <= max_w:
                draw.text((x_start, y_top), text, font=f, fill=color)
            else:
                words = text.split()
                last_mid = 0
                for mid in range(1, len(words) + 1):
                    if _text_size(draw, " ".join(words[:mid]), f)[0] <= max_w:
                        last_mid = mid
                    else:
                        break
                if last_mid == 0:
                    l1 = _truncate_to_fit(draw, words[0] if words else text, f, max_w)
                    l2 = ""
                else:
                    l1     = " ".join(words[:last_mid])
                    l2_raw = " ".join(words[last_mid:])
                    l2     = _truncate_to_fit(draw, l2_raw, f, max_w) if l2_raw else ""
                draw.text((x_start, y_top), l1, font=f, fill=color)
                if l2:
                    draw.text((x_start, y_top + th_sub + 2), l2, font=f, fill=color)

        elif i == 0 and icon_name:
            _draw_weather_icon(img, draw, icon_name, icon_cx, icon_cy, icon_r)
            pos_h = max(6, int(pos.get("h") or 14))
            cx = int(explicit_x) if explicit_x is not None else (lm + icon_r * 2 + icon_gap + tw // 2)
            max_w = min(W - lm - rm, max(1, 2 * (right_bound - cx)))
            aqi   = page.get("aqi_overlay")
            if aqi and cx < _aqi_center(layout):
                # Three-digit temperatures would otherwise run into the AQI value
                aqi_w = _text_size(draw, str(aqi.get("value", "")),
                                   _get_font(layout["aqi"]["value_size"], layout))[0]
                max_w = min(max_w, max(1, _aqi_center(layout) - aqi_w // 2 - 6 - lm))
            f, text, tw = _fit_text(draw, text, f, pos_h, max_w, layout)
            if explicit_x is not None:
                x_left = max(lm, min(lm + max_w - tw if aqi else right_bound - tw,
                                     int(explicit_x) - tw // 2))
            else:
                x_left = lm + icon_r * 2 + icon_gap
            draw.text((x_left, y_top), text, font=f, fill=color)

        elif right:
            pos_h = max(6, int(pos.get("h") or 14))
            cx = int(explicit_x) if explicit_x is not None else lm
            max_w = min(W - lm - rm, max(1, 2 * (right_bound - cx)))
            f, text, tw = _fit_text(draw, text, f, pos_h, max_w, layout)
            if explicit_x is not None:
                x_left = max(lm, min(right_bound - tw, int(explicit_x) - tw // 2))
            else:
                x_left = lm
            draw.text((x_left, y_top), text, font=f, fill=color)
            rw, _ = _text_size(draw, right, f)
            draw.text((W - rm - rw, y_top), right, font=f, fill=rc)

        else:
            pos_h = max(6, int(pos.get("h") or 14))
            if ln.get("left_align"):
                x_left = int(explicit_x) if explicit_x is not None else lm
                max_w  = right_bound - x_left
                f, text, tw = _fit_text(draw, text, f, pos_h, max_w, layout)
                draw.text((x_left, y_top), text, font=f, fill=color)
            else:
                cx = int(explicit_x) if explicit_x is not None else W // 2
                max_w = min(W - lm - rm, max(1, 2 * (right_bound - cx)))
                f, text, tw = _fit_text(draw, text, f, pos_h, max_w, layout)
                x_left = max(lm, min(right_bound - tw, cx - tw // 2))
                draw.text((x_left, y_top), text, font=f, fill=color)

        if explicit_y is None:
            auto_y += lh + gap

    if page.get("aqi_overlay"):
        _render_aqi_overlay(draw, page["aqi_overlay"], layout)
    if grid_items:
        _render_hourly_grid(draw, grid_items, grid_top, layout, img=img, _bg=_bg)

    if page.get("stale"):
        draw.rectangle([0, 0, W - 1, H - 1], outline=(140, 90, 0), width=2)

    if _out is not None:
        _out["line_centers"] = line_centers

    return img


def _img_to_rgb565(img: "Image.Image") -> bytes:
    """Convert a PIL RGB image to little-endian RGB565 bytes.

    Uses numpy vectorised ops when available (~5-10x faster on ARMv6),
    otherwise falls back to a pure-Python tobytes() loop (~2x faster than
    the previous px[x,y] nested loop approach).
    """
    if _NUMPY:
        a = _np.frombuffer(img.tobytes(), _np.uint8).reshape(-1, 3).astype(_np.uint16)
        p = ((a[:, 0] & 0xF8) << 8) | ((a[:, 1] & 0xFC) << 3) | (a[:, 2] >> 3)
        return p.astype('<u2').tobytes()
    raw = img.tobytes()
    n   = len(raw) // 3
    buf = bytearray(n * 2)
    for i in range(n):
        r, g, b = raw[i*3], raw[i*3+1], raw[i*3+2]
        p = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        buf[i*2]   = p & 0xFF
        buf[i*2+1] = p >> 8
    return bytes(buf)


def _compose_page_from_cache(page_name: str, page: dict) -> "bytes | None":
    """Compose a page frame from cached bg_arr + strip arrays. Returns None on miss."""
    bg_e = _page_bg_cache.get(page_name)
    if bg_e is None or bg_e.get("page") is not page:
        return None
    try:
        frame = bg_e["bg_arr"].copy()
        for slot, expect_text, px, py, pw, ph in bg_e["zones"]:
            sc = _page_strip_cache.get(slot)
            if sc is None or sc.get("arr") is None:
                return None
            if sc["key"] != expect_text:
                # Strip was rebuilt for different content (e.g. an editor
                # preview render) — fall back to a full PIL render.
                return None
            # Advance scroll state (normally done inside render_page_pil)
            off, needs = _tick_scroll(slot, sc["key"], sc["title_w"], sc["max_w"])
            if not needs:
                return None  # text no longer scrolling — fall back to PIL
            sa    = sc["arr"]
            sw    = sc["strip_w"]
            avail = sw - off
            if avail >= pw:
                frame[py:py+ph, px:px+pw] = sa[:, off:off+pw]
            else:
                frame[py:py+ph, px:px+avail]   = sa[:, off:]
                frame[py:py+ph, px+avail:px+pw] = sa[:, :pw-avail]
        return frame.tobytes()
    except Exception as exc:
        print(f"[render] page compose: {exc}")
        return None


def _build_page_cache(page_name: str, page: dict,
                      img: "Image.Image", zones: list) -> None:
    """Store bg_arr (scroll zones blanked) and zone metadata for this page object.

    The page itself is kept, not its id(): Python reuses ids of freed objects,
    so an id match could serve one event's frame for another.
    """
    try:
        bg_img  = img.copy()
        bg_draw = ImageDraw.Draw(bg_img)
        for _, _, px, py, pw, ph in zones:
            # PIL rectangle bounds are inclusive — subtract 1 so the blanked
            # area exactly matches the pw×ph zone the compose path overwrites
            bg_draw.rectangle([px, py, px + pw - 1, py + ph - 1], fill=(0, 0, 0))
        _page_bg_cache[page_name] = {
            "page":    page,
            "bg_arr":  _pil_to_arr(bg_img),
            "zones":   zones[:],
        }
    except Exception as exc:
        print(f"[render] page cache build: {exc}")


def _rotate_rgb565(data: bytes) -> bytes:
    """Reverse all 16-bit pixel words — equivalent to 180° rotation."""
    if _NUMPY:
        return _np.frombuffer(data, '<u2')[::-1].tobytes()
    n   = len(data) // 2
    buf = bytearray(n * 2)
    for i in range(n):
        j = n - 1 - i
        buf[i*2], buf[i*2+1] = data[j*2], data[j*2+1]
    return bytes(buf)


def render_page_rgb565(page: dict, layout: dict | None = None,
                       rotate_180: bool = False) -> bytes:
    """Render a page to raw RGB565 bytes for the framebuffer."""
    with _render_lock:
        return _render_page_rgb565_locked(page, layout, rotate_180)


def _render_page_rgb565_locked(page: dict, layout: dict | None = None,
                               rotate_180: bool = False) -> bytes:
    page_name = page.get("_name", "")

    # ── Spotify fast path: full numpy cache, tiny PIL progress zone ───────────────
    if page_name == "spotify":
        data = _render_spotify_fast(page, layout)
        if data is not None:
            return _rotate_rgb565(data) if rotate_180 else data

    # ── General scroll page fast path: skip PIL on cache hit ─────────────────────
    if _NUMPY and page_name not in ("custom_image",):
        data = _compose_page_from_cache(page_name, page)
        if data is not None:
            return _rotate_rgb565(data) if rotate_180 else data

    # ── Full PIL render (cache miss or numpy unavailable) ───────────────────────
    img = render_page_pil(page, layout)

    # If scroll zones were found, build/update bg cache for future ticks
    if _NUMPY and _current_scroll_zones and page_name not in ("custom_image",):
        _build_page_cache(page_name, page, img, _current_scroll_zones)
        # Use the newly cached data for this frame too
        data = _compose_page_from_cache(page_name, page)
        if data is not None:
            return _rotate_rgb565(data) if rotate_180 else data

    # ── Standard PIL → RGB565 (non-scroll pages or numpy unavailable) ───────────
    data = _img_to_rgb565(img)
    return _rotate_rgb565(data) if rotate_180 else data


def render_sleep_frame(W: int, H: int, x_off: int = 0, y_off: int = 0,
                       rotate_180: bool = False, layout: dict | None = None) -> bytes:
    """Render a black screensaver frame with 'zzz' shifted by (x_off, y_off) from center."""
    img  = Image.new("RGB", (W, H), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = _get_font(64, layout or {"font": {"path": ""}})
    text = "zzz"
    tw, th = _text_size(draw, text, font)
    x = max(0, min((W - tw) // 2 + x_off, W - tw))
    y = max(0, min((H - th) // 2 + y_off, H - th))
    draw.text((x, y), text, font=font, fill=(70, 70, 70))
    data = _img_to_rgb565(img)
    return _rotate_rgb565(data) if rotate_180 else data


def solid_frame(W: int, H: int, color_rgb: tuple[int, int, int]) -> bytes:
    """Return a solid-color RGB565 frame (for shutdown/error states)."""
    r, g, b = color_rgb
    p = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    pixel = bytes([p & 0xFF, (p >> 8) & 0xFF])
    return pixel * (W * H)
