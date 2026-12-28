"""Now-playing page for Spotify and Navidrome: album art, track details and a live progress bar."""
from __future__ import annotations

import io
import os
import re
import time
from typing import Callable

from PIL import Image, ImageDraw, ImageOps

import drawing
from drawing import (
    adaptive_text_colors, get_font, shrink_to_fit, text_size, to_rgb565_array, truncate_to_fit,
    words_that_fit,
)

_BASE = os.path.dirname(os.path.abspath(__file__))

# ── Album art ─────────────────────────────────────────────────────────────────────
#
# prefetch_art() runs on the fetch threads. Rendering only ever reads the cache,
# so a slow image server can't freeze the display.

ART_PX       = 150             # size kept in the cache, and the most the page uses
_ART_RETRY_S = 60.0            # back off this long before retrying a failed download
_art_cache: dict = {}          # track["art"] → PIL Image, ART_PX square
_art_fail_at: dict = {}        # track["art"] → monotonic time of last failed download


def prefetch_art(art: str | None, download: Callable[[str], bytes]) -> None:
    """Get album art ready to draw, unless it's cached or failed very recently."""
    if not art or art in _art_cache:
        return
    if time.monotonic() - _art_fail_at.get(art, float("-inf")) < _ART_RETRY_S:
        return
    try:
        img = Image.open(io.BytesIO(download(art))).convert("RGB")
        img = ImageOps.fit(img, (ART_PX, ART_PX), Image.LANCZOS)
    except Exception as exc:
        print(f"[now playing] album art unavailable: {type(exc).__name__}")
        if len(_art_fail_at) >= 30:
            _art_fail_at.clear()
        _art_fail_at[art] = time.monotonic()
        return
    if len(_art_cache) >= 30:
        _art_cache.clear()
    _art_cache[art] = img
    _art_fail_at.pop(art, None)


def _cached_art(art: str | None, size: int) -> "Image.Image | None":
    img = _art_cache.get(art) if art else None
    if img is None or img.size == (size, size):
        return img
    return img.resize((size, size), Image.LANCZOS)


def _album_bg_color(art_img: "Image.Image") -> tuple:
    """Sample album art and return a darkened tint safe for white text."""
    import colorsys
    r, g, b = art_img.resize((1, 1), Image.LANCZOS).getpixel((0, 0))
    h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    v2 = min(v * 0.5, 0.28)
    s2 = min(s * 1.2, 1.0)
    r2, g2, b2 = colorsys.hsv_to_rgb(h, s2, v2)
    return (int(r2 * 255), int(g2 * 255), int(b2 * 255))


_spotify_logo_cache: dict = {}  # h → PIL Image (RGBA, aspect-preserved)
_SPOTIFY_LOGO_FILE = os.path.join(_BASE, "icons", "spotify_logo.png")


def prepare_logo() -> None:
    """Load the Spotify logo ahead of time.

    The official file is thousands of pixels wide, so the first load takes the
    Pi 1 seconds. The fetch thread does it, so the display doesn't stop for it.
    """
    _load_spotify_logo(_LOGO_H)


def _load_spotify_logo(target_h: int) -> "Image.Image | None":
    """Load icons/spotify_logo.png scaled to target_h, preserving aspect ratio."""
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


