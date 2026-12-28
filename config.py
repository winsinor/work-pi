"""Configuration management — load, save, and validate config.json."""

from __future__ import annotations

import copy
import json
import os
import shutil
import tempfile

_BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(_BASE, "config.json")
# Copy of the last config that loaded cleanly. A typo made while hand-editing
# config.json would otherwise reset everything, including the web password.
LAST_GOOD_FILE = os.path.join(_BASE, "config.last-good.json")

DEFAULTS: dict = {
    "wifi": {
        "ssid": "",
        "password": "",
    },
    "location": {
        "lat": 0.0,
        "lon": 0.0,
        "timezone": "America/New_York",
    },
    "addresses": {
        "home": "",
        "work": "",
        "waypoint": "",
    },
    "api_keys": {
        "tomtom": "",
    },
    "display": {
        "width": 320,
        "height": 240,
        "framebuffer": "/dev/fb1",
        "rotation": 0,          # degrees: 0 or 180 (hardware only supports these)
        "page_dwell_s": 8,      # default seconds per page
        "weather_bg": True,     # weather/time-reactive background gradient
    },
    "buttons": {
        "shutdown_gpio": 23,    # long-press to shut down
        "advance_gpio": 24,     # press to skip to next page
        "shutdown_hold_s": 5,
        "pull_up": True,
        "enabled": True,        # set False if no GPIO buttons wired
    },
    "fonts": {
        "path": "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
        "fallback_paths": [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        ],
    },
    "calendar": {
        "ics_url": "",
        "update_interval_s": 600,
    },
    "weather": {
        "update_interval_s": 600,
    },
    "commute": {
        "update_interval_s": 300,
        "window_start_h": 15,   # 3 PM — show commute page from this hour
        "window_end_h": 18,     # 6 PM — hide commute page after this hour
        "weekdays_only": True,
    },
    "aqi": {
        "update_interval_s": 900,
    },
    "spotify": {
        "client_id": "",
        "client_secret": "",
        "refresh_token": "",
        "update_interval_s": 10,
    },
    "navidrome": {
        "url": "",              # e.g. http://192.168.1.20:4533
        "username": "",
        "password": "",
        "update_interval_s": 10,
    },
    "sleep": {
        "enabled": False,
        "start_h": 22,
        "end_h": 7,
        "days": [0, 1, 2, 3, 4, 5, 6],
        "all_day_days": [],
        "wake_minutes": 60,
    },
    "custom_images": {
        "display_start_h": 0,
        "display_end_h": 23,
    },
    "touch": {},
    "display_cache_s": 60,
    "setup_port": 8080,
    # Which network interface the setup/editor web server listens on:
    #   "all"       — every interface (LAN + Tailscale)  [default]
    #   "tailscale" — the node's Tailscale IP only (not reachable from the LAN)
    #   "localhost" — on-device only
    #   "<ip>"      — bind to an explicit address
    "setup_bind": "all",
    # Web setup-server authentication. Empty password_hash = no password set yet
    # (the server stays open for first-run setup until a password is configured).
    # Managed only via the dedicated /api/auth/* endpoints, never the config form.
    "auth": {
        "password_hash": "",      # PBKDF2-HMAC-SHA256 hex digest
        "salt": "",               # hex
        "iterations": 200000,
        "session_secret": "",     # HMAC key for signed session cookies (rotates on pw change)
        "session_days": 7,        # how long a login stays valid
    },
    "route_labels": [
        "Work → Home",
        "Work → Waypoint → Home",
    ],
    "wfh_keywords":    ["wfh", "working from home"],
    "ooo_keywords":    ["ooo", "out of office", "pto"],
    "holiday_keywords": ["holiday"],
    "travel_keywords": ["work trip", "travel"],
}

# Fields that must be non-empty for the display to start
_REQUIRED: list[tuple[str, str]] = [
    ("addresses", "home"),
    ("addresses", "work"),
    ("api_keys", "tomtom"),
]


# Shortest allowed refresh per source. Calendar parsing is slow on ARMv6.
_MIN_INTERVAL_S = {"calendar": 300, "weather": 60, "aqi": 60, "commute": 60, "spotify": 5,
                   "navidrome": 5}


def _coerce(value, default):
    """Return value as the default's type, or raise ValueError if it can't be."""
    if isinstance(default, bool):
        if isinstance(value, bool):
            return value
    elif isinstance(default, (int, float)):
        if isinstance(value, (int, float, str)) and not isinstance(value, bool):
            number = float(value)
            return int(number) if number.is_integer() else number
    elif isinstance(default, type(value)):
        return value
    raise ValueError(f"expected {type(default).__name__}, got {type(value).__name__}")


