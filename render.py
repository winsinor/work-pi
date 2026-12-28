"""Rendering entry points: page dict → RGB image → RGB565 bytes.

The pieces live in their own modules: page_layout (positions), drawing (colours,
fonts, RGB565), text_page, now_playing_page, scrolling and weather_icons.
"""
from __future__ import annotations

import os
import threading

from PIL import Image, ImageDraw, ImageOps

import drawing
import now_playing_page
import page_layout
import scrolling
from drawing import get_font, rotate_rgb565, text_size, to_rgb565, to_rgb565_array
from page_layout import load_layout
from text_page import TextPage

# Serialises rendering across threads: the display loop and the layout editor's
# preview share the caches here, in scrolling and in now_playing_page. Reentrant,
# because render_page_rgb565 calls render_page_pil.
_render_lock = threading.RLock()


def invalidate_layout_cache() -> None:
    """Forget the layout and everything drawn with it. Call after saving a new one."""
    with _render_lock:
        page_layout.invalidate_cache()
        _page_cache.clear()
        scrolling.strips.clear()
        now_playing_page.clear_frame_cache()


# ── Custom image page ─────────────────────────────────────────────────────────────

_custom_image_cache: dict = {}  # (path, mtime, W, H) → PIL Image


def render_custom_image_page(image_path: str, layout: dict) -> "Image.Image":
    """The image scaled and cropped to fill the screen, cached until the file changes."""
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


# ── Any page → image ──────────────────────────────────────────────────────────────

def render_page_pil(page: dict, layout: dict | None = None,
                    _out: dict | None = None) -> "Image.Image":
    """Render a page. Pass _out for an editor preview: it receives `line_centers`."""
    with _render_lock:
        return _render(page, layout or load_layout(), _out)[0]


def _render(page: dict, layout: dict, _out: dict | None = None) -> tuple:
    """Return (image, scroll zones)."""
    name = page.get("_name")
    try:
        if name == "spotify":
            return now_playing_page.render_now_playing(page, layout), []
        if name == "custom_image" and page.get("image_path"):
            return render_custom_image_page(page["image_path"], layout), []
    except Exception as exc:
        print(f"[render] {name}: {exc}")   # falls through to a page without any lines
    text_page = TextPage(page, layout, preview=_out is not None)
    img = text_page.render()
    if _out is not None:
        _out["line_centers"] = text_page.line_centers
    return img, text_page.zones


# ── Any page → framebuffer bytes ──────────────────────────────────────────────────

# Pages with a marquee are redrawn ~15×/s. The frame is kept with the marquee
# blanked out, so each tick only has to copy the scrolled strip into it.
# The page itself is kept, not its id(): Python reuses the ids of freed objects,
# so an id match could serve one event's frame for another.
_page_cache: dict = {}   # page name → {page, frame, zones}


def _compose_from_cache(name: str, page: dict) -> "bytes | None":
    """The next marquee frame, or None if the page has to be drawn in full."""
    cached = _page_cache.get(name)
    if cached is None or cached["page"] is not page:
        return None
    frame = cached["frame"].copy()
    for zone in cached["zones"]:
        strip = scrolling.strips.get(zone.slot)
        if strip is None or strip["arr"] is None or strip["key"] != zone.text:
            return None   # the strip was rebuilt for other text
        offset, scrolls = scrolling.tick_scroll(zone.slot, zone.text, strip["title_w"], strip["max_w"])
        if not scrolls:
            return None
        arr   = strip["arr"]
        shown = min(zone.w, arr.shape[1] - offset)
        rows  = frame[zone.y:zone.y + zone.h]
        rows[:, zone.x:zone.x + shown] = arr[:, offset:offset + shown]
        rows[:, zone.x + shown:zone.x + zone.w] = arr[:, :zone.w - shown]
    return frame.tobytes()


def _render_rgb565(page: dict, layout: dict) -> bytes:
    name = page.get("_name", "")
    if name == "spotify":
        data = now_playing_page.render_now_playing_fast(page, layout)
        if data is not None:
            return data
    data = _compose_from_cache(name, page)
    if data is not None:
        return data
    img, zones = _render(page, layout)
    on_screen = all(z.x >= 0 and z.y >= 0 and z.x + z.w <= img.width and z.y + z.h <= img.height
                    for z in zones)
    if drawing.NUMPY and zones and on_screen:
        # Compose this frame too, so the first one looks like the ones after it
        _page_cache[name] = {"page": page, "frame": to_rgb565_array(img), "zones": zones}
        data = _compose_from_cache(name, page)
    return data if data is not None else to_rgb565(img)


def render_page_rgb565(page: dict, layout: dict | None = None,
                       rotate_180: bool = False) -> bytes:
    """Render a page to raw RGB565 bytes for the framebuffer."""
    with _render_lock:
        data = _render_rgb565(page, layout or load_layout())
    return rotate_rgb565(data) if rotate_180 else data


def render_sleep_frame(W: int, H: int, x_off: int = 0, y_off: int = 0,
                       rotate_180: bool = False, layout: dict | None = None) -> bytes:
    """Render a black screensaver frame with 'zzz' shifted by (x_off, y_off) from center."""
    img  = Image.new("RGB", (W, H), (0, 0, 0))
    draw = ImageDraw.Draw(img)
    font = get_font(64, layout or {"font": {"path": ""}})
    text = "zzz"
    tw, th = text_size(draw, text, font)
    x = max(0, min((W - tw) // 2 + x_off, W - tw))
    y = max(0, min((H - th) // 2 + y_off, H - th))
    draw.text((x, y), text, font=font, fill=(70, 70, 70))
    data = to_rgb565(img)
    return rotate_rgb565(data) if rotate_180 else data


def solid_frame(W: int, H: int, color_rgb: tuple[int, int, int]) -> bytes:
    """Return a solid-color RGB565 frame (for shutdown/error states)."""
    r, g, b = color_rgb
    p = ((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3)
    pixel = bytes([p & 0xFF, (p >> 8) & 0xFF])
    return pixel * (W * H)
