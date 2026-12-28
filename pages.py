"""Page builders — assemble page dicts for the renderer."""
from __future__ import annotations

import math
import socket
from datetime import datetime, timedelta

from data import (
    DataStore,
    WMO_DESC, WMO_ICONS,
    get_weather, get_aqi, get_commute,
    get_ics_events, get_work_state,
    in_commute_window, later_today_desc, wind_cardinal,
    local_now,
)
from now_playing import get_now_playing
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
    now    = local_now(store.cfg)
    hourly = _hourly_by_time(weather.get("hourly", {}))
    wmo    = weather.get("current", {}).get("weather_code")
    page = {
        "_name": "forecast",
        "title": "Forecast",
        "lines": _weather_lines(weather, hourly, now),
        "hourly_grid": _hourly_grid(hourly, now),
        "weather_icon": WMO_ICONS.get(wmo, "cloud"),
    }
    aqi = get_aqi(store).get("aqi")
    if aqi is not None:
        page["aqi_overlay"] = {
            "value": aqi, "color": "green" if aqi <= 50 else "yellow" if aqi <= 100 else "red"}
    if store.weather.stale():
        page["stale"] = True
    return page


def _hourly_by_time(hourly: dict) -> dict[str, tuple]:
    """{"2026-01-31T09:00": (temperature, chance of rain)}, either possibly None."""
    times = hourly.get("time", [])
    columns = []
    for name in ("temperature_2m", "precipitation_probability"):
        values = list(hourly.get(name, []))
        columns.append(values + [None] * (len(times) - len(values)))
    return {t: values for t, *values in zip(times, *columns)}


