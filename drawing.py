"""Drawing primitives shared by every page: colours, fonts, text fitting, RGB565."""
from __future__ import annotations

import functools
import math

from PIL import Image, ImageDraw, ImageFont

try:
    import numpy as np
    NUMPY = True
except ImportError:
    np = None
    NUMPY = False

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


def pil_color(name: str) -> tuple:
    return _PIL_COLORS.get(name, (255, 255, 255))


def fill_gradient(img: "Image.Image", top: tuple, bottom: tuple) -> None:
    """Paint a vertical top→bottom gradient over the whole image, in place."""
    W, H = img.size
    if H <= 1:
        return
    if NUMPY:
        t = np.array(top, np.float32)
        b = np.array(bottom, np.float32)
        f = np.linspace(0.0, 1.0, H, dtype=np.float32).reshape(H, 1)
        rows = t * (1.0 - f) + b * f                        # H×3
        column = Image.fromarray(rows.astype(np.uint8)[:, None, :].copy(), "RGB")
        img.paste(column.resize((W, H), Image.NEAREST))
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


def vignette_at(edge: tuple, center: tuple, x: int, y: int, W: int, H: int) -> tuple:
    """Interpolated vignette colour at pixel (x, y): edge→center by distance."""
    t = _vignette_t(x, y, W, H)
    return tuple(int(edge[i] * (1 - t) + center[i] * t) for i in range(3))


@functools.lru_cache(maxsize=4)
def _vignette_map(W: int, H: int) -> tuple:
    """(index per pixel, distinct values): _vignette_t for the whole screen.

    It only depends on the size, and has a few hundred distinct values, so a page
    just works out those shades and looks each pixel up. That takes a fraction of
    the time of blending every pixel, which matters on the Pi 1.
    """
    ys = np.arange(H).reshape(H, 1)
    xs = np.arange(W).reshape(1, W)
    band = max(1.0, min(W, H) / _VIGNETTE_BAND_DIV)
    cx = np.clip(band - np.minimum(xs, W - 1 - xs), 0, None).astype(np.float32)
    cy = np.clip(band - np.minimum(ys, H - 1 - ys), 0, None).astype(np.float32)
    t, index = np.unique(np.clip(1.0 - np.hypot(cx, cy) / band, 0.0, 1.0), return_inverse=True)
    return index.ravel(), t


def fill_vignette(img: "Image.Image", edge: tuple, center: tuple) -> None:
    """Paint a vignette: saturated `edge` colour around the border fading inward
    to a dark `center` colour, in place. Keeps the readable dark core for text
    while making the page's status colour pop at the display edges.
    """
    W, H = img.size
    if W <= 1 or H <= 1:
        return
    if NUMPY:
        index, t = _vignette_map(W, H)
        t = t[:, None]
        shades = np.full((len(t), 4), 255, np.uint8)
        shades[:, :3] = np.array(edge, np.float32) * (1.0 - t) + np.array(center, np.float32) * t
        pixels = shades.view(np.uint32).ravel().take(index)
        img.paste(Image.frombytes("RGB", (W, H), pixels.tobytes(), "raw", "RGBX"))
    else:
        d = ImageDraw.Draw(img)
        for y in range(H):
            for x in range(W):
                d.point((x, y), fill=vignette_at(edge, center, x, y, W, H))


# ── Fonts ────────────────────────────────────────────────────────────────────────

_pil_font_cache: dict = {}


def get_font(pt_size, layout: dict):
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


# ── Text helpers ───────────────────────────────────────────────────────────────────────

# Every page is drawn on an RGB image, so one of them can do all the measuring.
_ruler = ImageDraw.Draw(Image.new("RGB", (1, 1)))


def text_size(_draw, text: str, font) -> tuple:
    return _text_size(text, font)


@functools.lru_cache(maxsize=512)   # measuring takes as long as drawing, and pages repeat
def _text_size(text: str, font) -> tuple:
    bb = _ruler.textbbox((0, 0), text, font=font)
    return bb[2] - bb[0], bb[3] - bb[1]


def truncate_to_fit(draw, text: str, font, max_w: int) -> str:
    if not text or text_size(draw, text, font)[0] <= max_w:
        return text
    lo, hi = 0, len(text)
    while lo < hi - 1:
        mid = (lo + hi) // 2
        if text_size(draw, text[:mid] + "..", font)[0] <= max_w:
            lo = mid
        else:
            hi = mid
    return (text[:lo] + "..") if lo > 0 else ".."


