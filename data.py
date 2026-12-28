"""Data fetching — weather, commute, calendar, AQI, work state, Spotify.

fetch_*() hit the network and are only called by the background threads in
work_display.py. get_*() return cached values and never block.
"""
from __future__ import annotations

import re
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote

try:
    from zoneinfo import ZoneInfo
except ImportError:
    ZoneInfo = None  # Python < 3.9 fallback — system timezone used

import requests

try:
    import icalendar
    import recurring_ical_events
    _ICS_AVAILABLE = True
except ImportError:
    _ICS_AVAILABLE = False


_zone_cache: dict = {}


def local_zone(cfg: dict):
    """Return the configured timezone as a tzinfo.

    An empty or unknown name falls back to the system timezone instead of
    raising, so one bad config value can't stop the display from starting.
    """
    name = ((cfg or {}).get("location") or {}).get("timezone") or ""
    if name not in _zone_cache:
        zone = None
        if name and ZoneInfo:
            try:
                zone = ZoneInfo(name)
            except Exception as exc:
                print(f"[time] unknown timezone {name!r} ({exc}) — using system timezone")
        _zone_cache[name] = zone
    return _zone_cache[name] or datetime.now().astimezone().tzinfo


def local_now(cfg: dict) -> datetime:
    """Return the current time as a naive datetime in the configured timezone."""
    return datetime.now(local_zone(cfg)).replace(tzinfo=None)


# ── WMO code tables ──────────────────────────────────────────────────────────────────

WMO_ICONS = {
    0: "sun", 1: "sun", 2: "partly_cloudy", 3: "cloud",
    45: "fog", 48: "fog",
    51: "rain", 53: "rain", 55: "heavy_rain",
    56: "rain", 57: "heavy_rain",
    61: "rain", 63: "rain", 65: "heavy_rain",
    66: "rain", 67: "heavy_rain",
    71: "snow", 73: "snow", 75: "snow", 77: "snow",
    80: "rain", 81: "rain", 82: "heavy_rain",
    85: "snow", 86: "snow",
    95: "thunderstorm", 96: "thunderstorm", 99: "thunderstorm",
}

WMO_DESC = {
    0: "Clear", 1: "Mostly Clear", 2: "Partly Cloudy", 3: "Overcast",
    45: "Fog", 48: "Icy Fog",
    51: "Lt Drizzle", 53: "Drizzle", 55: "Hvy Drizzle",
    56: "Icy Drizzle", 57: "Icy Drizzle",
    61: "Lt Rain", 63: "Rain", 65: "Heavy Rain",
    66: "Freezing Rain", 67: "Freezing Rain",
    71: "Lt Snow", 73: "Snow", 75: "Heavy Snow", 77: "Snow Grains",
    80: "Showers", 81: "Showers", 82: "Hvy Showers",
    85: "Snow Showers", 86: "Snow Showers",
    95: "Thunderstorm", 96: "Thunderstorm", 99: "Thunderstorm",
}


# ── Simple cache helper ───────────────────────────────────────────────────────────────

class _Cache:
    """Latest value from one data source.

    Only the background fetch threads write here; the display loop just reads,
    so a slow or dead network can never freeze the screen.
    """

    def __init__(self, ttl: float):
        self.ttl = ttl
        self.data = None
        self.fetched_at = 0.0
        self.error: str | None = None   # last fetch failure, cleared on success

    def age(self) -> float:
        return time.time() - self.fetched_at

    def fresh(self) -> bool:
        # A negative age means the clock was set back (the Pi has no RTC, so it
        # jumps when NTP syncs) — treat that as expired, not fresh forever.
        return self.data is not None and 0 <= self.age() < self.ttl

    def stale(self) -> bool:
        return self.data is not None and self.age() > 2 * self.ttl

    def attempted(self) -> bool:
        """True once a fetch has finished, successfully or not."""
        return self.fetched_at > 0 or self.error is not None

    def set(self, data):
        self.data = data
        self.fetched_at = time.time()
        self.error = None

    def get(self):
        return self.data


