"""Page layout: work_layout.json merged over defaults and scaled to the display."""
from __future__ import annotations

import copy
import json
import os
import threading

LAYOUT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "work_layout.json")

_lock = threading.RLock()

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

_cache: dict = {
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
    with _lock:   # the web server can invalidate the cache at any moment
        return _load_layout_locked(font_path, display_w, display_h)


def _load_layout_locked(font_path: str | None, display_w: int | None,
                        display_h: int | None) -> dict:
    try:
        mtime = os.path.getmtime(LAYOUT_FILE)
    except OSError:
        mtime = 0.0

    if _cache["raw"] is None or mtime != _cache["mtime"]:
        try:
            with open(LAYOUT_FILE) as f:
                overrides = json.load(f)
            merged = apply_layout_overrides(overrides)
            _cache["raw"]   = merged
            _cache["mtime"] = mtime
        except Exception as exc:
            print(f"[layout] load failed: {exc}")
            _cache["raw"]   = copy.deepcopy(LAYOUT_DEFAULTS)
            _cache["mtime"] = mtime
        _cache["scaled"]     = None  # invalidate on raw reload
        _cache["scaled_key"] = None

    scaled_key = (display_w, display_h, font_path)
    if _cache["scaled"] is None or _cache["scaled_key"] != scaled_key:
        layout = copy.deepcopy(_cache["raw"])  # deep-copy once for scaling/mutation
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
        _cache["scaled"]     = layout
        _cache["scaled_key"] = scaled_key

    return _cache["scaled"]  # shared reference; do not mutate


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
    return _cache.get("raw") or LAYOUT_DEFAULTS


def invalidate_cache() -> None:
    with _lock:
        _cache["raw"]        = None
        _cache["mtime"]      = 0.0
        _cache["scaled"]     = None
        _cache["scaled_key"] = None
