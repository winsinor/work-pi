"""Standard page: header, lines of text, weather icon, AQI and hourly grid.

Each entry in page["lines"] is drawn by one of the _line_* methods; everything
they share (fonts, positions, background) is worked out once in __init__.
"""
from __future__ import annotations

from typing import NamedTuple

from PIL import Image, ImageDraw

import drawing
import scrolling
from drawing import (
    contrast_safe, fill_gradient, fill_vignette, fit_text, get_font, gradient_at,
    pil_color, text_size, to_rgb565_array, truncate_to_fit, vignette_at, words_that_fit,
)
from weather_icons import draw_weather_icon

if drawing.NUMPY:
    import numpy as np

_RULE = (60, 60, 60)


class ScrollZone(NamedTuple):
    """Where a marquee was drawn, so later frames can redraw only that area."""
    slot: str
    text: str
    x: int
    y: int
    w: int
    h: int


class _Line(NamedTuple):
    index: int
    text: str
    right: str
    color: tuple
    right_color: tuple
    font: object
    pt: int            # requested size, before any shrinking
    height: int
    x: "int | None"    # None = automatic
    y: int             # top


class TextPage:
    def __init__(self, page: dict, layout: dict, preview: bool = False):
        self.page    = page
        self.layout  = layout
        self.preview = preview     # editor previews must not disturb the live marquee
        self.name    = page.get("_name", "")
        self.W       = layout["canvas"]["width"]
        self.H       = layout["canvas"]["height"]
        self.left    = layout["content"]["left_margin"]
        self.right   = self.W - layout["content"]["right_margin"]
        self.lines   = list(page.get("lines") or [])
        self.icon    = page.get("weather_icon")
        self.zones: list[ScrollZone] = []
        self.line_centers: list = [None] * len(self.lines)

        header_h      = layout["header"]["height"]
        grid_h        = layout["grid"]["height"] if page.get("hourly_grid") else 0
        self.top      = header_h + (1 if header_h > 0 else 0)
        self.bottom   = self.H - layout["footer"]["height"] - grid_h   # top of the grid, if any

        self.img  = Image.new("RGB", (self.W, self.H), (0, 0, 0))
        self.draw = ImageDraw.Draw(self.img)

    def render(self) -> "Image.Image":
        self._draw_background()
        self._draw_header_footer()
        self._draw_lines()
        if self.page.get("aqi_overlay"):
            _draw_aqi(self.draw, self.page["aqi_overlay"], self.layout)
        if self.page.get("hourly_grid"):
            _draw_hourly_grid(self.img, self.draw, self.page["hourly_grid"], self.bottom,
                              self.layout, self.page.get("bg"))
        if self.page.get("stale"):
            self.draw.rectangle([0, 0, self.W - 1, self.H - 1], outline=(140, 90, 0), width=2)
        return self.img

    # ── Background ────────────────────────────────────────────────────────────

    def _draw_background(self) -> None:
        """bg = vertical [top, bottom] sky gradient; bg_vignette = [edge, centre] status glow."""
        gradient, vignette = self.page.get("bg"), self.page.get("bg_vignette")
        try:
            if vignette:
                fill_vignette(self.img, tuple(vignette[0]), tuple(vignette[1]))
            elif gradient:
                fill_gradient(self.img, tuple(gradient[0]), tuple(gradient[1]))
        except Exception as exc:
            print(f"[render] background: {exc}")

    def _background_at(self, y: int) -> "tuple | None":
        """Background colour beneath a (horizontally-centered) line at row y."""
        gradient, vignette = self.page.get("bg"), self.page.get("bg_vignette")
        if vignette:
            return vignette_at(tuple(vignette[0]), tuple(vignette[1]), self.W // 2, y, self.W, self.H)
        if gradient:
            return gradient_at(gradient, y, self.H)
        return None

    def _draw_header_footer(self) -> None:
        header, footer_h = self.layout["header"], self.layout["footer"]["height"]
        W, H, draw = self.W, self.H, self.draw
        if header["height"] > 0:
            hh = header["height"]
            draw.rectangle([0, 0, W, hh], fill=tuple(header["bg"]))
            title  = self.page.get("title", "")
            font   = get_font(20, self.layout)
            tw, th = text_size(draw, title, font)
            draw.text(((W - tw) // 2, (hh - th) // 2), title,
                      font=font, fill=pil_color(header["title_color"]))
            draw.line([(0, hh), (W, hh)], fill=_RULE, width=1)
        if footer_h > 0:
            draw.rectangle([0, H - footer_h, W, H], fill=(0, 0, 30))
            draw.line([(0, H - footer_h), (W, H - footer_h)], fill=_RULE, width=1)

    # ── Lines ─────────────────────────────────────────────────────────────────

    def _positions(self) -> list[dict]:
        """The layout's saved position for each line; {} means fully automatic."""
        saved = self.layout.get("line_positions", {}).get(self.name, [])
        if self.page.get("notice"):   # error/loading text has nothing to do with the usual lines
            saved = []
        saved = [(p if isinstance(p, dict) else {}) for p in saved]   # guard null entries
        return (saved + [{}] * len(self.lines))[:len(self.lines)]

    def _draw_lines(self) -> None:
        positions = self._positions()
        fonts, heights = [], []
        for line, pos in zip(self.lines, positions):
            pt = _point_size(pos)
            font = get_font(pt, self.layout)
            fonts.append(font)
            heights.append(max(text_size(self.draw, line.get("text", "") or " ", font)[1], pt // 2))

        # Lines without a saved y share the free space evenly
        auto = [h for h, pos in zip(heights, positions)
                if pos.get("y") is None and pos.get("visible", True)]
        gap = self.layout["content"]["line_gap_min"]
        if auto:
            gap = max(gap, (self.bottom - self.top - sum(auto)) // (len(auto) + 1))
        auto_y = self.top + gap

        for i, (line, pos) in enumerate(zip(self.lines, positions)):
            if not pos.get("visible", True):
                continue
            pt = _point_size(pos)
            if pos.get("y") is None:
                y = auto_y
                auto_y += heights[i] + gap
            else:
                y = int(pos["y"]) - pt // 2
            # Recorded for the layout editor: saving this as the line's `y`
            # reproduces the same position, automatic or not.
            self.line_centers[i] = y + pt // 2

            color       = pil_color(line.get("color", "white"))
            right_color = pil_color(line.get("rightColor") or line.get("color", "white"))
            behind      = self._background_at(y + pt // 2)
            if behind:
                # WCAG: large text (≥19px bold) needs 3:1 contrast, smaller 4.5:1
                ratio       = 3.0 if pt >= 19 else 4.5
                color       = contrast_safe(color, behind, ratio)
                right_color = contrast_safe(right_color, behind, ratio)

            self._draw_line(line, _Line(
                index=i, text=line.get("text", ""), right=line.get("right", ""),
                color=color, right_color=right_color, font=fonts[i], pt=pt, height=heights[i],
                x=int(pos["x"]) if pos.get("x") is not None else None, y=y))

    def _draw_line(self, line: dict, ln: _Line) -> None:
        if ln.index == 0 and self.icon:
            self._line_beside_icon(ln)
        elif ln.right:
            self._line_with_right_text(ln)
        elif line.get("wrap"):
            self._line_wrapped_centered(ln)
        elif line.get("wrap_left"):
            self._line_wrapped_left(ln)
        elif line.get("left_align"):
            x = ln.x if ln.x is not None else self.left
            self._text(ln, x, self.right - x)
        else:
            self._line_centered(ln)

    def _text(self, ln: _Line, x: int, max_w: int) -> object:
        """Draw at a fixed left edge, shrinking or truncating to max_w. Returns the font used."""
        font, text, _ = fit_text(self.draw, ln.text, ln.font, ln.pt, max_w, self.layout)
        self.draw.text((x, ln.y), text, font=font, fill=ln.color)
        return font

    def _width_around(self, cx: int) -> int:
        """Widest text that can be centred on cx without passing the right margin."""
        return min(self.right - self.left, max(1, 2 * (self.right - cx)))

    def _line_centered(self, ln: _Line) -> None:
        cx = ln.x if ln.x is not None else self.W // 2
        font, text, w = fit_text(self.draw, ln.text, ln.font, ln.pt, self._width_around(cx), self.layout)
        x = max(self.left, min(self.right - w, cx - w // 2))
        self.draw.text((x, ln.y), text, font=font, fill=ln.color)

    def _line_with_right_text(self, ln: _Line) -> None:
        cx = ln.x if ln.x is not None else self.left
        font, text, w = fit_text(self.draw, ln.text, ln.font, ln.pt, self._width_around(cx), self.layout)
        x = self.left
        if ln.x is not None:
            x = max(self.left, min(self.right - w, ln.x - w // 2))
        self.draw.text((x, ln.y), text, font=font, fill=ln.color)
        right_w = text_size(self.draw, ln.right, font)[0]
        self.draw.text((self.right - right_w, ln.y), ln.right, font=font, fill=ln.right_color)

    def _line_beside_icon(self, ln: _Line) -> None:
        """The headline temperature, next to the weather icon."""
        cfg    = self.layout["icon"]
        radius = int(cfg.get("radius") or 0)
        icon_x = int(cfg["x"]) if cfg.get("x") is not None else self.left + radius
        icon_y = int(cfg["y"]) if cfg.get("y") is not None else self.top + (self.bottom - self.top) // 2
        draw_weather_icon(self.img, self.draw, self.icon, icon_x, icon_y, radius)

        beside = self.left + radius * 2 + int(cfg.get("gap") or 0)
        cx     = ln.x if ln.x is not None else beside + text_size(self.draw, ln.text, ln.font)[0] // 2
        max_w  = self._width_around(cx)
        aqi    = self.page.get("aqi_overlay")
        if aqi and cx < _aqi_center(self.layout):
            # Three-digit temperatures would otherwise run into the AQI value
            aqi_font = get_font(self.layout["aqi"]["value_size"], self.layout)
            aqi_w    = text_size(self.draw, str(aqi.get("value", "")), aqi_font)[0]
            max_w    = min(max_w, max(1, _aqi_center(self.layout) - aqi_w // 2 - 6 - self.left))
        font, text, w = fit_text(self.draw, ln.text, ln.font, ln.pt, max_w, self.layout)
        x = beside
        if ln.x is not None:
            limit = self.left + max_w if aqi else self.right
            x = max(self.left, min(limit - w, ln.x - w // 2))
        self.draw.text((x, ln.y), text, font=font, fill=ln.color)

    def _line_wrapped_left(self, ln: _Line) -> None:
        """Up to two left-aligned lines; the second is truncated."""
        x     = ln.x if ln.x is not None else self.left
        max_w = self.right - x
        w, h  = text_size(self.draw, ln.text, ln.font)
        if w <= max_w:
            rows = [ln.text]
        else:
            words = ln.text.split()
            count = words_that_fit(self.draw, words, ln.font, max_w)
            rows  = [" ".join(words[:count]), " ".join(words[count:])] if count else (words or [ln.text])[:1]
            rows  = [truncate_to_fit(self.draw, row, ln.font, max_w) for row in rows if row]
        for i, row in enumerate(rows):
            self.draw.text((x, ln.y + i * (h + 2)), row, font=ln.font, fill=ln.color)

    def _line_wrapped_centered(self, ln: _Line) -> None:
        """One centred line shrunk by up to 20%, else two lines, else a marquee."""
        draw, max_w = self.draw, self.right - self.left
        for percent in range(100, 79, -5):
            font = get_font(max(6, round(ln.pt * percent / 100)), self.layout)
            w, h = text_size(draw, ln.text, font)
            if w <= max_w:
                break

        slot = f"{self.name}_{ln.index}"
        if self.preview:
            slot = f"preview:{slot}"
        cx = ln.x if ln.x is not None else self.W // 2

        if w <= max_w:
            scrolling.stop_scroll(slot)
            draw.text((cx - w // 2, ln.y), ln.text, font=font, fill=ln.color)
            return

        words = ln.text.split()
        count = words_that_fit(draw, words, font, max_w)
        rows  = [" ".join(words[:count]), " ".join(words[count:])]
        if not count or text_size(draw, rows[1], font)[0] > max_w:
            self._marquee(ln, slot, font, cx, max_w)
            return

        scrolling.stop_scroll(slot)
        rows = [row for row in rows if row]
        y    = ln.y + ln.height // 2 - (h * len(rows) + 2 * (len(rows) - 1)) // 2
        for row in rows:
            draw.text((cx - text_size(draw, row, font)[0] // 2, y), row, font=font, fill=ln.color)
            y += h + 2

    def _marquee(self, ln: _Line, slot: str, font, cx: int, max_w: int) -> None:
        """Scroll text sideways. The strip holds two copies, so it wraps without a seam."""
        w, h      = text_size(self.draw, ln.text, font)
        offset, _ = scrolling.tick_scroll(slot, ln.text, w, max_w)
        x, y      = cx - max_w // 2, ln.y + ln.height // 2 - h // 2
        period    = w + scrolling.SCROLL_GAP
        strip     = scrolling.strips.get(slot)
        if strip is None or strip["key"] != ln.text or strip["color"] != ln.color:
            image = Image.new("RGB", (period + w, h + 2), (0, 0, 0))
            d = ImageDraw.Draw(image)
            d.text((0, 0),      ln.text, font=font, fill=ln.color)
            d.text((period, 0), ln.text, font=font, fill=ln.color)
            strip = scrolling.strips[slot] = {
                "key": ln.text, "color": ln.color, "image": image,
                "arr": to_rgb565_array(image) if drawing.NUMPY else None,
                "title_w": w, "max_w": max_w,
            }
        # The text is recorded too, so a cached frame can tell when another
        # thread has since replaced this slot's strip.
        self.zones.append(ScrollZone(slot, ln.text, x, y, max_w, h + 2))
        image = strip["image"]
        shown = min(max_w, image.width - offset)
        self.img.paste(image.crop((offset, 0, offset + shown, h + 2)), (x, y))
        if shown < max_w:
            self.img.paste(image.crop((0, 0, max_w - shown, h + 2)), (x + shown, y))


def _point_size(pos: dict) -> int:
    return max(6, int(pos.get("h") or 14))


# ── AQI and hourly grid ───────────────────────────────────────────────────────────

def _aqi_center(layout: dict) -> int:
    cx = layout["aqi"].get("cx")   # None when set to "auto" in the editor
    return int(cx) if cx is not None else layout["canvas"]["width"] // 2


def _draw_aqi(draw, aqi: dict, layout: dict) -> None:
    cx    = _aqi_center(layout)
    y     = int(layout["aqi"].get("y") or 2)
    value = str(aqi.get("value", ""))
    label_f = get_font(layout["aqi"]["label_size"], layout)
    value_f = get_font(layout["aqi"]["value_size"], layout)
    lw, lh  = text_size(draw, "AQI", label_f)
    vw, _   = text_size(draw, value, value_f)
    draw.text((cx - lw // 2, y), "AQI", font=label_f, fill=(255, 255, 255))
    draw.text((cx - vw // 2, y + lh + 2), value, font=value_f, fill=pil_color(aqi.get("color", "green")))


def _fill_grid_background(img, draw, top: int, sky) -> None:
    """Continue the sky gradient, darkened and fading to black, behind the grid."""
    W, H = img.size
    if not sky:
        draw.rectangle([0, top, W, H], fill=(0, 0, 0))
        return
    start = tuple(int(c * 0.40) for c in gradient_at(sky, top, H))
    rows  = H - top
    if drawing.NUMPY:
        fade  = np.linspace(0.0, 1.0, rows, dtype=np.float32).reshape(rows, 1)
        shade = (np.array(start, np.float32) * (1 - fade)).clip(0, 255).astype(np.uint8)
        img.paste(Image.fromarray(np.repeat(shade[:, np.newaxis, :], W, axis=1), "RGB"), (0, top))
        return
    for y in range(top, H):
        fade = (y - top) / max(1, rows - 1)
        draw.line([(0, y), (W, y)], fill=tuple(int(c * (1 - fade)) for c in start))


def _draw_hourly_grid(img, draw, items: list, top: int, layout: dict, sky) -> None:
    W, H = layout["canvas"]["width"], layout["canvas"]["height"]
    grid = layout["grid"]
    cols = min(grid["columns"], len(items))
    if cols == 0:
        return
    separator = (50, 50, 50)
    _fill_grid_background(img, draw, top, sky)
    draw.line([(0, top), (W, top)], fill=separator, width=1)

    # (item key, font, sample text for the row height, colour)
    rows = [("label", get_font(grid["label_size"], layout), "12AM",    (200, 200, 200)),
            ("temp",  get_font(grid["temp_size"],  layout), "72\xb0", (255, 255, 255)),
            ("rain",  get_font(grid["rain_size"],  layout), "99%",     None)]
    heights = [text_size(draw, sample, font)[1] for _, font, sample, _ in rows]
    gap     = 4
    first_y = top + max(4, (H - top - sum(heights) - 2 * gap) // 2)
    row_ys  = [first_y - 2,                       # times sit 2px above the centred block
               first_y + heights[0] + gap,
               first_y + heights[0] + heights[1] + 2 * gap]

    col_w = W // cols
    for i, item in enumerate(items[:cols]):
        x = i * col_w
        if i > 0:
            draw.line([(x, top + 4), (x, H - 4)], fill=separator, width=1)
        cx = x + col_w // 2
        for (key, font, _, color), y in zip(rows, row_ys):
            text = item.get(key, "")
            draw.text((cx - text_size(draw, text, font)[0] // 2, y), text, font=font,
                      fill=color or pil_color(item.get("rain_color", "white")))