class DataStore:
    """Holds all per-session caches; one instance shared across threads."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._coords: dict[str, tuple[float, float]] = {}

        self.weather  = _Cache(cfg["weather"]["update_interval_s"])
        self.commute  = _Cache(cfg["commute"]["update_interval_s"])
        self.calendar = _Cache(cfg["calendar"]["update_interval_s"])
        self.aqi      = _Cache(cfg["aqi"]["update_interval_s"])
        self.spotify  = _Cache((cfg.get("spotify") or {}).get("update_interval_s") or 10)
        self.display  = _Cache(cfg.get("display_cache_s", 60))


# ── Geocoding ──────────────────────────────────────────────────────────────────────

def geocode(address: str, tomtom_key: str) -> tuple[float, float]:
    url = f"https://api.tomtom.com/search/2/geocode/{quote(address)}.json"
    r = requests.get(url, params={"key": tomtom_key, "limit": 1}, timeout=10)
    r.raise_for_status()
    results = r.json().get("results", [])
    if not results:
        raise ValueError(f"Geocoding failed for: {address!r}")
    pos = results[0]["position"]
    return pos["lat"], pos["lon"]


def ensure_coords(store: DataStore) -> None:
    """Geocode configured addresses into store._coords (once per session)."""
    cfg = store.cfg
    key = cfg["api_keys"]["tomtom"]
    coords = store._coords

    if "home" not in coords:
        print("Geocoding home address...")
        coords["home"] = geocode(cfg["addresses"]["home"], key)
        print(f"  home: {coords['home']}")

    if "work" not in coords:
        print("Geocoding work address...")
        coords["work"] = geocode(cfg["addresses"]["work"], key)
        print(f"  work: {coords['work']}")

    waypoint = cfg["addresses"].get("waypoint", "").strip()
    if waypoint and "waypoint" not in coords:
        print("Geocoding waypoint address...")
        coords["waypoint"] = geocode(waypoint, key)
        print(f"  waypoint: {coords['waypoint']}")


# ── Routing helpers ──────────────────────────────────────────────────────────────────

def _road_priority(rn: str) -> int:
    u = rn.upper()
    if re.match(r'^I[-\s]\d', u):  return 0
    if re.match(r'^US[-\s]\d', u): return 1
    return 2


def _extract_via(instructions: list) -> str:
    seen = []
    for inst in instructions:
        roads = inst.get("roadNumbers", [])
        if roads:
            best = min(roads, key=_road_priority)
            if best not in seen:
                seen.append(best)
        if len(seen) >= 2:
            break
    if len(seen) >= 2:
        return f"via {seen[0]} & {seen[1]}"
    if seen:
        return f"via {seen[0]}"
    return ""


def _fetch_route_incidents(stop_coords: list[tuple[float, float]],
                           tomtom_key: str) -> str | None:
    lats = [c[0] for c in stop_coords]
    lons = [c[1] for c in stop_coords]
    # Small margin only: a wide box blames the route for unrelated incidents.
    pad  = 0.02
    bbox = f"{min(lons)-pad},{min(lats)-pad},{max(lons)+pad},{max(lats)+pad}"
    try:
        r = requests.get(
            "https://api.tomtom.com/traffic/services/5/incidentDetails",
            params={"bbox": bbox, "key": tomtom_key,
                    "fields": "{incidents{properties{iconCategory}}}"},
            timeout=8,
        )
        if r.status_code == 200:
            cats = [inc.get("properties", {}).get("iconCategory", 0)
                    for inc in r.json().get("incidents", [])]
            for test_cat, label in [
                (1, "accident"), (8, "road closed"), (9, "road work"),
                (7, "lane closed"), (14, "breakdown"),
                (2, "weather"), (3, "weather"), (4, "weather"),
                (5, "weather"), (10, "weather"), (11, "weather"),
                (6, "congestion"),
            ]:
                if test_cat in cats:
                    return label
    except Exception:
        pass
    return None


def _fetch_route(stop_names: list[str], coords: dict, tomtom_key: str) -> dict:
    waypoints = ":".join(f"{coords[s][0]},{coords[s][1]}" for s in stop_names)
    url = f"https://api.tomtom.com/routing/1/calculateRoute/{waypoints}/json"
    r = requests.get(url, params={
        "key": tomtom_key,
        "traffic": "true",
        "travelMode": "car",
        "instructionsType": "text",
    }, timeout=10)
    r.raise_for_status()
    route    = r.json()["routes"][0]
    summary  = route["summary"]
    seconds  = summary["travelTimeInSeconds"]
    delay    = summary.get("trafficDelayInSeconds", 0)
    instrs   = route.get("guidance", {}).get("instructions", [])
    result = {
        "duration_seconds":      seconds,
        "duration_text":         f"{round(seconds / 60)} min",
        "distance_text":         f"{round(summary['lengthInMeters'] / 1609.34, 1)} mi",
        "traffic_delay_seconds": delay,
        "via_text":              _extract_via(instrs),
    }
    if delay >= 120:
        stops = [coords[n] for n in stop_names]
        cause = _fetch_route_incidents(stops, tomtom_key)
        if cause:
            result["cause"] = cause
    return result


# ── Commute window check ───────────────────────────────────────────────────────────────

def in_commute_window(cfg: dict) -> bool:
    dt = local_now(cfg)
    if cfg["commute"]["weekdays_only"] and dt.weekday() >= 5:
        return False
    t = dt.hour * 60 + dt.minute
    start = cfg["commute"]["window_start_h"] * 60
    end   = cfg["commute"]["window_end_h"] * 60
    return start <= t <= end


# ── Commute fetch ─────────────────────────────────────────────────────────────────────

def fetch_commute(store: DataStore) -> dict:
    cfg = store.cfg
    ensure_coords(store)
    coords  = store._coords
    key     = cfg["api_keys"]["tomtom"]
    labels  = cfg.get("route_labels", ["Work → Home", "Work → Waypoint → Home"])

    routes = []
    stops_main = ["work", "home"]
    r1 = _fetch_route(stops_main, coords, key)
    r1["label"] = labels[0] if labels else "Work → Home"
    routes.append(r1)

    if "waypoint" in coords:
        stops_via = ["work", "waypoint", "home"]
        r2 = _fetch_route(stops_via, coords, key)
        r2["label"] = labels[1] if len(labels) > 1 else "Work → Waypoint → Home"
        routes.append(r2)

    return {"routes": routes, "updated_at": int(time.time())}


def get_commute(store: DataStore) -> dict:
    return store.commute.get() or {}


# ── Weather ────────────────────────────────────────────────────────────────────────

def fetch_weather(store: DataStore) -> dict:
    cfg = store.cfg
    lat = cfg["location"]["lat"]
    lon = cfg["location"]["lon"]
    tz  = cfg["location"].get("timezone", "America/New_York")
    r = requests.get("https://api.open-meteo.com/v1/forecast", params={
        "latitude":         lat,
        "longitude":        lon,
        "current":          ("temperature_2m,apparent_temperature,weather_code,"
                             "precipitation_probability,relative_humidity_2m,"
                             "wind_speed_10m,wind_direction_10m"),
        "hourly":           "temperature_2m,precipitation_probability,weather_code",
        "daily":            "temperature_2m_max,temperature_2m_min,sunrise,sunset",
        "temperature_unit": "fahrenheit",
        "wind_speed_unit":  "mph",
        "timezone":         tz,
        "forecast_days":    2,
    }, timeout=10)
    r.raise_for_status()
    return r.json()


def get_weather(store: DataStore) -> dict:
    return store.weather.get() or {}


# ── AQI ──────────────────────────────────────────────────────────────────────────

def _aqi_label_color(aqi: int) -> tuple[str, str]:
    if aqi <= 50:  return "Good",        "green"
    if aqi <= 100: return "Moderate",    "yellow"
    if aqi <= 150: return "Sensitive",   "orange"
    if aqi <= 200: return "Unhealthy",   "red"
    if aqi <= 300: return "V.Unhealthy", "magenta"
    return "Hazardous", "red"


def fetch_aqi(store: DataStore) -> dict:
    cfg = store.cfg
    lat = cfg["location"]["lat"]
    lon = cfg["location"]["lon"]
    tz  = cfg["location"].get("timezone", "America/New_York")
    r = requests.get("https://air-quality-api.open-meteo.com/v1/air-quality", params={
        "latitude":      lat,
        "longitude":     lon,
        "hourly":        "us_aqi",
        "timezone":      tz,
        "forecast_days": 1,
    }, timeout=10)
    r.raise_for_status()
    hourly  = r.json().get("hourly", {})
    times   = hourly.get("time", [])
    aqis    = hourly.get("us_aqi", [])
    now_str = local_now(store.cfg).strftime("%Y-%m-%dT%H:00")
    idx     = times.index(now_str) if now_str in times else -1
    if idx < 0 or idx >= len(aqis) or aqis[idx] is None:
        return {"aqi": None}
    aqi = int(aqis[idx])
    label, color = _aqi_label_color(aqi)
    return {"aqi": aqi, "label": label, "color": color}


def get_aqi(store: DataStore) -> dict:
    return store.aqi.get() or {"aqi": None}


# ── Calendar / ICS ───────────────────────────────────────────────────────────────────
#
# One download and one parse feed both the calendar page and the work state.
# Everything is normalised to naive datetimes in the configured timezone.

_EVENT_DAYS   = 7    # how far ahead the calendar page looks
_ALL_DAY_DAYS = 60   # how far ahead we look for the return-to-work date


class CalendarError(RuntimeError):
    """Calendar problem whose message is short enough to show on the display."""


def _clean_text(value, sep: str = " ") -> str:
    """Collapse line breaks and repeated spaces — each page line is one row."""
    parts = [" ".join(p.split()) for p in str(value or "").splitlines()]
    return sep.join(p.rstrip(",") for p in parts if p)


def _download_calendar(url: str) -> bytes:
    # Outlook's "ICS" link is often copied as webcal://, which is plain HTTPS.
    url = re.sub(r"^webcals?://", "https://", url.strip(), flags=re.IGNORECASE)
    r = requests.get(url, timeout=15)
    r.raise_for_status()
    if b"BEGIN:VCALENDAR" not in r.content[:4096].upper():
        raise CalendarError("Link is not an .ics calendar")
    return r.content


def _drop_broken_events(cal) -> None:
    """Remove events without a usable start, so one bad entry can't hide the rest."""
    keep = []
    for comp in cal.subcomponents:
        if comp.name == "VEVENT":
            try:
                _ = comp["DTSTART"].dt
                if "DTEND" in comp:
                    _ = comp["DTEND"].dt
            except Exception as exc:
                print(f"[calendar] skipping unreadable event: {exc!r}")
                continue
        keep.append(comp)
    cal.subcomponents = keep