def words_that_fit(draw, words: list[str], font, max_w: int) -> int:
    """How many leading words fit on one line of max_w pixels."""
    for count in range(len(words), 0, -1):
        if text_size(draw, " ".join(words[:count]), font)[0] <= max_w:
            return count
    return 0


def shrink_to_fit(draw, text: str, base_pt: int, max_shrink: float,
                   max_w: int, layout: dict) -> tuple:
    """Return (font, text), shrinking up to max_shrink before truncating."""
    if not text:
        return get_font(base_pt, layout), text
    min_pt = max(8, round(base_pt * (1.0 - max_shrink)))
    for pt in range(base_pt, min_pt - 1, -1):
        f = get_font(pt, layout)
        if text_size(draw, text, f)[0] <= max_w:
            return f, text
    f = get_font(min_pt, layout)
    return f, truncate_to_fit(draw, text, f, max_w)



def fit_text(draw, text: str, f, pos_h: int, max_w: int, layout: dict):
    tw = text_size(draw, text, f)[0]
    if tw <= max_w:
        return f, text, tw
    sf = get_font(max(6, round(pos_h * 0.8)), layout)
    stw = text_size(draw, text, sf)[0]
    if stw <= max_w:
        return sf, text, stw
    text = truncate_to_fit(draw, text, sf, max_w)
    return sf, text, text_size(draw, text, sf)[0]


# ── Contrast ─────────────────────────────────────────────────────────────────────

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


def gradient_at(bg, y: int, H: int) -> tuple:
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


@functools.lru_cache(maxsize=256)   # pages repeat the same few colours
def contrast_safe(color: tuple, bg: tuple, min_ratio: float = 4.5) -> tuple:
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


def adaptive_text_colors(bg: tuple) -> tuple:
    """Return (title_color, artist_color, album_color) with readable contrast against bg."""
    bg_lum = _wcag_lum(*bg)
    if bg_lum >= 0.179:
        return (15, 15, 15), (50, 50, 50), (80, 80, 80)
    title = (255, 255, 255)
    v_artist = max(160, _min_gray_for_contrast(bg_lum, 4.5))
    v_album  = max(130, _min_gray_for_contrast(bg_lum, 3.0))
    return title, (v_artist, v_artist, v_artist), (v_album, v_album, v_album)


# ── RGB565 ───────────────────────────────────────────────────────────────────────

# Smaller strips use less memory, but each one costs numpy call overhead.
_STRIP_PX = 16384


def to_rgb565(img: "Image.Image") -> bytes:
    """Convert a PIL RGB image to little-endian RGB565 bytes.

    Uses numpy vectorised ops when available (~5-10x faster on ARMv6),
    otherwise falls back to a pure-Python tobytes() loop (~2x faster than
    the previous px[x,y] nested loop approach).
    """
    if NUMPY:
        return to_rgb565_array(img).tobytes()
    raw = img.tobytes()
    n   = len(raw) // 3
    buf = bytearray(n * 2)
    for i in range(n):
        r, g, b = raw[i*3], raw[i*3+1], raw[i*3+2]
        p = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
        buf[i*2]   = p & 0xFF
        buf[i*2+1] = p >> 8
    return bytes(buf)


def to_rgb565_array(img: "Image.Image") -> "np.ndarray":
    """Convert PIL RGB image to H×W uint16 numpy array in little-endian RGB565.

    Works on whole pixels (32 bits: red, green, blue, unused), a strip at a time
    in reused buffers, which touches far less memory than handling the colours
    of the whole screen separately.
    """
    pixels = np.frombuffer(img.tobytes("raw", "RGBX"), '<u4')
    out    = np.empty(len(pixels), '<u2')
    word   = np.empty(min(_STRIP_PX, len(pixels)), np.uint32)
    part   = np.empty_like(word)
    for start in range(0, len(pixels), _STRIP_PX):
        src  = pixels[start:start + _STRIP_PX]
        w, p = word[:len(src)], part[:len(src)]
        np.bitwise_and(src, 0xF8, out=w)
        w <<= 8
        np.right_shift(src, 5, out=p)
        p &= 0x7E0
        w |= p
        np.right_shift(src, 19, out=p)
        p &= 0x1F
        w |= p
        out[start:start + len(src)] = w
    return out.reshape(img.height, img.width)


def rotate_rgb565(data: bytes) -> bytes:
    """Reverse all 16-bit pixel words — equivalent to 180° rotation."""
    if NUMPY:
        return np.frombuffer(data, '<u2')[::-1].tobytes()
    n   = len(data) // 2
    buf = bytearray(n * 2)
    for i in range(n):
        j = n - 1 - i
        buf[i*2], buf[i*2+1] = data[j*2], data[j*2+1]
    return bytes(buf)
