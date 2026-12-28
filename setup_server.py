"""Embedded HTTP server for web-based configuration and WiFi management."""
from __future__ import annotations

import base64
import copy
import email.parser
import hashlib
import hmac
import html
import io
import json
import mimetypes
import os
import re
import secrets
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import config as cfg_module
import requests

from demo_pages import DEMO_PAGES
from now_playing import TryLater, navidrome_call, navidrome_url

_BASE = os.path.dirname(os.path.abspath(__file__))
_SETUP_HTML = os.path.join(_BASE, "setup", "index.html")
_CUSTOM_IMAGES_DIR = os.path.join(_BASE, "custom_images")
_ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".bmp"}
_EDITOR_DIR  = os.path.join(_BASE, "editor")
_ICONS_DIR   = os.path.join(_BASE, "icons")
_LAYOUT_FILE = os.path.join(_BASE, "work_layout.json")

# Event signalled when user saves a valid config via the web UI
config_saved = threading.Event()

# Requests run in parallel, so every load → change → save of config.json holds this.
_config_lock = threading.RLock()

# Secret fields are masked in GET /api/config responses (the server binds to the
# LAN with no auth). When the client posts the sentinel back, it means the user
# didn't change the field, so the previously-saved value is preserved.
_SECRET_SENTINEL = "__SAVED__"
_SECRET_PATHS = (
    ("wifi", "password"),
    ("api_keys", "tomtom"),
    ("spotify", "client_secret"),
    ("spotify", "refresh_token"),
    ("navidrome", "password"),
)


def _mask_secrets(cfg: dict) -> dict:
    """Return a deep copy of cfg with non-empty secret fields replaced by a sentinel."""
    out = copy.deepcopy(cfg)
    for section, key in _SECRET_PATHS:
        sec = out.get(section)
        if isinstance(sec, dict) and str(sec.get(key, "") or "").strip():
            sec[key] = _SECRET_SENTINEL
    return out


def _strip_secret_sentinels(incoming: dict) -> None:
    """Drop secret fields from POSTed config when they equal the sentinel, so the
    merge keeps the previously-saved value instead of overwriting it with the mask."""
    for section, key in _SECRET_PATHS:
        sec = incoming.get(section)
        if isinstance(sec, dict) and sec.get(key) == _SECRET_SENTINEL:
            sec.pop(key, None)


# ── Authentication ────────────────────────────────────────────────────────────────────
#
# The setup server binds to 0.0.0.0 and exposes config, WiFi control and other
# system endpoints, so it must not be an open door on a Tailscale/LAN network.
# A single shared password gates everything; a successful login issues a signed,
# stateless session cookie valid for `auth.session_days` (default 7). The cookie
# is HMAC-signed with `auth.session_secret`, which is rotated whenever the
# password changes — so changing the password invalidates every existing session.
#
# No Secure flag is set on the cookie because the server speaks plain HTTP; the
# transport is expected to be protected by Tailscale (WireGuard) or a trusted LAN.

_SESSION_COOKIE = "wp_session"
_PBKDF2_ITERS = 200_000
_MIN_PASSWORD_LEN = 8

# Endpoints reachable without a valid session (login flow + OAuth callback, which
# is hit by a cross-origin redirect from Spotify and carries a single-use code).
_PUBLIC_PATHS = frozenset({
    "/login", "/api/auth/login", "/api/auth/status", "/spotify/callback",
})

# Basic per-IP brute-force throttle for the login endpoint.
_login_lock = threading.Lock()
_login_fails: dict = {}            # ip -> [count, window_start_ts]
_LOGIN_MAX = 8
_LOGIN_WINDOW = 300               # seconds


def _hash_password(password: str, salt_hex: str, iters: int) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(salt_hex), iters).hex()


def _password_set(cfg: dict) -> bool:
    a = cfg.get("auth") or {}
    return bool(a.get("password_hash") and a.get("salt"))


def _verify_password(cfg: dict, password: str) -> bool:
    a = cfg.get("auth") or {}
    if not _password_set(cfg) or not password:
        return False
    try:
        calc = _hash_password(password, a["salt"], int(a.get("iterations") or _PBKDF2_ITERS))
    except Exception:
        return False
    return hmac.compare_digest(calc, str(a.get("password_hash", "")))