def _query_calendar(cal):
    return recurring_ical_events.of(cal, skip_bad_series=True)


def _to_local(value, zone) -> datetime:
    """date / aware / floating datetime → naive datetime in `zone`."""
    if not isinstance(value, datetime):
        return datetime.combine(value, datetime.min.time())
    if value.tzinfo is not None:
        return value.astimezone(zone).replace(tzinfo=None)
    return value


def _event_span(component, zone) -> tuple[datetime, datetime, bool]:
    """Return (start, end, all_day) in local time for one calendar event.

    Outlook writes all-day events three ways: bare dates, midnight-to-midnight
    datetimes, and midnight-to-midnight in whatever timezone the mailbox was
    using. The last kind is still "that calendar day", not a shifted timed event.
    """
    raw_start = component["DTSTART"].dt
    raw_end   = component["DTEND"].dt if "DTEND" in component else raw_start
    start, end = _to_local(raw_start, zone), _to_local(raw_end, zone)
    if not isinstance(raw_start, datetime):
        return start, max(end, start + timedelta(days=1)), True

    def _midnights(a: datetime, b: datetime) -> bool:
        return b > a and not any((a.hour, a.minute, b.hour, b.minute))

    if _midnights(start, end):
        return start, end, True
    if isinstance(raw_end, datetime):
        wall_start = raw_start.replace(tzinfo=None)
        wall_end   = raw_end.replace(tzinfo=None)
        if _midnights(wall_start, wall_end):
            return wall_start, wall_end, True
    return start, max(start, end), False


