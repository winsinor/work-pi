"""Marquee state for titles too long to fit, one slot per scrolling line."""
from __future__ import annotations

import time

SCROLL_GAP = 40  # px gap between end of text and start of repeat

# Rendered text strips: slot → {key, color, image, arr, title_w, max_w}
strips: dict[str, dict] = {}

states: dict[str, dict] = {}
_SCROLL_SPEED   = 30.0  # pixels per second
_SCROLL_PAUSE_S = 1.5   # seconds to hold before starting to scroll


def _new_slot() -> dict:
    return {"key": "", "offset": 0.0, "needs_scroll": False,
            "entered_at": 0.0, "last_tick": 0.0, "cycles": 0}


def tick_scroll(slot: str, key: str, title_w: int, text_w: int) -> tuple:
    """Advance scroll offset for a named slot. Returns (pixel_offset, needs_scroll)."""
    now   = time.time()
    needs = title_w > text_w
    state = states.setdefault(slot, _new_slot())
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
    gap   = SCROLL_GAP
    total = title_w + gap
    raw   = state["offset"] + dt * _SCROLL_SPEED
    if raw >= total:
        state["cycles"] += 1
    state["offset"] = raw % total
    return int(state["offset"]), True


def stop_scroll(slot: str) -> None:
    """Forget scrolling for a line whose current text fits."""
    if slot in states:
        states[slot] = _new_slot()


def calendar_needs_scroll() -> bool:
    return bool(states.get("calendar_0", {}).get("needs_scroll"))


def calendar_scroll_complete() -> bool:
    s = states.get("calendar_0", {})
    return not s.get("needs_scroll") or s.get("cycles", 0) >= 1