def _draw_record_icon(draw, x: int, y: int, size: int, color):
    """A simple record, for Navidrome."""
    for inset, fill in ((0, color), (size // 5, (255, 255, 255)), (size * 2 // 5, color)):
        draw.ellipse([x + inset, y + inset, x + size - 1 - inset, y + size - 1 - inset], fill=fill)


_ARTIST_SPLIT_RE = re.compile(r',| feat\.?| ft\.?| \(feat', re.IGNORECASE)

def _primary_artist(artist: str) -> str:
    """Return the text before the first comma or featuring marker."""
    m = _ARTIST_SPLIT_RE.search(artist)
    return artist[:m.start()].strip() if m else artist


_progress: dict = {"track": "", "base_ms": 0, "received_at": 0.0, "last_api_ms": -1}


def _interpolate_progress(track: str, progress_ms: int, duration_ms: int) -> int:
    """Return progress_ms advanced by wall-clock time since last API update.

    progress_ms from the page dict is frozen between track changes, so we must
    not compare it against the growing estimate on every tick — that always
    triggers a reset after 5 s. Instead we only run the seek-detection check
    when the API has actually delivered a *new* value (last_api_ms changes).
    For a constant progress_ms we just interpolate forward indefinitely.
    """
    now = time.time()
    sp  = _progress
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


def _wrap_title(draw, track: str, max_w: int, layout: dict):
    """Fit a track title on one or two lines, shrinking from 24pt to 14pt.

    The largest size that needs no truncation wins; if none does, it is
    truncated at 14pt. Returns (font, line1, line2, line_height).
    """
    words = track.split()
    for pt in range(_TITLE_MAX_PT, _TITLE_MIN_PT - 1, -1):
        f     = get_font(pt, layout)
        w, th = text_size(draw, track, f)
        if w <= max_w:
            return f, track, "", th
        count = words_that_fit(draw, words, f, max_w)
        rest  = " ".join(words[count:])
        if count and text_size(draw, rest, f)[0] <= max_w:
            return f, " ".join(words[:count]), rest, th
    # f, th, count and rest are from the smallest size, which still overflows
    if not count:
        return f, truncate_to_fit(draw, track, f, max_w), "", th
    return f, " ".join(words[:count]), truncate_to_fit(draw, rest, f, max_w), th


# ── Page ──────────────────────────────────────────────────────────────────────────

_TITLE_MAX_PT, _TITLE_MIN_PT = 24, 14

_DARK  = (25,  20,  20)
_GREEN = (29, 185,  84)   # Spotify
_BLUE  = (0,  132, 255)   # Navidrome
_DIM   = (51,  51,  51)

_HEADER_H   = 42
_LOGO_H     = round((_HEADER_H - 10) * 0.8)
_BAR_ZONE   = 34    # px reserved at the bottom: bar, time labels, edge clearance
_EDGE       = 8     # minimum margin from the display edges
_CONTENT_Y  = _HEADER_H + 1
_GAP        = 11    # between title, artist and album
_TITLE_GAP  = 3     # between the two title lines


def _accent(page: dict) -> tuple:
    return _BLUE if page.get("source") == "navidrome" else _GREEN


def _art_size(H: int) -> int:
    return min(H - _CONTENT_Y - _BAR_ZONE, ART_PX)


def render_now_playing(page: dict, layout: dict) -> "Image.Image":
    W, H = layout["canvas"]["width"], layout["canvas"]["height"]
    size = _art_size(H)
    art  = _cached_art(page.get("art"), size)
    bg   = _album_bg_color(art) if art else _DARK
    text_c, muted_c, _ = adaptive_text_colors(bg)

    img  = Image.new("RGB", (W, H), bg)
    draw = ImageDraw.Draw(img)
    _draw_header(img, draw, page, text_c, muted_c, layout)

    draw.rectangle([0, _CONTENT_Y, size - 1, _CONTENT_Y + size - 1], fill=(35, 35, 35), outline=_DIM)
    if art:
        img.paste(art, (0, _CONTENT_Y))

    _draw_track_details(draw, page, size, text_c, layout)
    _draw_progress(draw, page, W, H - _BAR_ZONE, muted_c, layout)
    return img


def _draw_header(img, draw, page: dict, text_c: tuple, muted_c: tuple, layout: dict) -> None:
    W       = layout["canvas"]["width"]
    font    = get_font(14, layout)
    spotify = page.get("source") != "navidrome"
    logo    = _load_spotify_logo(_LOGO_H) if spotify else None
    if logo is not None:
        logo_x = W - 3 - logo.width
        img.paste(logo, (logo_x, (_HEADER_H - logo.height) // 2), logo)
    else:
        name, icon = ("Spotify", _draw_spotify_icon) if spotify else ("Navidrome", _draw_record_icon)
        size   = 28
        nw, nh = text_size(draw, name, font)
        logo_x = W - 8 - nw - 6 - size
        icon(draw, logo_x, (_HEADER_H - size) // 2, size, _accent(page))
        draw.text((logo_x + size + 6, (_HEADER_H - nh) // 2), name, font=font, fill=text_c)
    playlist = page.get("playlist") or ""
    if playlist:
        text = truncate_to_fit(draw, playlist, font, logo_x - 16)
        draw.text((12, (_HEADER_H - text_size(draw, text, font)[1]) // 2), text, font=font, fill=muted_c)


def _fit_artist(draw, artist: str, max_w: int, layout: dict) -> tuple:
    """Fit the artist line, preferring just the main artist over a cut-off list."""
    font, text = shrink_to_fit(draw, artist, 18, 0.25, max_w, layout)
    if text != artist:
        primary = _primary_artist(artist)
        if primary and primary != artist:
            p_font, p_text = shrink_to_fit(draw, primary, 18, 0.25, max_w, layout)
            if p_text == primary:
                return p_font, p_text
    return font, text


def _draw_track_details(draw, page: dict, art_size: int, color: tuple, layout: dict) -> None:
    """Title, artist and album, centred beside the album art."""
    x     = art_size + 8
    max_w = layout["canvas"]["width"] - x - _EDGE
    track = page.get("track") or ""

    f_artist, artist = _fit_artist(draw, page.get("artist") or "", max_w, layout)
    f_album, album   = shrink_to_fit(draw, page.get("album") or "", getattr(f_artist, "size", 18),
                                     0, max_w, layout)
    line2 = ""
    if track:
        f_track, line1, line2, title_h = _wrap_title(draw, track, max_w, layout)
    else:
        f_track, line1 = get_font(14, layout), ""
        title_h = text_size(draw, "Ag", f_track)[1]
    artist_h = text_size(draw, artist or " ", f_artist)[1]
    album_h  = text_size(draw, album  or " ", f_album)[1]

    titles_h = title_h * 2 + _TITLE_GAP if line2 else title_h
    block_h  = titles_h + _GAP + artist_h + _GAP + album_h
    # Clamped so a tall block never overlaps the header
    y = max(_CONTENT_Y + max(0, (art_size - block_h) // 2), _CONTENT_Y + 2)

    for i, line in enumerate((line1, line2)):
        if line:
            draw.text((x, y + i * (title_h + _TITLE_GAP)), line, font=f_track, fill=color)
    y += titles_h + _GAP
    if artist:
        draw.text((x, y + 5), artist, font=f_artist, fill=color)
    y += artist_h + _GAP
    if album:
        draw.text((x, y + 2), album, font=f_album, fill=color)


def _fmt_ms(ms: int) -> str:
    s = max(0, ms) // 1000
    return f"{s // 60}:{s % 60:02d}"


def _draw_progress(draw, page: dict, W: int, zone_y: int, color: tuple, layout: dict) -> None:
    """Progress bar with elapsed and remaining time; zone_y is the top of its zone."""
    bar_y    = zone_y + 6
    x0, x1   = _EDGE, W - _EDGE
    duration = page.get("duration_ms") or 0
    current  = _interpolate_progress(page.get("track") or "", page.get("progress_ms") or 0, duration)

    draw.line([(x0, bar_y), (x1, bar_y)], fill=_DIM, width=4)
    if duration <= 0:
        return
    fill_x = x0 + int((x1 - x0) * min(current / duration, 1.0))
    if fill_x > x0:
        draw.line([(x0, bar_y), (fill_x, bar_y)], fill=_accent(page), width=4)
    font      = get_font(14, layout)
    remaining = _fmt_ms(duration - current)
    draw.text((x0, bar_y + 8), _fmt_ms(current), font=font, fill=color)
    draw.text((x1 - text_size(draw, remaining, font)[0], bar_y + 8), remaining, font=font, fill=color)


# ── Fast path ─────────────────────────────────────────────────────────────────────

# The last full frame. Only the progress zone changes between ticks, so just that
# strip is redrawn and converted.
_frame_cache: dict = {"key": None, "frame": None, "bg": _DARK, "muted": _DARK}


def clear_frame_cache() -> None:
    _frame_cache["key"] = None


def render_now_playing_fast(page: dict, layout: dict) -> bytes | None:
    """Render as RGB565 bytes from the cached frame, or None if that isn't possible."""
    if not drawing.NUMPY:
        return None
    try:
        W, H    = layout["canvas"]["width"], layout["canvas"]["height"]
        size    = _art_size(H)
        # Whether the art has arrived is part of the key, so the frame is rebuilt
        # when a late download completes.
        key = (*(page.get(k) or "" for k in ("source", "track", "artist", "album", "playlist")),
               page.get("art"), page.get("art") in _art_cache, W, H)
        if _frame_cache["key"] != key:
            art = _cached_art(page.get("art"), size)
            bg  = _album_bg_color(art) if art else _DARK
            _frame_cache.update(key=key, bg=bg, muted=adaptive_text_colors(bg)[1],
                                frame=to_rgb565_array(render_now_playing(page, layout)))
        zone = Image.new("RGB", (W, _BAR_ZONE), _frame_cache["bg"])
        _draw_progress(ImageDraw.Draw(zone), page, W, 0, _frame_cache["muted"], layout)
        frame = _frame_cache["frame"].copy()
        frame[H - _BAR_ZONE:, :] = to_rgb565_array(zone)
        return frame.tobytes()
    except Exception as exc:
        print(f"[render] now playing fast path: {exc}")
        return None