def _is_cancelled(component, title: str) -> bool:
    # Outlook often leaves STATUS:CONFIRMED and only prefixes the title.
    return (str(component.get("STATUS", "")).upper() == "CANCELLED"
            or re.match(r"cancell?ed:", title, re.IGNORECASE) is not None)


def _read_events(query, start: datetime, end: datetime, zone) -> list[dict]:
    """Return normalised, non-cancelled events overlapping [start, end)."""
    # The bounds must carry a timezone. With naive bounds the library compares
    # each event's wall clock in the *organiser's* timezone, which drops
    # meetings organised further west before they have even started.
    # The extra day each side covers all-day events stored in another timezone.
    day  = timedelta(days=1)
    raw  = query.between((start - day).replace(tzinfo=zone), (end + day).replace(tzinfo=zone))
    out: list[dict] = []
    for component in raw:
        try:
            title = _clean_text(component.get("SUMMARY", ""))
            if not title or _is_cancelled(component, title):
                continue
            ev_start, ev_end, all_day = _event_span(component, zone)
        except Exception as exc:
            print(f"[calendar] skipping unreadable event: {exc!r}")
            continue
        if ev_start >= end or ev_end < start:
            continue
        out.append({
            "title":     title,
            "start_iso": ev_start.isoformat(),
            "end_iso":   ev_end.isoformat(),
            "location":  _clean_text(component.get("LOCATION", ""), sep=", "),
            "all_day":   all_day,
        })
    out.sort(key=lambda e: (e["start_iso"], e["end_iso"], e["title"]))
    return out


