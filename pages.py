"""Page builders — assemble page dicts for the renderer."""
from __future__ import annotations

import math
import socket
from datetime import datetime, timedelta

from data import (
    DataStore,
    WMO_DESC, WMO_ICONS,
    get_weather, get_aqi, get_commute,
    get_ics_events, get_work_state, get_spotify,
    in_commute_window, later_today_desc, wind_cardinal,
    local_now,
)
from page_layout import get_raw_layout


# ── Individual page builders ─────────────────────────────────────────────────

def build_clock_page(tz: str | None = None) -> dict:
    now = local_now({"location": {"timezone": tz}})
    return {
        "_name": "clock",
        "title": "Clock",
        "lines": [
            {"text": now.strftime("%-I:%M %p"), "size": 3, "color": "white"},
            {"text": now.strftime("%A"),         "size": 2, "color": "cyan"},
            {"text": now.strftime("%b %-d, %Y"), "size": 2, "color": "white"},
        ],
    }


def _cfg_err(name: str, lines: list[dict]) -> dict:
    """Return a minimal error page for a feature that isn't configured."""
    # "notice" → automatic positions, not the ones saved for the page's normal lines
    return {"_name": name, "title": name.title(), "lines": lines, "notice": True}


def _waiting_page(name: str, what: str, error: str | None, hint: str) -> dict:
    """Page for a source with no data yet: still loading, or failing.

    Never let a failure look like an empty result ("no events today").
    """
    if error is None:
        return _cfg_err(name, [{"text": f"Loading {what}...", "size": 2, "color": "darkgrey"}])
    return _cfg_err(name, [
        {"text": f"{what.title()} unavailable", "size": 2, "color": "red"},
        {"text": hint, "size": 1, "color": "darkgrey"},
    ])


def _deg(value) -> str:
    """Whole degrees; "--" when missing. round() also avoids printing "-0"."""
    return "--" if value is None else str(round(value))