def _make_session_token(cfg: dict) -> str:
    a = cfg.get("auth") or {}
    secret = str(a.get("session_secret") or "")
    days = int(a.get("session_days") or 7)
    exp = int(time.time()) + days * 86400
    sig = hmac.new(secret.encode(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def _valid_session_token(cfg: dict, token: str) -> bool:
    a = cfg.get("auth") or {}
    secret = str(a.get("session_secret") or "")
    if not secret or not token:
        return False
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return False
    if exp < time.time():
        return False
    good = hmac.new(secret.encode(), exp_s.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(good, sig)


def _session_max_age(cfg: dict) -> int:
    return int((cfg.get("auth") or {}).get("session_days") or 7) * 86400


def _login_attempt(ip: str) -> bool:
    """Count a login attempt; False if this address has used up its allowance.

    Counted before the password is checked, so parallel requests can't all slip
    in under the limit. A successful login clears the count.
    """
    now = time.time()
    with _login_lock:
        rec = _login_fails.get(ip)
        if not rec or now - rec[1] > _LOGIN_WINDOW:
            rec = _login_fails[ip] = [0, now]
        if rec[0] >= _LOGIN_MAX:
            return False
        rec[0] += 1
        return True


def _login_reset(ip: str) -> None:
    with _login_lock:
        _login_fails.pop(ip, None)


_LOGIN_PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Sign in · work-pi</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;display:flex;
min-height:100vh;align-items:center;justify-content:center;margin:0}
form{background:#1b1b1b;padding:32px;border-radius:14px;width:300px;box-shadow:0 8px 40px #000}
h2{color:#1db954;margin:0 0 18px}
input{width:100%;box-sizing:border-box;padding:11px;margin:6px 0 14px;border-radius:8px;
border:1px solid #333;background:#0e0e0e;color:#eee;font-size:15px}
button{width:100%;padding:12px;border:0;border-radius:8px;background:#1db954;color:#000;
font-weight:600;font-size:15px;cursor:pointer}
.err{color:#ff6b6b;font-size:13px;min-height:18px;margin-top:6px}
.hint{color:#888;font-size:12px;margin-top:14px;text-align:center}
</style></head><body>
<form id=f onsubmit="return false">
<h2>work-pi setup</h2>
<input type=password id=pw placeholder="Password" autofocus autocomplete=current-password>
<button id=go>Sign in</button>
<div class=err id=err></div>
<div class=hint>Stays signed in for up to a week on this device.</div>
</form>
<script>
const go=document.getElementById('go'),pw=document.getElementById('pw'),err=document.getElementById('err');
async function submit(){
  err.textContent='';go.disabled=true;
  try{
    const r=await fetch('/api/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({password:pw.value})});
    if(r.ok){location.href='/';return;}
    const d=await r.json().catch(()=>({}));
    err.textContent=d.error||(r.status===429?'Too many attempts. Wait a few minutes.':'Incorrect password');
  }catch(e){err.textContent='Network error';}
  go.disabled=false;pw.select();
}
go.addEventListener('click',submit);
pw.addEventListener('keydown',e=>{if(e.key==='Enter')submit();});
</script></body></html>"""


def _get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass


def _in_cgnat(ip: str) -> bool:
    """True if ip is in 100.64.0.0/10 — the CGNAT range Tailscale assigns."""
    try:
        a, b = (int(x) for x in ip.split(".")[:2])
    except (ValueError, IndexError):
        return False
    return a == 100 and 64 <= b <= 127


def _tailscale_ip() -> str | None:
    """Best-effort lookup of this node's Tailscale IPv4, or None if not up."""
    # Canonical source: the tailscale CLI.
    try:
        r = subprocess.run(["tailscale", "ip", "-4"],
                           capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            ip = line.strip()
            if _in_cgnat(ip):
                return ip
    except Exception:
        pass
    # Fallback: scan interface addresses for the CGNAT range (covers setups
    # where the CLI isn't on PATH but the tailscale0 interface is up).
    try:
        r = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                           capture_output=True, text=True, timeout=5)
        for line in r.stdout.splitlines():
            parts = line.split()
            if "inet" in parts:
                ip = parts[parts.index("inet") + 1].split("/")[0]
                if _in_cgnat(ip):
                    return ip
    except Exception:
        pass
    return None


def _resolve_bind(mode: str, quiet: bool = False) -> tuple:
    """Map a setup_bind setting to (host, human_description).

    'all'       → 0.0.0.0   (LAN + Tailscale + everything; original behaviour)
    'tailscale' → the node's Tailscale IP only (not reachable from the LAN)
    'localhost' → 127.0.0.1 (on-device only)
    <ip>        → that exact address

    'tailscale' fails safe: if no Tailscale address is found it binds to
    localhost rather than silently falling back to LAN-wide exposure.
    """
    m = (mode or "all").strip().lower()
    if m in ("", "all", "0.0.0.0", "any"):
        return "0.0.0.0", "all interfaces (LAN + Tailscale)"
    if m in ("localhost", "loopback", "127.0.0.1"):
        return "127.0.0.1", "localhost only"
    if m == "tailscale":
        ip = _tailscale_ip()
        if ip:
            return ip, f"Tailscale only ({ip})"
        if not quiet:
            print("[setup] WARNING: setup_bind=tailscale but no Tailscale IP found yet; "
                  "using localhost until there is one.")
        return "127.0.0.1", "Tailscale unavailable — localhost only"
    return mode, f"custom address ({mode})"


# ── WiFi helpers (nmcli) ──────────────────────────────────────────────────────────────

_NM_UNMANAGED_CONF = "/etc/NetworkManager/conf.d/99-unmanaged-wifi.conf"


def _remove_unmanaged_override():
    """Delete the install-time NM unmanaged override so NM manages WiFi going forward."""
    try:
        if os.path.exists(_NM_UNMANAGED_CONF):
            os.remove(_NM_UNMANAGED_CONF)
            subprocess.run(["systemctl", "reload", "NetworkManager"],
                           capture_output=True, timeout=10)
    except Exception as exc:
        print(f"[setup] could not remove unmanaged override: {exc}")


def _nmcli_fields(line: str) -> list[str]:
    """Split a line of `nmcli -t` output; ':' inside a value is escaped as '\\:'."""
    return [re.sub(r"\\(.)", r"\1", f) for f in re.split(r"(?<!\\):", line)]


def _wifi_scan() -> list[dict]:
    """Return available WiFi networks via nmcli."""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "--rescan", "yes"],
            capture_output=True, text=True, timeout=15,
        )
        networks = []
        seen = set()
        for line in result.stdout.splitlines():
            parts = _nmcli_fields(line)
            if len(parts) >= 3:
                ssid     = parts[0].strip()
                signal   = parts[1].strip()
                security = parts[2].strip()
                if ssid and ssid not in seen:
                    seen.add(ssid)
                    networks.append({
                        "ssid":     ssid,
                        "signal":   int(signal) if signal.isdigit() else 0,
                        "security": security or "Open",
                    })
        networks.sort(key=lambda n: -n["signal"])
        return networks
    except Exception as exc:
        return [{"error": str(exc)}]


def _wifi_connect(ssid: str, password: str) -> dict:
    """Connect to a WiFi network via nmcli."""
    try:
        cmd = ["nmcli", "device", "wifi", "connect", ssid]
        if password:
            cmd += ["password", password]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return {"status": "connected", "ssid": ssid}
        return {"status": "error", "message": result.stderr.strip() or result.stdout.strip()}
    except Exception as exc:
        return {"status": "error", "message": str(exc)}


def _wifi_status() -> dict:
    """Return current WiFi connection status."""
    try:
        result = subprocess.run(
            ["nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list"],
            capture_output=True, text=True, timeout=5,
        )
        for line in result.stdout.splitlines():
            parts = _nmcli_fields(line)
            if len(parts) >= 2 and parts[0] == "yes" and parts[1].strip():
                return {"status": "connected", "ssid": parts[1].strip()}
        return {"status": "disconnected"}
    except Exception as exc:
        return {"status": "unknown", "message": str(exc)}


# ── Editor preview ──────────────────────────────────────────────────────────────────

def _render_preview(page_name: str, posted_layout: dict,
                    icon: str | None, scale: int) -> tuple:
    """Build a demo page dict, render with PIL, return (PNG bytes, line_centers)."""
    from page_layout import apply_layout_overrides
    from render import render_page_pil
    from PIL import Image

    layout = apply_layout_overrides(posted_layout)

    try:
        cfg = cfg_module.load()
        layout["font"]["path"] = cfg_module.resolve_font_path(cfg)
    except Exception:
        pass

    if page_name == "clock":
        from pages import build_clock_page
        page = build_clock_page()
    elif page_name in DEMO_PAGES:
        page = copy.deepcopy(DEMO_PAGES[page_name])
    else:
        page = {"_name": page_name, "title": page_name.title(), "lines": []}

    if icon:
        page["weather_icon"] = icon

    info: dict = {}
    img = render_page_pil(page, layout, _out=info)
    if scale > 1:
        resample = getattr(Image, "Resampling", Image).NEAREST
        img = img.resize((img.width * scale, img.height * scale), resample)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), info.get("line_centers")


# ── Spotify OAuth ───────────────────────────────────────────────────────────────────

def _spotify_redirect_uri(cfg: dict) -> str:
    # Must be the loopback literal: Spotify only allows plain HTTP for 127.0.0.1.
    return f"http://127.0.0.1:{cfg.get('setup_port', 8080)}/spotify/callback"


def _spotify_exchange_code(code: str) -> None:
    """Swap an authorization code for a refresh token and save it. Raises on failure."""
    cfg = cfg_module.load()
    sp  = cfg["spotify"]
    creds = base64.b64encode(
        f"{sp['client_id'].strip()}:{sp['client_secret'].strip()}".encode()).decode()
    req = urllib.request.Request(
        "https://accounts.spotify.com/api/token",
        data=urllib.parse.urlencode({
            "grant_type":   "authorization_code",
            "code":         code,
            "redirect_uri": _spotify_redirect_uri(cfg),
        }).encode(),
        headers={"Authorization": f"Basic {creds}",
                 "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        tokens = json.loads(resp.read())
    with _config_lock:
        cfg = cfg_module.load()
        cfg["spotify"]["refresh_token"] = tokens["refresh_token"]
        cfg_module.save(cfg)


# ── Request helpers ─────────────────────────────────────────────────────────────────

def _get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "work-pi-dashboard/1.0"})
    with urllib.request.urlopen(req, timeout=6) as resp:
        return json.loads(resp.read())


def _geocode(query: str) -> dict | None:
    """Look up a place name. Returns lat/lon/display_name and, if known, timezone."""
    found = _get_json("https://nominatim.openstreetmap.org/search"
                      f"?format=json&q={urllib.parse.quote(query)}&limit=1")
    if not found:
        return None
    place = {"lat": float(found[0]["lat"]), "lon": float(found[0]["lon"]),
             "display_name": found[0].get("display_name", "")}
    try:
        zone = _get_json("https://timeapi.io/api/timezone/coordinate"
                         f"?latitude={place['lat']}&longitude={place['lon']}").get("timeZone")
        if zone:
            place["timezone"] = zone
    except Exception:
        pass   # the user can still pick the time zone by hand
    return place


def _screenshot(display: dict) -> bytes:
    """What the framebuffer is showing now, as an upright PNG."""
    from PIL import Image
    W, H = display["width"], display["height"]
    with open(display["framebuffer"], "rb") as f:
        raw = f.read(W * H * 2)
    pixels = (lo | hi << 8 for lo, hi in zip(raw[::2], raw[1::2]))
    img = Image.new("RGB", (W, H))
    img.putdata([((p >> 8) & 0xF8, (p >> 3) & 0xFC, (p << 3) & 0xF8) for p in pixels])
    if display.get("rotation", 0) == 180:
        img = img.rotate(180)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _uploaded_file(content_type: str, body: bytes) -> tuple[str, bytes]:
    """(file name, contents) of the form's `image` field, or ("", b"")."""
    message = email.parser.BytesParser().parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + body)
    for part in message.walk():
        if part.get_param("name", header="Content-Disposition") == "image":
            # Leading dots would hide the file from the display and the list
            name = os.path.basename(part.get_filename() or "").lstrip(".")
            return name, part.get_payload(decode=True) or b""
    return "", b""


# ── HTTP handler ────────────────────────────────────────────────────────────────────

class SetupHandler(BaseHTTPRequestHandler):
    timeout = 30   # drop connections that go quiet (browsers open spare ones)

    def log_message(self, fmt, *args):
        print(f"[setup] {self.address_string()} {fmt % args}")

    def _send_json(self, data: dict, status: int = 200, set_cookie: str = None):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        if set_cookie:
            self.send_header("Set-Cookie", set_cookie)
        self.end_headers()
        self.wfile.write(body)

    # ── auth helpers ──────────────────────────────────────────────────────────
    def _cookies(self) -> dict:
        jar = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                jar[k] = v
        return jar

    def _is_authed(self, cfg: dict) -> bool:
        # No password configured yet → leave the server open so first-run setup
        # (including setting the password) is possible.
        if not _password_set(cfg):
            return True
        return _valid_session_token(cfg, self._cookies().get(_SESSION_COOKIE, ""))

    def _gate(self, path: str) -> bool:
        """Return True if the request may proceed; otherwise emit a 401/redirect."""
        if path in _PUBLIC_PATHS:
            return True
        if self._is_authed(cfg_module.load()):
            return True
        # API/asset calls get a clean 401; browser page loads get redirected.
        if path.startswith("/api/") or path.startswith("/work/") or path.startswith("/spotify/"):
            self._send_json({"error": "auth required"}, 401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
        return False

    def _session_cookie(self, cfg: dict) -> str:
        return (f"{_SESSION_COOKIE}={_make_session_token(cfg)}; HttpOnly; "
                f"SameSite=Lax; Path=/; Max-Age={_session_max_age(cfg)}")

    def _send_html_str(self, content: str, status: int = 200):
        body = f"<!doctype html><html><head><meta charset=utf-8><style>body{{font-family:sans-serif;padding:40px;background:#111;color:#eee}}h2{{color:#1db954}}</style></head><body>{content}</body></html>".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html_page(self, content: str, status: int = 200):
        body = content.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path: str):
        try:
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except FileNotFoundError:
            self.send_error(404, "Setup UI not found")

    def _send_file(self, abs_path: str, root: str = _BASE):
        # Confine the resolved path to `root` so `..` traversal can't escape the
        # served directory (e.g. /editor/../config.json reaching secrets).
        real      = os.path.realpath(abs_path)
        root_real = os.path.realpath(root)
        if real != root_real and not real.startswith(root_real + os.sep):
            self.send_response(403); self.end_headers(); return
        abs_path = real
        if not os.path.isfile(abs_path):
            self.send_error(404); return
        mime, _ = mimetypes.guess_type(abs_path)
        mime = mime or "application/octet-stream"
        with open(abs_path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # Largest legitimate body is a custom-image upload; cap well below what
    # could exhaust the Pi's 512 MB of RAM (body is buffered in full).
    _MAX_BODY_BYTES = 8 * 1024 * 1024

    def _read_body(self, limit: int) -> bytes | None:
        """Read the request body, or send a 413 and return None if oversized."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > limit:
            self._send_json({"error": "Request body too large"}, 413)
            return None
        return self.rfile.read(length) if length > 0 else b""

    def _send_icon(self, icon_name: str):
        """Render a weather-icon thumbnail PNG (used by the layout editor picker)."""
        try:
            from PIL import Image, ImageDraw
            from weather_icons import draw_weather_icon
            SIZE = 48
            img = Image.new("RGB", (SIZE, SIZE), (18, 18, 18))
            draw = ImageDraw.Draw(img)
            draw_weather_icon(img, draw, icon_name, SIZE // 2, SIZE // 2, SIZE // 2 - 3)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png = buf.getvalue()
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)
            return
        self._send_png(png, cache="max-age=3600")

    def _query(self, name: str) -> str:
        """First value of a query-string parameter, or ""."""
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        return (query.get(name) or [""])[0]

    def _json_object(self, body: bytes) -> dict | None:
        """Parse a JSON object. Answers 400 and returns None if it isn't one."""
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            self._send_json({"error": "Invalid JSON"}, 400)
            return None
        return data

    def _send_png(self, png: bytes, cache: str = "no-cache", extra: dict | None = None) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(png)))
        self.send_header("Cache-Control", cache)
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(png)

    # ── routing ───────────────────────────────────────────────────────────────
    # Exact paths first, then prefixes in order. Prefix handlers get the rest of
    # the path; POST handlers get the request body.
    _GET = {
        "/": "_get_setup_page",
        "/setup": "_get_setup_page",
        "/login": "_get_login_page",
        "/api/auth/status": "_get_auth_status",
        "/api/config": "_get_config",
        "/api/wifi/scan": "_get_wifi_scan",
        "/api/wifi/status": "_get_wifi_status",
        "/api/local_ip": "_get_local_ip",
        "/api/custom-images": "_get_custom_images",
        "/api/geocode": "_get_geocode",
        "/api/screenshot": "_get_screenshot",
        "/api/spotify/redirect-uri": "_get_spotify_redirect_uri",
        "/api/spotify/status": "_get_spotify_status",
        "/api/spotify/auth-url": "_get_spotify_auth_url",
        "/spotify/callback": "_get_spotify_callback",
        "/work/layout": "_get_layout",
        "/editor": "_get_editor",
        "/editor/": "_get_editor",
        "/editor/work": "_get_editor",
        "/editor/work/": "_get_editor",
    }
    _GET_PREFIX = (
        ("/work/editor/", "_get_editor_asset"),
        ("/editor/", "_get_editor_file"),
        ("/icons/", "_get_icon_file"),
        ("/work/icon/", "_get_weather_icon"),
    )
    _POST = {
        "/api/auth/login": "_post_login",
        "/api/auth/logout": "_post_logout",
        "/api/auth/set-password": "_post_set_password",
        "/api/config": "_post_config",
        "/api/spotify/exchange-code": "_post_spotify_code",
        "/api/navidrome/test": "_post_navidrome_test",
        "/api/wifi/connect": "_post_wifi_connect",
        "/api/upload-image": "_post_upload_image",
        "/api/delete-image": "_post_delete_image",
        "/work/layout/save": "_post_layout",
    }
    _POST_PREFIX = (
        ("/work/preview/", "_post_preview"),
    )

    def _dispatch(self, exact: dict, prefixes: tuple, path: str, *args) -> None:
        if path in exact:
            getattr(self, exact[path])(*args)
            return
        for prefix, method in prefixes:
            if path.startswith(prefix):
                getattr(self, method)(path[len(prefix):], *args)
                return
        self.send_error(404)

    def do_GET(self):
        path = self.path.split("?")[0]
        if self._gate(path):
            self._dispatch(self._GET, self._GET_PREFIX, path)

    def do_POST(self):
        path = self.path.split("?")[0]
        if not self._gate(path):
            return
        # Anyone can reach the login endpoint, so don't buffer megabytes for it
        body = self._read_body(4096 if path in _PUBLIC_PATHS else self._MAX_BODY_BYTES)
        if body is not None:   # None = oversized, 413 already sent
            self._dispatch(self._POST, self._POST_PREFIX, path, body)

    def do_OPTIONS(self):
        # The setup UI is served same-origin, so no cross-origin access is granted.
        # Combined with SameSite=Lax session cookies this blocks CSRF from other sites.
        self.send_response(204)
        self.send_header("Allow", "GET, POST, OPTIONS")
        self.end_headers()

    # ── GET ───────────────────────────────────────────────────────────────────

    def _get_login_page(self) -> None:
        cfg = cfg_module.load()
        # Nothing to log into until a password exists, and an existing session
        # shouldn't see the login form — bounce both straight to the app.
        if not _password_set(cfg) or self._is_authed(cfg):
            self.send_response(302); self.send_header("Location", "/"); self.end_headers()
        else:
            self._send_html_page(_LOGIN_PAGE)

    def _get_setup_page(self) -> None:
        self._send_html(_SETUP_HTML)

    def _get_auth_status(self) -> None:
        cfg = cfg_module.load()
        self._send_json({"password_set": _password_set(cfg),
                         "authed": self._is_authed(cfg)})

    def _get_config(self) -> None:
        cfg = _mask_secrets(cfg_module.load())
        cfg.pop("auth", None)   # never expose password hash / session secret
        self._send_json(cfg)

    def _get_wifi_scan(self) -> None:
        self._send_json({"networks": _wifi_scan()})

    def _get_wifi_status(self) -> None:
        self._send_json(_wifi_status())

    def _get_local_ip(self) -> None:
        self._send_json({"ip": _get_local_ip()})

    def _get_custom_images(self) -> None:
        filenames = []
        if os.path.isdir(_CUSTOM_IMAGES_DIR):
            for fname in sorted(os.listdir(_CUSTOM_IMAGES_DIR)):
                ext = os.path.splitext(fname)[1].lower()
                if ext in _ALLOWED_IMAGE_EXTS:
                    filenames.append(fname)
        self._send_json({"images": filenames})

    def _get_geocode(self) -> None:
        q = self._query("q").strip()
        if not q:
            self._send_json({"error": "q parameter required"}, 400)
            return
        try:
            place = _geocode(q)
        except Exception as exc:
            self._send_json({"error": str(exc)}, 502)
            return
        if place is None:
            self._send_json({"error": "Location not found"}, 404)
        else:
            self._send_json(place)

    def _get_editor(self) -> None:
        self._send_file(os.path.join(_EDITOR_DIR, "work", "index.html"), _EDITOR_DIR)

    def _get_editor_asset(self, rel: str) -> None:
        self._send_file(os.path.join(_EDITOR_DIR, "work", rel), _EDITOR_DIR)

    def _get_editor_file(self, rel: str) -> None:
        self._send_file(os.path.join(_EDITOR_DIR, rel), _EDITOR_DIR)

    def _get_icon_file(self, rel: str) -> None:
        self._send_file(os.path.join(_ICONS_DIR, rel), _ICONS_DIR)

    def _get_weather_icon(self, rel: str) -> None:
        self._send_icon(rel)

    def _get_screenshot(self) -> None:
        try:
            self._send_png(_screenshot(cfg_module.load()["display"]))
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)

    def _get_layout(self) -> None:
        from page_layout import apply_layout_overrides
        try:
            with open(_LAYOUT_FILE) as f:
                merged = apply_layout_overrides(json.load(f))
        except (OSError, ValueError):
            merged = apply_layout_overrides({})
        self._send_json(merged)

    def _get_spotify_redirect_uri(self) -> None:
        cfg  = cfg_module.load()
        self._send_json({"redirect_uri": _spotify_redirect_uri(cfg)})

    def _get_spotify_status(self) -> None:
        cfg = cfg_module.load()
        sp  = cfg.get("spotify") or {}
        connected = bool(sp.get("refresh_token", "").strip())
        self._send_json({"connected": connected,
                         "has_credentials": bool(sp.get("client_id") and sp.get("client_secret"))})

    def _get_spotify_auth_url(self) -> None:
        cfg = cfg_module.load()
        sp  = cfg.get("spotify") or {}
        client_id = sp.get("client_id", "").strip()
        if not client_id:
            self._send_json({"error": "client_id not set"}, 400)
            return
        redirect_uri = _spotify_redirect_uri(cfg)
        params = urllib.parse.urlencode({
            "client_id":     client_id,
            "response_type": "code",
            "redirect_uri":  redirect_uri,
            "scope":         "user-read-currently-playing user-read-playback-state",
        })
        self._send_json({"auth_url": f"https://accounts.spotify.com/authorize?{params}",
                         "redirect_uri": redirect_uri})

    def _get_spotify_callback(self) -> None:
        code = self._query("code")
        err  = self._query("error")
        if err or not code:
            self._send_html_str(
                f"<h2>Spotify auth failed</h2><p>{html.escape(err or 'No code')}</p><p>Close this tab and try again.</p>")
            return
        try:
            _spotify_exchange_code(code)
            self._send_html_str(
                "<h2 style='color:#1db954'>&#x2713; Spotify connected!</h2>"
                "<p>Your account is linked. You can close this tab.</p>"
                "<script>setTimeout(()=>window.close(),2000)</script>")
        except Exception as exc:
            self._send_html_str(
                f"<h2>Token exchange failed</h2><pre>{html.escape(str(exc))}</pre><p>Close this tab and try again.</p>")

    # ── POST ──────────────────────────────────────────────────────────────────

    def _post_login(self, body: bytes) -> None:
        ip = self.client_address[0]
        if not _login_attempt(ip):
            self._send_json({"error": "Too many attempts"}, 429)
            return
        data = self._json_object(body)
        if data is None:
            return
        password = str(data.get("password") or "")
        cfg = cfg_module.load()
        if not _password_set(cfg):
            self._send_json({"error": "No password configured"}, 400)
            return
        if _verify_password(cfg, password):
            _login_reset(ip)
            self._send_json({"status": "ok"}, set_cookie=self._session_cookie(cfg))
        else:
            self._send_json({"error": "Incorrect password"}, 401)

    def _post_logout(self, _body) -> None:
        self._send_json(
            {"status": "ok"},
            set_cookie=f"{_SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0")

    def _post_set_password(self, body: bytes) -> None:
        data = self._json_object(body)
        if data is None:
            return
        new = str(data.get("new", ""))
        current = str(data.get("current", ""))
        with _config_lock:
            cfg = cfg_module.load()
            # Changing an existing password requires the current one (a stolen
            # session alone shouldn't be enough to lock the owner out).
            if _password_set(cfg) and not _verify_password(cfg, current):
                self._send_json({"error": "Current password is incorrect"}, 403)
                return
            if len(new) < _MIN_PASSWORD_LEN:
                self._send_json(
                    {"error": f"Password must be at least {_MIN_PASSWORD_LEN} characters"}, 400)
                return
            salt = secrets.token_hex(16)
            cfg.setdefault("auth", {})
            cfg["auth"]["salt"] = salt
            cfg["auth"]["iterations"] = _PBKDF2_ITERS
            cfg["auth"]["password_hash"] = _hash_password(new, salt, _PBKDF2_ITERS)
            # Rotate the signing secret so all previously issued sessions are killed.
            cfg["auth"]["session_secret"] = secrets.token_hex(32)
            cfg["auth"].setdefault("session_days", 7)
            cfg_module.save(cfg)
        # Re-issue a fresh cookie so the caller stays signed in.
        self._send_json({"status": "ok"}, set_cookie=self._session_cookie(cfg))

    def _post_config(self, body: bytes) -> None:
        incoming = self._json_object(body)
        if incoming is None:
            return
        incoming.pop("auth", None)   # auth is managed only via /api/auth/*
        _strip_secret_sentinels(incoming)
        with _config_lock:
            problems: list[str] = []
            current = cfg_module.merge(cfg_module.load(), incoming, problems)
            if problems:
                self._send_json({"error": "Not saved — " + "; ".join(problems)}, 400)
                return
            cfg_module.save(current)
        complete = cfg_module.is_complete(current)
        # Sync Pi system timezone to match configured timezone
        tz_synced = False
        tz = current.get("location", {}).get("timezone", "").strip()
        if tz:
            try:
                r = subprocess.run(
                    ["timedatectl", "set-timezone", tz],
                    capture_output=True, timeout=5)
                tz_synced = r.returncode == 0
            except Exception:
                pass
        self._send_json({"status": "saved", "complete": complete, "tz_synced": tz_synced})
        # Make sure the full response reaches the browser before anything
        # waiting on config_saved (e.g. the live-apply restart watcher) can
        # tear the process down mid-flush — otherwise the client sees the
        # connection reset and reports a spurious "Save failed".
        try:
            self.wfile.flush()
        except Exception:
            pass
        if complete:
            config_saved.set()

    def _post_spotify_code(self, body: bytes) -> None:
        data = self._json_object(body)
        if data is None:
            return
        code = str(data.get("code") or "").strip()
        if not code:
            self._send_json({"error": "code required"}, 400)
            return
        try:
            _spotify_exchange_code(code)
            self._send_json({"status": "connected"})
        except Exception as exc:
            self._send_json({"error": str(exc)}, 500)

    def _post_navidrome_test(self, body: bytes) -> None:
        data = self._json_object(body)
        if data is None:
            return
        url, username, password = (str(data.get(k) or "") for k in ("url", "username", "password"))
        if password == _SECRET_SENTINEL:
            saved = cfg_module.load()["navidrome"]
            if navidrome_url(url) != navidrome_url(saved["url"]):
                # Don't try the saved password on a different server
                self._send_json({"error": "Enter the password again for this address"}, 400)
                return
            password = saved["password"]
        if not (url.strip() and username.strip() and password):
            self._send_json({"error": "Enter the address, username and password"}, 400)
            return
        try:
            navidrome_call(url, username, password, "ping")
        except requests.exceptions.HTTPError as exc:
            error = f"That address isn't a Navidrome server (HTTP {exc.response.status_code})"
        except requests.exceptions.SSLError:
            error = "Secure connection failed — check the certificate, or use http://"
        except (requests.exceptions.RequestException, ValueError):
            error = "Can't reach that address from the Pi"
        except TryLater:
            error = "Wrong username or password"
        except RuntimeError as exc:
            error = str(exc)
        else:
            self._send_json({"status": "ok"})
            return
        self._send_json({"error": error}, 502)

    def _post_wifi_connect(self, body: bytes) -> None:
        data = self._json_object(body)
        if data is None:
            return
        ssid     = str(data.get("ssid") or "").strip()
        password = str(data.get("password") or "")
        if not ssid:
            self._send_json({"error": "ssid required"}, 400)
            return
        result = _wifi_connect(ssid, password)
        if result.get("status") == "connected":
            try:
                with _config_lock:
                    current = cfg_module.load()
                    current["wifi"]["ssid"]     = ssid
                    current["wifi"]["password"] = password
                    cfg_module.save(current)
            except Exception:
                pass
            _remove_unmanaged_override()
        self._send_json(result)

    def _post_upload_image(self, body: bytes) -> None:
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self._send_json({"error": "multipart/form-data required"}, 400)
            return
        file_name, file_data = _uploaded_file(content_type, body)
        if not file_data or not file_name:
            self._send_json({"error": "No image file in request"}, 400)
            return
        ext = os.path.splitext(file_name)[1].lower()
        if ext not in _ALLOWED_IMAGE_EXTS:
            self._send_json({"error": f"Unsupported file type: {ext}"}, 400)
            return
        try:
            from PIL import Image
            with Image.open(io.BytesIO(file_data)) as probe:
                probe.verify()
        except Exception:
            self._send_json({"error": "That file isn't a readable image"}, 400)
            return
        os.makedirs(_CUSTOM_IMAGES_DIR, exist_ok=True)
        # Write then rename, so the display never picks up half a file
        fd, tmp = tempfile.mkstemp(dir=_CUSTOM_IMAGES_DIR, suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(file_data)
        os.replace(tmp, os.path.join(_CUSTOM_IMAGES_DIR, file_name))
        self._send_json({"status": "saved", "filename": file_name})

    def _post_delete_image(self, body: bytes) -> None:
        data = self._json_object(body)
        if data is None:
            return
        filename = str(data.get("filename") or "")
        if not filename or os.sep in filename or filename.startswith("."):
            self._send_json({"error": "Invalid filename"}, 400)
            return
        target = os.path.join(_CUSTOM_IMAGES_DIR, filename)
        if not os.path.normpath(target).startswith(os.path.normpath(_CUSTOM_IMAGES_DIR)):
            self._send_json({"error": "Invalid filename"}, 400)
            return
        if not os.path.isfile(target):
            self._send_json({"error": "File not found"}, 404)
            return
        os.remove(target)
        self._send_json({"status": "deleted", "filename": filename})

    def _post_layout(self, body: bytes) -> None:
        data = self._json_object(body)
        if data is None:
            return
        if not data:
            self._send_json({"error": "Empty layout"}, 400)
            return
        dir_ = os.path.dirname(os.path.abspath(_LAYOUT_FILE))
        os.makedirs(dir_, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dir_, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, _LAYOUT_FILE)
        except Exception as exc:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            self._send_json({"error": str(exc)}, 500)
            return
        try:
            from render import invalidate_layout_cache
            invalidate_layout_cache()
        except Exception:
            pass
        self._send_json({"ok": True})

    def _post_preview(self, page_name: str, body: bytes) -> None:
        try:
            scale = max(1, min(4, int(self._query("scale") or 1)))
        except ValueError:
            scale = 1
        icon = self._query("icon") or None
        try:
            posted_layout = json.loads(body) if body else {}
        except json.JSONDecodeError:
            posted_layout = {}
        try:
            png, line_centers = _render_preview(page_name, posted_layout, icon, scale)
        except Exception as exc:
            print(f"[preview] {page_name}: {exc}")
            self._send_json({"error": str(exc)}, 500)
            return
        # Exact center-Y the renderer used for each line, so the editor can
        # freeze auto positions without re-deriving the layout math.
        self._send_png(png, extra={"X-Line-Centers": json.dumps(line_centers)}
                       if line_centers is not None else None)


# ── Server lifecycle ────────────────────────────────────────────────────────────────

class _SetupServer(ThreadingHTTPServer):
    daemon_threads      = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer.server_bind does a reverse DNS lookup, which can stall
        # startup for many seconds when the network isn't up yet.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


_server: _SetupServer | None = None
_bound_host = ""
_BIND_RETRY_S = 30


def _advertised_ip() -> str:
    # 0.0.0.0 isn't reachable as such, so show the LAN address instead
    return _get_local_ip() if _bound_host == "0.0.0.0" else _bound_host


def _listen(host: str, port: int, desc: str) -> None:
    global _server, _bound_host
    server = _SetupServer((host, port), SetupHandler)
    _server, _bound_host = server, host
    print(f"[setup] listening on {host}:{port} — {desc}")
    threading.Thread(target=server.serve_forever, daemon=True).start()


def _retry_bind(mode: str, port: int, fallback: _SetupServer) -> None:
    """Move from the localhost fallback to the wanted address once it exists.

    At boot the dashboard usually starts before Tailscale does.
    """
    while _server is fallback:
        time.sleep(_BIND_RETRY_S)
        host, desc = _resolve_bind(mode, quiet=True)
        if host == "127.0.0.1":
            continue
        try:
            _listen(host, port, desc)
        except OSError:
            continue
        fallback.shutdown()
        fallback.server_close()
        return


def start(port: int) -> str:
    """Start the setup HTTP server in a daemon thread.

    Binds according to config `setup_bind` (default 'all'). Returns the address
    to advertise — the bound IP for a specific bind, else the LAN IP. Calling it
    again just returns the current address.
    """
    if _server is not None:
        return _advertised_ip()
    mode = (cfg_module.load().get("setup_bind") or "all")
    host, desc = _resolve_bind(mode)
    try:
        _listen(host, port, desc)
    except OSError as exc:
        # e.g. the chosen address vanished (Tailscale dropped) — fail safe to
        # localhost rather than the whole LAN.
        print(f"[setup] could not bind {host}:{port} ({exc}); using 127.0.0.1")
        host = "127.0.0.1"
        _listen(host, port, "localhost only (bind fallback)")
    if host == "127.0.0.1" and mode.strip().lower() not in ("localhost", "loopback", "127.0.0.1"):
        threading.Thread(target=_retry_bind, args=(mode, port, _server), daemon=True).start()
    return _advertised_ip()


def stop():
    global _server
    if _server:
        _server.shutdown()
        _server.server_close()
        _server = None