def fetch_calendar(store: DataStore) -> dict:
    """Download the calendar once and return {"events": [...], "all_day": [...]}.

    "events"  — everything in the next week, for the calendar page.
    "all_day" — all-day events further out, for the work state and return date.
    """
    cfg = store.cfg
    url = (cfg["calendar"].get("ics_url") or "").strip()
    if not url:
        return {"events": [], "all_day": []}
    if not _ICS_AVAILABLE:
        raise CalendarError("Calendar library missing")
    raw = _download_calendar(url)
    try:
        cal = icalendar.Calendar.from_ical(raw)
        _drop_broken_events(cal)
        query = _query_calendar(cal)
        zone  = local_zone(cfg)
        now   = local_now(cfg)
        today = datetime.combine(now.date(), datetime.min.time())
        upcoming = _read_events(query, today, today + timedelta(days=_ALL_DAY_DAYS), zone)
    except Exception as exc:
        raise CalendarError("Calendar file is damaged") from exc
    week = (now + timedelta(days=_EVENT_DAYS)).isoformat()
    return {
        "events":  [e for e in upcoming if e["start_iso"] <= week],
        "all_day": [e for e in upcoming if e["all_day"]],
    }


def get_ics_events(store: DataStore) -> list[dict]:
    return (store.calendar.get() or {}).get("events", [])


# ── Work state (WFH / OOO / HOLIDAY / TRAVEL / NORMAL) ──────────────────────────────

def _matches(title: str, keywords: list[str]) -> bool:
    """True if a keyword starts a word in title ("pto" ≠ "laptop", "travel" = "Traveling")."""
    return any(re.search(r"(?<!\w)" + re.escape(k.strip()), title, re.IGNORECASE)
               for k in keywords if k and k.strip())