def merge(base: dict, incoming, problems: list[str] | None = None) -> dict:
    """Merge incoming over base, one level deep, skipping values of the wrong type.

    Each skipped value is described in `problems`. Keys without a default are
    kept as they are.
    """
    out = copy.deepcopy(base)
    problems = problems if problems is not None else []
    if not isinstance(incoming, dict):
        problems.append("settings must be a JSON object")
        return out

    def _put(target: dict, defaults: dict, key: str, value, label: str) -> None:
        if key not in defaults:
            target[key] = value
            return
        try:
            target[key] = _coerce(value, defaults[key])
        except ValueError as exc:
            problems.append(f"{label}: {exc}")

    for key, value in incoming.items():
        default = DEFAULTS.get(key)
        if isinstance(default, dict):
            if not isinstance(value, dict):
                problems.append(f"{key}: expected a section, got {type(value).__name__}")
                continue
            section = out.setdefault(key, {})
            for sub, sub_value in value.items():
                _put(section, default, sub, sub_value, f"{key}.{sub}")
        else:
            _put(out, DEFAULTS, key, value, key)

    for dim in ("width", "height"):
        if out["display"][dim] <= 0:
            problems.append(f"display.{dim}: must be greater than 0")
            out["display"][dim] = base["display"][dim]
    if not 1 <= out["setup_port"] <= 65535:   # a blank field arrives as 0
        problems.append("setup_port: must be between 1 and 65535")
        out["setup_port"] = base["setup_port"]
    for section, minimum in _MIN_INTERVAL_S.items():
        if out[section]["update_interval_s"] < minimum:
            out[section]["update_interval_s"] = minimum
    return out


def _read(path: str) -> dict:
    with open(path) as f:
        raw = json.load(f)
    if not isinstance(raw, dict):
        raise ValueError("not a JSON object")
    return raw


def remember_good() -> None:
    """Refresh the last-good copy if config.json is readable and has changed."""
    try:
        raw = _read(CONFIG_FILE)
        try:
            if _read(LAST_GOOD_FILE) == raw:
                return   # unchanged — avoid an SD card write
        except (OSError, ValueError):
            pass
        write_json(LAST_GOOD_FILE, raw)
    except (OSError, ValueError):
        pass


_reported: set = set()


def _report_once(msg: str) -> None:
    if msg not in _reported:
        _reported.add(msg)
        print(f"[config] {msg}")


def load() -> dict:
    """Load config.json over the defaults, tolerating bad or missing values."""
    raw: dict = {}
    try:
        raw = _read(CONFIG_FILE)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:   # JSONDecodeError is a ValueError
        _report_once(f"config.json is unreadable: {exc}")
        try:
            broken = CONFIG_FILE + ".broken"
            if not os.path.exists(broken):   # keep the hand-edited file for repair
                shutil.copy2(CONFIG_FILE, broken)
        except OSError:
            pass
        try:
            raw = _read(LAST_GOOD_FILE)
            _report_once("using config.last-good.json instead")
        except (OSError, ValueError):
            _report_once("no last-good copy — using defaults")

    problems: list[str] = []
    merged = merge(DEFAULTS, raw, problems)
    for problem in problems:
        _report_once(f"ignoring bad value — {problem}")

    # DISPLAY_ROTATION env var overrides config — useful before config.json exists
    env_rot = os.environ.get("DISPLAY_ROTATION")
    if env_rot is not None:
        try:
            merged["display"]["rotation"] = int(env_rot)
        except ValueError:
            pass

    # Clamp rotation: only 0 and 180 are supported by the framebuffer driver
    merged["display"]["rotation"] = 180 if merged["display"].get("rotation") == 180 else 0

    return merged


def write_atomic(path: str, data: bytes) -> None:
    """Replace a file so that a power cut leaves either the old or the new one, whole."""
    dir_ = os.path.dirname(os.path.abspath(path))
    os.makedirs(dir_, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dir_, suffix=".tmp")   # created 0600
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    # The rename lives in the folder, which has to reach the card as well.
    try:
        dir_fd = os.open(dir_, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass   # not every filesystem allows this; the file itself is safe
    finally:
        os.close(dir_fd)


def write_json(path: str, data: dict) -> None:
    write_atomic(path, json.dumps(data, indent=2).encode())


def save(cfg: dict) -> None:
    """Atomically write config to disk."""
    write_json(CONFIG_FILE, cfg)
    remember_good()


def is_complete(cfg: dict) -> bool:
    """Return True if all required fields are filled."""
    for section, key in _REQUIRED:
        # str() guards against JSON null (None.strip() would crash at startup)
        if not str((cfg.get(section) or {}).get(key) or "").strip():
            return False
    return True


def resolve_font_path(cfg: dict) -> str:
    """Return the first font path that actually exists on this system."""
    candidates = [cfg["fonts"]["path"]] + cfg["fonts"]["fallback_paths"]
    for path in candidates:
        if os.path.exists(path):
            return path
    return candidates[0]  # caller will handle missing font gracefully