def _hour_key(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:00")


def _rain_color(percent: int, low: str = "white") -> str:
    return "cyan" if percent >= 60 else "yellow" if percent >= 40 else low


def _weather_lines(weather: dict, hourly: dict, now: datetime) -> list[dict]:
    # Open-Meteo returns null for values it can't provide — guard every field
    cur      = weather.get("current", {})
    daily    = weather.get("daily", {})
    high     = (daily.get("temperature_2m_max") or [None])[0]
    low      = (daily.get("temperature_2m_min") or [None])[0]
    humidity = cur.get("relative_humidity_2m") or 0
    wind     = cur.get("wind_speed_10m") or 0
    wind_dir = wind_cardinal(cur.get("wind_direction_10m") or 0)
    next_4h  = [hourly.get(_hour_key(now + timedelta(hours=h)), (None, None)) for h in range(4)]
    rain     = max(int(chance or 0) for _, chance in next_4h)

    def small(text: str, color: str = "white", size: int = 0) -> dict:
        return {"text": text, "size": size, "color": color, "left_align": True}

    # Positions in the layout are by line index, so every line is always present —
    # skipping one would shift all the lines after it.
    lines = [
        {"text": f"{_deg(cur.get('temperature_2m'))}°F", "size": 3, "color": "white"},
        small(WMO_DESC.get(cur.get("weather_code"), ""), size=1),
        small(f"Hi {_deg(high)}°  Lo {_deg(low)}°", "cyan", size=1),
        small(f"{rain}% chance of rain", _rain_color(rain), size=1),
        small(f"Hum: {humidity:.0f}%", "cyan"),
        small(f"{wind:.0f}mph {wind_dir}"),
    ]
    later = later_today_desc(weather.get("hourly", {}), now)
    if later:
        lines.append(small(later))
    return lines


def _hourly_grid(hourly: dict, now: datetime) -> list[dict]:
    """Every second hour, starting with the next full one."""
    first = now.replace(minute=0, second=0, microsecond=0)
    if now.minute > 0:
        first += timedelta(hours=1)
    grid = []
    for step in range(5):
        hour = first + timedelta(hours=step * 2)
        if _hour_key(hour) not in hourly:
            continue
        temp, chance = hourly[_hour_key(hour)]
        rain = int(chance or 0)
        grid.append({"label": hour.strftime("%-I%p").lower(), "temp": f"{_deg(temp)}°",
                     "rain": f"{rain}%",
                     "rain_color": _rain_color(rain, low="white" if rain >= 20 else "darkgrey")})
    return grid


def build_commute_page(store: DataStore) -> dict | None:
    cfg = store.cfg
    if not in_commute_window(cfg):
        return None
    missing = _missing_commute_settings(cfg)
    if missing:
        return _cfg_err("commute", [
            {"text": "Commute not configured", "size": 1, "color": "red"},
            {"text": ", ".join(missing) + " missing", "size": 1, "color": "darkgrey"},
            {"text": "Open setup to fix", "size": 0, "color": "darkgrey"},
        ])
    routes = (get_commute(store) or {}).get("routes") or []
    if not routes:
        return None
    page = {"_name": "commute", "title": "Commute Home",
            "lines": [line for route in routes for line in _route_lines(route)]}
    if store.commute.stale():
        page["stale"] = True
    if _bg_enabled(cfg):
        # Green when clear → amber → red as the worst route's traffic delay
        # climbs (heavy ≈ 10 min added).
        worst = max(r.get("traffic_delay_seconds", 0) for r in routes)
        page["bg_vignette"] = _ramp((_GO_VIG, _WARM_VIG, _HOT_VIG), worst / 600)
    return page


def _missing_commute_settings(cfg: dict) -> list[str]:
    def is_set(section: str, key: str) -> bool:
        return bool(((cfg.get(section) or {}).get(key) or "").strip())

    missing = [] if is_set("api_keys", "tomtom") else ["TomTom key"]
    if not is_set("addresses", "home") or not is_set("addresses", "work"):
        missing.append("addresses")
    return missing


def _route_lines(route: dict) -> list[dict]:
    """Always three lines per route — layout positions are by index."""
    delay = route.get("traffic_delay_seconds", 0)
    color = "red" if delay >= 600 else "yellow" if delay >= 120 else "green"
    if delay >= 120:
        cause = f" ({route['cause']})" if route.get("cause") else ""
        note  = {"text": f"+{round(delay / 60)} min{cause}", "size": 0, "color": color}
    else:
        note = {"text": route.get("via_text", ""), "size": 0, "color": "darkgrey"}
    return [{"text": route.get("label", ""), "size": 1, "color": "white"},
            {"text": route.get("duration_text", "??"), "size": 2, "color": color},
            note]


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
            {"text": "To see why, run:", "size": 1, "color": "white"},
            {"text": "journalctl -u work-dashboard-deploy", "size": 0, "color": "white"},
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

def build_now_playing_page(store: DataStore) -> dict | None:
    track = get_now_playing(store)
    if not track:
        return None
    # Named "spotify" whatever the source, because saved layouts use that name
    return {"_name": "spotify", "title": "Now Playing", **track}


def _page_enabled(name: str) -> bool:
    """The layout editor's per-page switch."""
    # The editor has one Calendar switch, so it governs the empty view too.
    if name == "calendar_empty" and not _page_enabled("calendar"):
        return False
    pages = get_raw_layout().get("pages") or {}
    return (pages.get(name) or {}).get("enabled", True)


def _status_page(store: DataStore) -> dict | None:
    """The page that replaces the whole rotation on days away or at home."""
    state, return_date, event_title, location = get_work_state(store)
    back = return_date.strftime("%a %b %-d") if return_date else ""
    if state == "WFH":
        title = "Working From Home"
        lines = [{"text": title, "size": 3, "color": "white"}]
    elif state == "OOO":
        title = "Out of Office"
        lines = [{"text": title, "size": 3, "color": "white"}]
        if back:
            lines.append({"text": f"Returning on {back}", "size": 1, "color": "cyan"})
    elif state == "TRAVEL":
        title = "Traveling for Work"
        lines = [{"text": title, "size": 3, "color": "white"}]
        if location:
            lines.append({"text": f"({location})", "size": 2, "color": "cyan", "wrap": True})
        if back:
            lines.append({"text": f"Returning {back}", "size": 1, "color": "white"})
    elif state == "HOLIDAY":
        title = "Holiday"
        lines = [{"text": event_title or title, "size": 3, "color": "white", "wrap": True}]
    else:
        return None
    return {"_name": state.lower(), "title": title, "lines": lines}


def build_display(store: DataStore) -> dict:
    status = _status_page(store)
    if status and _page_enabled(status["_name"]):
        return {"pages": [status], "display_mode": status["_name"].upper()}

    def build_clock(store: DataStore) -> dict:
        return build_clock_page((store.cfg.get("location") or {}).get("timezone"))

    pages = []
    for build in (build_clock, build_now_playing_page, build_calendar_page,
                  build_weather_page, build_commute_page):
        try:
            page = build(store)
            if page and _page_enabled(page["_name"]):
                pages.append(page)
        except Exception as exc:
            print(f"[pages] {build.__name__} failed: {exc}")

    # One sky-driven gradient shared by every page this cycle (None = disabled).
    bg = _display_bg(store)
    if bg:
        for page in pages:
            page.setdefault("bg", bg)
    return {"pages": pages, "display_mode": "NORMAL"}


def get_display(store: DataStore) -> dict:
    if not store.display.fresh():
        store.display.set(build_display(store))
    return store.display.get()