def work_state(all_day: list[dict], today: date, cfg: dict) -> tuple[str, date | None, str | None, str]:
    """Return (state, return_date, event_title, event_location) for `today`.

    Computed from cached events on every build, so the state still rolls over
    at midnight when the network is down.
    """
    kw = {
        "TRAVEL":  cfg.get("travel_keywords")  or [],
        "HOLIDAY": cfg.get("holiday_keywords") or [],
        "OOO":     cfg.get("ooo_keywords")     or [],
        "WFH":     cfg.get("wfh_keywords")     or [],
    }

    def _days(ev: dict) -> tuple[date, date]:
        return (datetime.fromisoformat(ev["start_iso"]).date(),
                datetime.fromisoformat(ev["end_iso"]).date())   # end is exclusive

    todays = []
    for ev in all_day:
        first, end = _days(ev)
        if first <= today < end:
            todays.append((end, ev))

    # Priority order: TRAVEL > HOLIDAY > OOO > WFH
    for state, words in kw.items():
        hits = [(end, ev) for end, ev in todays if _matches(ev["title"], words)]
        if not hits:
            continue
        if state == "WFH":
            return state, None, None, ""
        if state == "HOLIDAY":
            return state, None, hits[0][1]["title"], ""
        location = next((ev["location"] for _, ev in hits if ev["location"]), "")
        # First weekday not covered by another day away (back-to-back trips,
        # PTO that runs into a holiday, …).
        away = kw["OOO"] + kw["HOLIDAY"] + (kw["TRAVEL"] if state == "TRAVEL" else [])
        spans = [_days(ev) for ev in all_day if _matches(ev["title"], away)]
        back = max(end for end, _ in hits)
        for _ in range(_ALL_DAY_DAYS):
            if back.weekday() < 5 and not any(a <= back < b for a, b in spans):
                break
            back += timedelta(days=1)
        return state, back, None, location if state == "TRAVEL" else ""

    return "NORMAL", None, None, ""


def get_work_state(store: DataStore) -> tuple[str, date | None, str | None, str]:
    all_day = (store.calendar.get() or {}).get("all_day", [])
    return work_state(all_day, local_now(store.cfg).date(), store.cfg)


# ── "Later today" weather description ───────────────────────────────────────────────

def later_today_desc(hourly: dict, now: datetime) -> str | None:
    _WINDOWS = [
        ( 0,  6, "overnight"),
        ( 6, 12, "this morning"),
        (12, 18, "this afternoon"),
        (18, 24, "this evening"),
    ]
    _SEV = {95:9, 96:9, 99:9, 67:8, 66:8, 57:7, 56:7, 86:7, 85:6, 77:5, 65:7, 75:7, 82:7, 63:6, 73:6, 81:6,
            61:5, 71:5, 80:5, 55:5, 53:4, 51:4, 45:3, 48:3,
            3:2, 2:1, 1:0, 0:0}

    cur = next(i for i, (s, e, _) in enumerate(_WINDOWS) if s <= now.hour < e)
    nxt = (cur + 1) % len(_WINDOWS)
    start_h, end_h, label = _WINDOWS[nxt]
    target_date = (now + timedelta(days=1)).date() if nxt == 0 else now.date()

    htimes = hourly.get("time", [])
    hcodes = hourly.get("weather_code", [])
    best_sev, best_wmo = -1, None
    for i, ts in enumerate(htimes):
        try:
            t = datetime.fromisoformat(ts)
        except Exception:
            continue
        if t.date() != target_date or not (start_h <= t.hour < end_h):
            continue
        wmo = hcodes[i] if i < len(hcodes) else 0
        sev = _SEV.get(wmo, 0)
        if sev > best_sev:
            best_sev, best_wmo = sev, wmo
    if best_wmo is None:
        return None
    return f"{WMO_DESC.get(best_wmo, 'Clear')} {label}"


def wind_cardinal(deg: float) -> str:
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    return dirs[round(deg / 45) % 8]


# ── Spotify ───────────────────────────────────────────────────────────────────────────

import base64 as _base64

_spotify_token: dict = {"access_token": None, "expires_at": 0.0}