def build_weather_page(store: DataStore) -> dict:
    loc = store.cfg.get("location") or {}
    if not loc.get("lat") or not loc.get("lon"):
        return _cfg_err("forecast", [
            {"text": "Location not set", "size": 2, "color": "red"},
            {"text": "Add your location", "size": 1, "color": "darkgrey"},
            {"text": "in setup", "size": 1, "color": "darkgrey"},
        ])

    weather = get_weather(store)
    if not weather:
        return _waiting_page("forecast", "weather", store.weather.error,
                             "Check network connection")
    aqi     = get_aqi(store)
    lines: list[dict] = []

    cur    = weather.get("current", {})
    daily  = weather.get("daily", {})
    hourly = weather.get("hourly", {})
    now    = local_now(store.cfg)

    # Open-Meteo returns null for values it can't provide — guard every field
    temp    = cur.get("temperature_2m")
    wmo     = cur.get("weather_code")
    cur_hum = cur.get("relative_humidity_2m") or 0
    cur_ws  = cur.get("wind_speed_10m") or 0
    cur_wd  = cur.get("wind_direction_10m") or 0
    hi   = (daily.get("temperature_2m_max") or [None])[0]
    lo   = (daily.get("temperature_2m_min") or [None])[0]

    htimes    = hourly.get("time", [])
    htemps    = hourly.get("temperature_2m", [])
    hprec     = hourly.get("precipitation_probability", [])
    now_hour  = now.replace(minute=0, second=0, microsecond=0)
    time_idx  = {t: i for i, t in enumerate(htimes)}

    pop = 0
    for h in range(4):
        i = time_idx.get((now_hour + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M"))
        if i is not None and i < len(hprec):
            pop = max(pop, int(hprec[i] or 0))

    # Positions in the layout are by line index, so every line is always present —
    # skipping one would shift all the lines after it.
    lines.append({"text": f"{_deg(temp)}°F", "size": 3, "color": "white"})
    lines.append({"text": WMO_DESC.get(wmo, ""), "size": 1, "color": "white", "left_align": True})
    lines.append({"text": f"Hi {_deg(hi)}°  Lo {_deg(lo)}°", "size": 1, "color": "cyan", "left_align": True})
    rain_color = "cyan" if pop >= 60 else ("yellow" if pop >= 40 else "white")
    lines.append({"text": f"{pop}% chance of rain", "size": 1, "color": rain_color, "left_align": True})
    lines.append({"text": f"Hum: {cur_hum:.0f}%", "size": 0, "color": "cyan", "left_align": True})
    lines.append({"text": f"{cur_ws:.0f}mph {wind_cardinal(cur_wd)}", "size": 0, "color": "white", "left_align": True})

    later = later_today_desc(hourly, now)
    if later:
        lines.append({"text": later, "size": 0, "color": "white", "left_align": True})

    aqi_overlay = None
    if aqi.get("aqi") is not None:
        aqi_val   = aqi["aqi"]
        aqi_color = "green" if aqi_val <= 50 else ("yellow" if aqi_val <= 100 else "red")
        aqi_overlay = {"value": aqi_val, "color": aqi_color}

    first_hour = now.replace(minute=0, second=0, microsecond=0)
    if now.minute > 0:
        first_hour += timedelta(hours=1)
    grid = []
    for step in range(5):
        target = first_hour + timedelta(hours=step * 2)
        idx = time_idx.get(target.strftime("%Y-%m-%dT%H:%M"))
        if idx is None:
            continue
        tp = htemps[idx] if idx < len(htemps) else None
        pp = int(hprec[idx] or 0) if idx < len(hprec) else 0
        label = target.strftime("%-I%p").lower()
        rain_color = ("cyan"   if pp >= 60 else
                      "yellow" if pp >= 40 else
                      "white"  if pp >= 20 else "darkgrey")
        grid.append({"label": label, "temp": f"{_deg(tp)}°",
                     "rain": f"{pp}%", "rain_color": rain_color})

    page = {
        "_name": "forecast",
        "title": "Forecast",
        "lines": lines,
        "hourly_grid": grid,
        "weather_icon": WMO_ICONS.get(wmo, "cloud"),
    }
    if aqi_overlay:
        page["aqi_overlay"] = aqi_overlay
    if store.weather.stale():
        page["stale"] = True
    return page


def build_commute_page(store: DataStore) -> dict | None:
    cfg = store.cfg
    tomtom = ((cfg.get("api_keys") or {}).get("tomtom") or "").strip()
    home   = ((cfg.get("addresses") or {}).get("home") or "").strip()
    work   = ((cfg.get("addresses") or {}).get("work") or "").strip()
    if not tomtom or not home or not work:
        if not in_commute_window(cfg):
            return None
        missing = []
        if not tomtom:
            missing.append("TomTom key")
        if not home or not work:
            missing.append("addresses")
        return _cfg_err("commute", [
            {"text": "Commute not configured", "size": 1, "color": "red"},
            {"text": ", ".join(missing) + " missing", "size": 1, "color": "darkgrey"},
            {"text": "Open setup to fix", "size": 0, "color": "darkgrey"},
        ])

    if not in_commute_window(cfg):
        return None
    data  = get_commute(store)
    if not data:
        return None
    lines: list[dict] = []
    for route in data.get("routes", []):
        duration = route.get("duration_text", "??")
        delay    = route.get("traffic_delay_seconds", 0)
        via      = route.get("via_text", "")
        label    = route.get("label", "")
        color    = "red" if delay >= 600 else ("yellow" if delay >= 120 else "green")
        lines.append({"text": label,    "size": 1, "color": "white"})
        lines.append({"text": duration, "size": 2, "color": color})
        dc = "red" if delay >= 600 else "yellow"
        # Always three lines per route — layout positions are by index.
        if delay >= 120:
            delay_str = f"+{round(delay / 60)} min"
            if route.get("cause"):
                delay_str += f" ({route['cause']})"
            lines.append({"text": delay_str, "size": 0, "color": dc})
        else:
            lines.append({"text": via, "size": 0, "color": "darkgrey"})
    if not lines:
        return None
    page = {"_name": "commute", "title": "Commute Home", "lines": lines}
    if store.commute.stale():
        page["stale"] = True
    if _bg_enabled(cfg):
        # Green when clear → amber → red as the worst route's traffic delay
        # climbs (heavy ≈ 10 min added).
        worst = max((r.get("traffic_delay_seconds", 0) for r in data.get("routes", [])),
                    default=0)
        page["bg_vignette"] = _ramp((_GO_VIG, _WARM_VIG, _HOT_VIG), worst / 600)
    return page


# Once started, meetings at least this long (focus blocks, conferences) are
# background: shown when nothing else is on, but never hiding a normal meeting.
_BACKGROUND_EVENT_S = 4 * 3600


def _event_time_text(ev: dict, now: datetime) -> str:
    start, end = ev["start"], ev["end"]
    if ev.get("all_day"):
        last_day = (end - timedelta(days=1)).date()   # end is exclusive
        if start <= now and last_day > now.date():
            return f"Through {last_day.strftime('%a %b %-d')}"
        return "All day"
    if end.date() != start.date() and end - start >= timedelta(hours=24):
        return f"{start.strftime('%a %-I:%M %p')} - {end.strftime('%a %-I:%M %p')}"
    return f"{start.strftime('%-I:%M')} - {end.strftime('%-I:%M %p')}"


def _pick_events(events: list[dict], now: datetime) -> tuple[dict | None, dict | None]:
    """Choose (main event, following event) for the calendar page.

    A meeting in progress stays until it ends; if several overlap, the one that
    started last wins. All-day events, and very long ones once they have started,
    only show when there is no ordinary meeting left today.
    """
    foreground, background = [], []
    for ev in events:
        start, end = ev["start"], ev["end"]
        soon = (start - now).total_seconds() <= 3600   # catches just-after-midnight meetings
        if end <= now and start < now or not (start.date() <= now.date() or soon):
            continue
        is_bg = ev.get("all_day") or (
            start <= now and (end - start).total_seconds() >= _BACKGROUND_EVENT_S)
        (background if is_bg else foreground).append(ev)

    for group in (foreground, background):
        ongoing = [e for e in group if e["start"] <= now]
        future  = [e for e in group if e["start"] > now]
        queue   = sorted(ongoing, key=lambda e: e["start"], reverse=True)[:1] + future
        if queue:
            return queue[0], (queue[1] if len(queue) > 1 else None)
    return None, None


def build_calendar_page(store: DataStore) -> dict | None:
    ics_url = ((store.cfg.get("calendar") or {}).get("ics_url") or "").strip()
    if not ics_url:
        return _cfg_err("calendar_empty", [
            {"text": "No calendar URL", "size": 2, "color": "red"},
            {"text": "Add .ics URL in setup", "size": 1, "color": "darkgrey"},
        ])
    if store.calendar.get() is None:
        return _waiting_page("calendar_empty", "calendar", store.calendar.error,
                             store.calendar.error or "")

    now    = local_now(store.cfg)
    events = [{**ev, "start": datetime.fromisoformat(ev["start_iso"]),
               "end": datetime.fromisoformat(ev["end_iso"])} for ev in get_ics_events(store)]
    nxt, following = _pick_events(events, now)

    if nxt is None:
        lines: list[dict] = [
            {"text": "No upcoming", "size": 1, "color": "white"},
            {"text": "events today", "size": 1, "color": "white"},
        ]
        # Next 1-2 events from any future day (up to 7 days out)
        future = [ev for ev in events if ev["start"] > now]
        for label, ev in zip(("Next", "Then"), future):
            lines.append({"text": f"{label}: {ev['title']}", "color": "white"})
            lines.append({"text": f"{ev['start'].strftime('%a.')} {_event_time_text(ev, now)}",
                          "size": 1, "color": "white"})
        page = {"_name": "calendar_empty", "title": "Calendar", "lines": lines}
        if store.calendar.stale():
            page["stale"] = True
        return page

    # Round up so the countdown agrees with the clock page: at 9:55:10 a
    # 10:00 meeting is "in 5 min", and "Now" appears exactly at 10:00.
    mins = max(0, math.ceil((nxt["start"] - now).total_seconds() / 60))
    if mins == 0:
        countdown, cc = "Now", "cyan"
    elif mins < 10:
        countdown, cc = f"in {mins} min", "red"
    elif mins < 60:
        countdown, cc = f"in {mins} min", "yellow"
    else:
        h, m = divmod(mins, 60)
        countdown, cc = (f"in {h}h {m}m" if m else f"in {h}h"), "green"

    page = {"_name": "calendar", "title": "Calendar", "lines": [
        {"text": nxt["title"], "color": "white", "wrap": True},
        {"text": countdown, "size": 3, "color": cc},
        {"text": _event_time_text(nxt, now), "size": 1, "color": "white"},
        {"text": nxt.get("location", ""), "size": 0, "color": "white"},
        {"text": f"Then: {following['title']}" if following else "nothing after this event",
         "color": "white"},
    ]}
    if store.calendar.stale():
        page["stale"] = True
    if _bg_enabled(store.cfg):
        # Calm ≥90 min out, warming to amber then red as the next event nears.
        # An all-day event isn't urgent, so it stays calm.
        urgency = 0.0 if nxt.get("all_day") else (90 - mins) / 90
        page["bg_vignette"] = _ramp((_CALM_VIG, _WARM_VIG, _HOT_VIG), urgency)
    return page


def build_setup_page(ip: str, port: int) -> dict:
    no_network = ip.startswith("127.")
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = None

    if no_network:
        lines = [
            {"text": "WiFi not connected", "size": 1, "color": "red"},
            {"text": "SSH in and open:", "size": 0, "color": "darkgrey"},
        ]
        if hostname:
            lines.append({"text": f"http://{hostname}.local:{port}", "size": 1, "color": "white"})
        lines.append({"text": "to configure this display", "size": 0, "color": "darkgrey"})
    else:
        lines = [
            {"text": "Open in browser:", "size": 1, "color": "cyan"},
            {"text": f"http://{ip}:{port}", "size": 1, "color": "white"},
            {"text": "to configure this display", "size": 0, "color": "darkgrey"},
        ]
        if hostname:
            lines.append({"text": f"or {hostname}.local:{port}", "size": 0, "color": "darkgrey"})

    return {
        "_name": "setup",
        "title": "Setup Required",
        "lines": lines,
    }


def build_loading_page() -> dict:
    return {
        "_name": "loading",
        "title": "Loading",
        "lines": [
            {"text": "Fetching data...", "size": 1, "color": "darkgrey"},
        ],
    }


def build_error_page(msg: str) -> dict:
    return {
        "_name": "error",
        "title": "Error",
        "lines": [
            {"text": msg, "size": 1, "color": "red", "wrap": True},
        ],
    }


def build_sleep_page() -> dict:
    return {
        "_name": "sleep",
        "title": "",
        "lines": [{"text": "zzz", "size": 3, "color": "darkgrey"}],
    }


def build_deploy_page() -> dict:
    return {
        "_name": "loading",
        "title": "Deploying",
        "lines": [
            {"text": "Deploying…", "size": 2, "color": "white"},
            {"text": "Service will restart", "size": 1, "color": "cyan"},
        ],
    }


def build_shutdown_page() -> dict:
    return {
        "_name": "shutdown",
        "title": "Shutting Down",
        "lines": [
            {"text": "Shutting down...", "size": 2, "color": "white"},
            {"text": "Unplug once the green light", "size": 1, "color": "white"},
            {"text": "has stopped blinking", "size": 1, "color": "white"},
        ],
    }


def build_deploy_failed_page() -> dict:
    return {
        "_name": "loading",
        "title": "Deploy failed",
        "lines": [
            {"text": "Deploy failed", "size": 2, "color": "red"},
            {"text": "See: journalctl -u work-dashboard", "size": 1, "color": "white"},
        ],
    }


# ── Weather-reactive background gradient ─────────────────────────────────────

def _scale(c: tuple, f: float) -> tuple:
    return tuple(max(0, min(255, int(v * f))) for v in c)


def _blend(a: tuple, b: tuple, t: float) -> tuple:
    return tuple(max(0, min(255, int(a[i] * (1 - t) + b[i] * t))) for i in range(3))


def _sun_phase(daily: dict, now: datetime) -> str:
    """'day' | 'night' | 'dawn' | 'dusk' from today's sunrise/sunset times."""
    try:
        sr = datetime.fromisoformat(daily["sunrise"][0])
        ss = datetime.fromisoformat(daily["sunset"][0])
    except Exception:
        return "day" if 7 <= now.hour < 19 else "night"
    tw = 50 * 60  # twilight half-window, seconds
    if abs((now - sr).total_seconds()) <= tw:
        return "dawn"
    if abs((now - ss).total_seconds()) <= tw:
        return "dusk"
    return "day" if sr < now < ss else "night"


def _sky_gradient(cur: dict, daily: dict, now: datetime) -> tuple:
    """Vertical (top, bottom) RGB background reflecting sky condition + time.

    Deliberately kept dark so the bright page text stays readable on a 320×240
    TFT — it evokes the sky rather than reproducing a bright daytime blue.
    """
    code   = int(cur.get("weather_code") or 0)
    precip = int(cur.get("precipitation_probability") or 0)
    # Daytime base: saturated blue when clear → greyer as clouds/rain increase
    if   code in (0, 1):       base = ((18, 44, 92), (44, 92, 158))  # clear
    elif code == 2:            base = ((26, 46, 80), (52, 86, 134))  # partly cloudy
    elif code in (3, 45, 48):  base = ((78, 90, 110), (123, 137, 158))  # overcast / fog
    else:                      base = ((54, 64, 78), (70, 89, 117))   # precipitation
    if precip >= 55 and code not in (0, 1):
        base = ((30, 36, 46), (50, 58, 70))                          # likely rain → grey

    phase = _sun_phase(daily, now)
    if phase == "night":
        return (_scale(base[0], 0.32), _scale(base[1], 0.38))
    if phase == "dawn":
        warm = (120, 78, 70)
        return (_blend(_scale(base[0], 0.55), warm, 0.30),
                _blend(_scale(base[1], 0.70), warm, 0.45))
    if phase == "dusk":
        warm = (140, 70, 44)
        return (_blend(_scale(base[0], 0.55), warm, 0.32),
                _blend(_scale(base[1], 0.70), warm, 0.50))
    return base  # day


# Reactive vignette palettes for calendar urgency + commute traffic. Each stop is
# an (edge, center) pair: a saturated status colour glows in a thin band around
# the display border and fades to a black center, so the middle of the screen
# stays black and the (often coloured) page text there is fully legible.
# Hue carries the signal — teal/green (calm) → amber → red (urgent).
_CALM_VIG = ((26,  92, 110), (0, 0, 0))   # teal  — relaxed (calendar)
_GO_VIG   = ((26, 120,  60), (0, 0, 0))   # green — clear roads (commute)
_WARM_VIG = ((150, 100,  24), (0, 0, 0))  # amber — heads up
_HOT_VIG  = ((165,  44,  32), (0, 0, 0))  # red   — urgent


def _ramp(stops: tuple, t: float) -> tuple:
    """Blend a 3-stop (calm, mid, hot) palette by t in [0, 1].

    Each stop is an (edge, center) pair; edge and center blend independently so
    the result is itself an (edge, center) vignette pair.
    """
    t = max(0.0, min(1.0, t))
    if t <= 0.5:
        f, a, b = t * 2, stops[0], stops[1]
    else:
        f, a, b = (t - 0.5) * 2, stops[1], stops[2]
    return (_blend(a[0], b[0], f), _blend(a[1], b[1], f))


def _bg_enabled(cfg: dict) -> bool:
    return bool((cfg.get("display") or {}).get("weather_bg", True))


def _display_bg(store: DataStore):
    """Shared background gradient for every page this cycle, or None if disabled."""
    cfg = store.cfg
    if not _bg_enabled(cfg):
        return None
    try:
        weather = get_weather(store)
        cur   = weather.get("current") or {}
        daily = weather.get("daily") or {}
        if not cur and not daily:
            return None
        return _sky_gradient(cur, daily, local_now(cfg))
    except Exception as exc:
        print(f"[pages] background gradient failed: {exc}")
        return None


# ── Top-level display assembler ──────────────────────────────────────────────

def build_spotify_page(store: DataStore) -> dict | None:
    sp = get_spotify(store)
    if not sp:
        return None
    return {
        "_name":       "spotify",
        "title":       "Now Playing",
        "track":       sp.get("track", ""),
        "artist":      sp.get("artist", ""),
        "album":       sp.get("album", ""),
        "art_url":     sp.get("art_url"),
        "progress_ms": sp.get("progress_ms", 0),
        "duration_ms": sp.get("duration_ms", 0),
        "playlist":    sp.get("playlist", ""),
    }


def build_display(store: DataStore) -> dict:
    state, return_date, event_title, event_location = get_work_state(store)

    layout_pages = get_raw_layout().get("pages") or {}

    def _enabled(name: str) -> bool:
        # The editor has one Calendar switch, so it governs the empty view too.
        if name == "calendar_empty" and not _enabled("calendar"):
            return False
        return (layout_pages.get(name) or {}).get("enabled", True)

    # One sky-driven gradient shared by every page this cycle (None = disabled).
    bg = _display_bg(store)

    def _result(pages, mode):
        if bg:
            for p in pages:
                p.setdefault("bg", bg)
        return {"pages": pages, "display_mode": mode}

    # Status pages honour the layout editor's per-page enabled toggle; when
    # disabled, fall through to the normal rotation instead.
    if state == "WFH" and _enabled("wfh"):
        return {"pages": [{"_name": "wfh", "title": "Working From Home", "lines": [
            {"text": "Working From Home", "size": 3, "color": "white"},
        ]}], "display_mode": "WFH"}

    if state == "OOO" and _enabled("ooo"):
        ret_str = return_date.strftime("%a %b %-d") if return_date else ""
        lines   = [{"text": "Out of Office", "size": 3, "color": "white"}]
        if ret_str:
            lines.append({"text": f"Returning on {ret_str}", "size": 1, "color": "cyan"})
        return {"pages": [{"_name": "ooo", "title": "Out of Office", "lines": lines}], "display_mode": "OOO"}

    if state == "TRAVEL" and _enabled("travel"):
        ret_str = return_date.strftime("%a %b %-d") if return_date else ""
        lines = [{"text": "Traveling for Work", "size": 3, "color": "white"}]
        if event_location:
            lines.append({"text": f"({event_location})", "size": 2, "color": "cyan", "wrap": True})
        if ret_str:
            lines.append({"text": f"Returning {ret_str}", "size": 1, "color": "white"})
        return {"pages": [{"_name": "travel", "title": "Traveling for Work", "lines": lines}], "display_mode": "TRAVEL"}

    if state == "HOLIDAY" and _enabled("holiday"):
        title_text = event_title or "Holiday"
        return {"pages": [{"_name": "holiday", "title": "Holiday", "lines": [
            {"text": title_text, "size": 3, "color": "white", "wrap": True},
        ]}], "display_mode": "HOLIDAY"}

    tz = (store.cfg.get("location") or {}).get("timezone")

    pages = []
    if _enabled("clock"):
        pages.append(build_clock_page(tz))

    for fn in (build_spotify_page, build_calendar_page, build_weather_page, build_commute_page):
        try:
            page = fn(store)
            if page and _enabled(page.get("_name", "")):
                pages.append(page)
        except Exception as exc:
            print(f"[pages] {fn.__name__} failed: {exc}")

    return _result(pages, "NORMAL")


def get_display(store: DataStore) -> dict:
    if not store.display.fresh():
        store.display.set(build_display(store))
    return store.display.get()