def _spotify_access_token(cfg: dict) -> str | None:
    """Return a valid Spotify access token, refreshing if necessary."""
    import config as _cfg_mod
    sp = cfg.get("spotify") or {}
    # Reload from disk if refresh token missing — handles OAuth done after service start
    if not (sp.get("refresh_token") or "").strip():
        sp = _cfg_mod.load().get("spotify") or {}
    client_id     = (sp.get("client_id") or "").strip()
    client_secret = (sp.get("client_secret") or "").strip()
    refresh_token = (sp.get("refresh_token") or "").strip()
    if not all([client_id, client_secret, refresh_token]):
        return None
    if _spotify_token["access_token"] and time.time() < _spotify_token["expires_at"] - 30:
        return _spotify_token["access_token"]
    creds = _base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    r = requests.post(
        "https://accounts.spotify.com/api/token",
        headers={"Authorization": f"Basic {creds}",
                 "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        timeout=10,
    )
    r.raise_for_status()
    d = r.json()
    _spotify_token["access_token"] = d["access_token"]
    _spotify_token["expires_at"]   = time.time() + d.get("expires_in", 3600)
    return _spotify_token["access_token"]


class SpotifyRateLimited(RuntimeError):
    def __init__(self, retry_after: float):
        super().__init__(f"rate limited, retrying in {retry_after:.0f}s")
        self.retry_after = retry_after


_playlist_name_cache: dict = {}


def _fetch_playlist_name(token: str, uri: str) -> str:
    if uri in _playlist_name_cache:
        return _playlist_name_cache[uri]
    try:
        pid = uri.split(":")[-1]
        r = requests.get(
            f"https://api.spotify.com/v1/playlists/{pid}",
            headers={"Authorization": f"Bearer {token}"},
            params={"fields": "name"},
            timeout=5,
        )
    except Exception:
        return ""
    if r.status_code == 200:
        name = r.json().get("name") or ""
    elif r.status_code in (403, 404):
        name = ""   # Spotify-owned playlists aren't readable — don't ask again every poll
    else:
        return ""
    if len(_playlist_name_cache) >= 100:
        _playlist_name_cache.clear()
    _playlist_name_cache[uri] = name
    return name


def fetch_spotify(store: DataStore) -> dict | None:
    """Return currently-playing track info, or None if nothing playing."""
    token = _spotify_access_token(store.cfg)
    if not token:
        return None
    r = requests.get(
        "https://api.spotify.com/v1/me/player/currently-playing",
        headers={"Authorization": f"Bearer {token}"},
        timeout=5,
    )
    if r.status_code == 204:   # no content — nothing playing
        return None
    if r.status_code == 401:   # revoked or expired early — get a new token next time
        _spotify_token["access_token"] = None
    if r.status_code == 429:
        try:
            wait = float(r.headers.get("Retry-After", 30))
        except ValueError:
            wait = 30.0
        raise SpotifyRateLimited(min(wait, 3600.0))
    r.raise_for_status()
    data = r.json()
    if not data.get("is_playing"):
        return None
    item = data.get("item") or {}
    if not item:
        return None
    artists   = ", ".join(a.get("name") or "" for a in item.get("artists") or [])
    album     = item.get("album") or {}
    # width can be null, so treat a missing size as 0
    images    = sorted(album.get("images") or [], key=lambda x: x.get("width") or 0)
    art_url   = next((img["url"] for img in images if (img.get("width") or 0) >= 150), None)
    if not art_url and images:
        art_url = images[-1]["url"]

    # Playlist name (if playing from a playlist)
    playlist = ""
    context  = data.get("context") or {}
    if context.get("type") == "playlist":
        uri = context.get("uri", "")
        playlist = _fetch_playlist_name(token, uri)
    elif context.get("type") == "collection":
        playlist = "Liked Songs"

    return {
        "track":       item.get("name", ""),
        "artist":      artists,
        "album":       album.get("name", ""),
        "art_url":     art_url,
        "progress_ms": data.get("progress_ms") or 0,
        "duration_ms": item.get("duration_ms") or 0,
        "playlist":    playlist,
    }


_SPOTIFY_MAX_AGE_S = 60.0   # hide the page if we can't confirm the track is still playing


def get_spotify(store: DataStore) -> dict | None:
    if store.spotify.age() > max(_SPOTIFY_MAX_AGE_S, 3 * store.spotify.ttl):
        return None
    return store.spotify.get()
