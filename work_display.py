#!/usr/bin/env python3
"""Work dashboard — standalone display driver.

Fetches data directly (no server), renders pages with PIL, and writes
RGB565 frames to the framebuffer. On first run (no config), shows a
setup URL and starts the web config server.
"""
from __future__ import annotations

import glob
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time

# Unbuffered stdout so print() appears immediately in journalctl
sys.stdout.reconfigure(line_buffering=True)

import config as cfg_module
import setup_server
import stats as stats_mod
import touch as touch_mod
from data import (
    CalendarError, DataStore, SpotifyRateLimited,
    fetch_aqi, fetch_calendar, fetch_commute, fetch_spotify, fetch_weather,
    in_commute_window, local_now,
)
from pages import (
    build_setup_page, build_loading_page, build_shutdown_page, build_deploy_page,
    build_deploy_failed_page,
    get_display,
)
from render import (
    load_layout, render_page_rgb565, render_sleep_frame, solid_frame,
    spotify_needs_scroll, spotify_scroll_complete,
    calendar_needs_scroll, calendar_scroll_complete,
    prefetch_spotify_art,
)

_SPOTIFY_SCROLL_TICK = 0.067  # seconds between re-renders (≈15 fps)

# Set True while the Spotify page is on screen; fetch threads back off to avoid GIL spikes
_spotify_page_active: bool = False

_ci_files_cache: dict = {"mtime": -1.0, "files": []}

# Sleep mode: time.monotonic() of the last manual wake
_sleep_woke_at: float = float("-inf")
# Screensaver drift state — position offsets from screen centre and step direction
_sleep_x_off: int = 0
_sleep_y_off: int = 0
_sleep_dx: int    = 20   # px per tick
_sleep_dy: int    = 15

# Gate that fetch threads wait on — cleared while fully asleep, set when awake.
_fetch_gate = threading.Event()
_fetch_gate.set()

# Set by the touch thread on a power-off long-press; the main loop performs the
# actual shutdown so two threads never write the framebuffer concurrently.
_shutdown_req = threading.Event()
_deploy_req   = threading.Event()

# gpiozero closes a Button as soon as it is garbage-collected, so these must
# stay referenced for the life of the process or the button silently dies.
_buttons: list = []
_BUTTON_DEBOUNCE_S = 0.25

_DEPLOY_TIMEOUT_S = 900


def _in_sleep_window(cfg: dict, now_dt) -> bool:
    sc = cfg.get("sleep", {})
    if not sc.get("enabled", False):
        return False
    # All-day sleep days take priority over the hourly window
    all_day = sc.get("all_day_days", [])
    if now_dt.weekday() in all_day:
        return True
    start_h   = sc.get("start_h", 22)
    end_h     = sc.get("end_h", 7)
    days      = sc.get("days", list(range(7)))
    now_h     = now_dt.hour
    overnight = start_h > end_h
    if overnight:
        in_time   = now_h >= start_h or now_h < end_h
        # attribute past-midnight hours to the day the sleep window started
        check_dow = now_dt.weekday() if now_h >= start_h else (now_dt.weekday() - 1) % 7
    else:
        in_time   = start_h <= now_h < end_h
        check_dow = now_dt.weekday()
    return in_time and (check_dow in days)

# ── Framebuffer helpers ───────────────────────────────────────────────────────────────

def _write_frame(data: bytes, fb_path: str):
    try:
        with open(fb_path, "wb") as fb:
            fb.write(data)
    except OSError as exc:
        print(f"[fb] write failed: {exc}")


# ── Shutdown ────────────────────────────────────────────────────────────────────────

def _do_deploy(cfg: dict, layout: dict):
    print("[deploy] starting deploy from stats overlay…")
    fb  = cfg["display"]["framebuffer"]
    rot = cfg["display"].get("rotation", 0)

    frame = render_page_rgb565(build_deploy_page(), layout, rotate_180=(rot == 180))
    _write_frame(frame, fb)

    # Launch the deploy script detached so it survives the 'systemctl restart'
    # it issues at the end.  start_new_session puts it in its own process group
    # so our SIGTERM doesn't propagate to it.
    deploy_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy")
    # Output goes to the journal so a failed deploy can be diagnosed.
    proc = subprocess.Popen(
        ["/bin/bash", deploy_script],
        start_new_session=True,
        stdin=subprocess.DEVNULL,
    )
    # Block until the script finishes (normal path: the script's
    # 'systemctl restart' kills us first and we never return).
    try:
        rc = proc.wait(timeout=_DEPLOY_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGTERM)
        rc = "timeout"
    if rc != 0:
        print(f"[deploy] failed ({rc})")
        _write_frame(render_page_rgb565(build_deploy_failed_page(), layout,
                                        rotate_180=(rot == 180)), fb)
        time.sleep(6)


def _do_shutdown(cfg: dict, layout: dict) -> bool:
    """Power off. Returns False if the shutdown command failed."""
    print("[shutdown] shutting down…")
    W = cfg["display"]["width"]
    H = cfg["display"]["height"]
    fb = cfg["display"]["framebuffer"]
    rot = cfg["display"].get("rotation", 0)

    _write_frame(solid_frame(W, H, (80, 0, 0)), fb)
    time.sleep(1)

    # This frame stays on screen after the Pi halts. We can't signal "safe to
    # unplug" ourselves: the SD card is still being written after this process
    # is stopped. The Pi's activity LED is the only reliable sign.
    frame = render_page_rgb565(build_shutdown_page(), layout, rotate_180=(rot == 180))
    _write_frame(frame, fb)

    rc = subprocess.run(["sudo", "shutdown", "-h", "now"]).returncode
    if rc != 0:
        print(f"[shutdown] command failed ({rc})")
        return False
    time.sleep(120)   # wait for systemd to stop us, leaving the message up
    return True


# ── GPIO buttons ───────────────────────────────────────────────────────────────────

def _start_button_threads(cfg: dict, layout: dict,
                           advance_fn,
                           toggle_stats_fn) -> bool:
    """Wire up GPIO buttons. Returns True if buttons initialised successfully."""
    btn_cfg = cfg.get("buttons", {})
    if not btn_cfg.get("enabled", True):
        return False
    try:
        from gpiozero import Button
        k2 = Button(btn_cfg.get("shutdown_gpio", 23), pull_up=btn_cfg.get("pull_up", True))
        k3 = Button(btn_cfg.get("advance_gpio",  24), pull_up=btn_cfg.get("pull_up", True))

        _buttons[:] = [k2, k3]

        last_press = [0.0]

        def _k2_pressed():
            # Contact bounce arrives as several presses; an even number of
            # them would toggle the overlay straight back off.
            now = time.monotonic()
            if now - last_press[0] >= _BUTTON_DEBOUNCE_S:
                last_press[0] = now
                toggle_stats_fn()

        k2.when_pressed = _k2_pressed

        def _k3_loop():
            while True:
                k3.wait_for_press()
                print("[button] next page")
                advance_fn()
                k3.wait_for_release()
                time.sleep(0.1)

        threading.Thread(target=_k3_loop, daemon=True).start()
        print("[buttons] GPIO buttons active")
        return True
    except Exception as exc:
        print(f"[buttons] GPIO init failed: {exc}")
        return False


# ── Background data fetch threads ──────────────────────────────────────────────────

_POLL_S  = 2     # how often each fetch thread checks whether its data has expired
_RETRY_S = 30    # wait after a failed fetch


def _describe(exc: Exception) -> str:
    """Error text for the log without URLs, which hold the calendar link and API keys."""
    text = re.sub(r"(https?://|url: )\S+", "<url>", str(exc))
    return f"{type(exc).__name__}: {text}"


def _refresh_loop(name: str, cache, fetch, active=lambda: True) -> None:
    """Keep one cache fresh, forever. Runs in its own daemon thread.

    Checks often instead of sleeping for the whole interval, so data refreshes
    promptly after sleep mode or when the commute window opens.
    """
    retry_at = 0.0
    while True:
        _fetch_gate.wait()
        # Back off while the Spotify page animates, to avoid stutter
        if not _spotify_page_active and time.monotonic() >= retry_at:
            try:
                if active() and not cache.fresh():
                    cache.set(fetch())
            except Exception as exc:
                print(f"[{name}] {_describe(exc)}")
                cache.error = str(exc) if isinstance(exc, CalendarError) else "Check network connection"
                retry_at = time.monotonic() + _RETRY_S
        time.sleep(_POLL_S)


def _spotify_loop(store: DataStore) -> None:
    last_key = None
    while True:
        _fetch_gate.wait()
        delay = store.spotify.ttl
        try:
            track = fetch_spotify(store)
            store.spotify.set(track)
            # Only rebuild the display when the track changes. Otherwise the page
            # object stays the same between polls and the render cache stays warm.
            key = tuple((track or {}).get(k) for k in ("track", "artist", "playlist"))
            if key != last_key:
                last_key = key
                store.display.fetched_at = 0
            if track and track.get("art_url"):
                prefetch_spotify_art(track["art_url"])
        except SpotifyRateLimited as exc:
            print(f"[spotify] {exc}")
            delay = max(delay, exc.retry_after)
        except Exception as exc:
            print(f"[spotify] {_describe(exc)}")
        time.sleep(delay)


def _start_fetch_threads(store: DataStore):
    cfg = store.cfg
    loc = cfg["location"]

    def _has_location() -> bool:
        return bool(loc.get("lat") or loc.get("lon"))

    jobs = [
        ("weather",  store.weather,  lambda: fetch_weather(store),  _has_location),
        ("aqi",      store.aqi,      lambda: fetch_aqi(store),      _has_location),
        ("commute",  store.commute,  lambda: fetch_commute(store),  lambda: in_commute_window(cfg)),
        ("calendar", store.calendar, lambda: fetch_calendar(store), lambda: True),
    ]
    for job in jobs:
        threading.Thread(target=_refresh_loop, args=job, daemon=True).start()
    threading.Thread(target=_spotify_loop, args=(store,), daemon=True).start()
    print("[fetch] background threads started")


def _wait_for_first_data(store: DataStore, timeout: float = 45) -> None:
    """Hold the loading screen until weather and calendar have each been tried."""
    loc = store.cfg["location"]
    waiting = [store.calendar]
    if loc.get("lat") or loc.get("lon"):
        waiting.append(store.weather)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(c.attempted() for c in waiting):
            return
        time.sleep(0.5)
    print("[main] first fetch timed out, continuing anyway")


# ── Setup mode ────────────────────────────────────────────────────────────────────

def _run_setup_mode(port: int, layout: dict, cfg: dict):
    """Show setup URL on screen and block until config is saved."""
    fb  = cfg["display"]["framebuffer"]
    rot = cfg["display"].get("rotation", 0)

    # The network is often still coming up when we start, so keep checking the
    # address instead of leaving a wrong "WiFi not connected" on screen.
    shown = None
    while True:
        ip = setup_server.start(port)
        if ip != shown:
            shown = ip
            print(f"[setup] open http://{ip}:{port} to configure")
            _write_frame(render_page_rgb565(build_setup_page(ip, port), layout,
                                            rotate_180=(rot == 180)), fb)
        if setup_server.config_saved.wait(timeout=10):
            break
    print("[setup] config saved — restarting")
    os.execv(sys.executable, [sys.executable] + sys.argv)


# ── Main display loop ───────────────────────────────────────────────────────────────────

def _hide_console_cursor():
    for tty in ("/dev/tty0", "/dev/tty1"):
        try:
            with open(tty, "w") as f:
                f.write("\033[?25l")
        except Exception:
            pass


def _custom_image_pages(cfg: dict) -> list[dict]:
    """Pages for files in custom_images/, if we're inside their display hours."""
    folder = os.path.join(os.path.dirname(os.path.abspath(__file__)), "custom_images")
    try:
        mtime = os.path.getmtime(folder)
    except OSError:
        return []
    ci    = cfg.get("custom_images") or {}
    start = ci.get("display_start_h", 0)
    end   = ci.get("display_end_h", 23)
    hour  = local_now(cfg).hour
    in_window = start <= hour <= end if start <= end else (hour >= start or hour <= end)
    if not in_window:
        return []
    if mtime != _ci_files_cache["mtime"]:
        _ci_files_cache["files"] = [
            f for f in sorted(glob.glob(os.path.join(folder, "*")))
            if os.path.splitext(f)[1].lower() in (".png", ".jpg", ".jpeg", ".bmp")
        ]
        _ci_files_cache["mtime"] = mtime
    return [{"_name": "custom_image", "image_path": f} for f in _ci_files_cache["files"]]


def _page_key(page: dict) -> str:
    """Identity of a page across rebuilds of the page list."""
    name = page.get("_name", "")
    if name == "calendar_empty":   # same page, different contents
        return "calendar"
    return f"{name}:{page['image_path']}" if name == "custom_image" else name


def _dwell_for(page: dict, layout: dict, default: float) -> float:
    pages = layout.get("pages") or {}
    name  = page.get("_name", "")
    own   = (pages.get(name) or {}).get("dwell_seconds")
    if not own and name == "calendar_empty":
        own = (pages.get("calendar") or {}).get("dwell_seconds")
    try:
        return max(1.0, float(own or default))
    except (TypeError, ValueError):
        return max(1.0, float(default))


def _drain(q: queue.Queue) -> None:
    try:
        while True:
            q.get_nowait()
    except queue.Empty:
        pass


def main():
    _hide_console_cursor()
    cfg = cfg_module.load()
    cfg_module.remember_good()

    # Always start the setup server (enables reconfiguration at any time)
    setup_server.start(cfg.get("setup_port", 8080))

    W   = cfg["display"]["width"]
    H   = cfg["display"]["height"]
    fb  = cfg["display"]["framebuffer"]
    rot = cfg["display"].get("rotation", 0)
    default_dwell = cfg["display"].get("page_dwell_s", 8)
    font_path = cfg_module.resolve_font_path(cfg)

    global _spotify_page_active, _sleep_woke_at, _sleep_x_off, _sleep_y_off, _sleep_dx, _sleep_dy

    layout = load_layout(font_path, display_w=W, display_h=H)

    if not cfg_module.is_complete(cfg):
        _run_setup_mode(cfg.get("setup_port", 8080), layout, cfg)
        return

    store = DataStore(cfg)

    # ── Stats monitor (always running) ────────────────────────────────────────
    _stats_mon    = stats_mod.StatsMonitor()
    _stats_active = False
    _asleep_now   = False   # screen is showing the sleep screensaver

    # ── Input queue (touch + GPIO buttons share it) ───────────────────────────
    # Every input puts something here, because the main loop spends its time
    # waiting on it: +1/-1 change page, 0 means "state changed, look again".
    _nav_q: queue.Queue[int] = queue.Queue()

    def _set_stats(on: bool) -> None:
        nonlocal _stats_active
        _stats_active = on
        print(f"[stats] {'on' if on else 'off'}")
        _nav_q.put(0)

    def _toggle_stats():
        if _asleep_now:
            _nav_q.put(0)   # any input just wakes the display
        else:
            _set_stats(not _stats_active)

    # K3 puts directly into the nav queue — an intermediate Event coalesced
    # rapid presses (set/clear race dropped every second press).
    _start_button_threads(cfg, layout, lambda: _nav_q.put(+1), _toggle_stats)
    _start_fetch_threads(store)

    # ── Touch callbacks ───────────────────────────────────────────────────────
    # While asleep nothing on screen is a control, so any touch only wakes it.
    def _on_tap(sx: int, sy: int) -> None:
        if _asleep_now:
            _nav_q.put(0)
        elif _stats_active:
            _set_stats(False)
        else:
            _nav_q.put(+1 if sx >= W // 2 else -1)

    def _on_long_press(sx: int, sy: int) -> None:
        if _asleep_now:
            _nav_q.put(0)
        elif _stats_active:
            # Bottom zone is split: left half = Power Off, right half = Deploy.
            if sy >= int(H * stats_mod.POWEROFF_Y_FRAC):
                (_deploy_req if sx >= W // 2 else _shutdown_req).set()
                _nav_q.put(0)
        elif W // 3 <= sx <= 2 * W // 3:
            _set_stats(True)

    _touch_dev = touch_mod.find_touch_device(cfg)
    if _touch_dev:
        touch_mod.start_touch(_touch_dev, W, H, cfg, _on_tap, _on_long_press)
    else:
        print("[touch] no touch device found — touch disabled")

    # ── Live config apply ─────────────────────────────────────────────────────
    # In normal (already-configured) mode nothing else waits on config_saved, so
    # settings saved from the web UI would otherwise sit unused until a manual
    # restart — most of config.json is captured once at startup (W/H/fb/rotation/
    # font/GPIO pins, DataStore TTLs, fetch intervals). Watch the event and
    # re-exec so every save is applied cleanly, the same way setup mode does.
    def _config_restart_watcher():
        setup_server.config_saved.wait()
        print("[config] settings saved via web UI — restarting to apply")
        # Give the HTTP response time to fully reach the browser before we
        # replace the process. os.execv closes the listening socket instantly,
        # so without this pause the save POST (and any in-flight request) gets
        # reset and the UI shows a spurious "Save failed" / "load failed".
        time.sleep(1.2)
        try:
            _lf = render_page_rgb565(
                build_loading_page(),
                load_layout(font_path, display_w=W, display_h=H),
                rotate_180=(rot == 180))
            _write_frame(_lf, fb)
        except Exception as exc:
            print(f"[config] pre-restart frame failed: {exc}")
        os.execv(sys.executable, [sys.executable] + sys.argv)

    threading.Thread(target=_config_restart_watcher, daemon=True).start()

    # ── Initial loading screen ────────────────────────────────────────────────
    loading_frame = render_page_rgb565(build_loading_page(), layout, rotate_180=(rot == 180))
    _write_frame(loading_frame, fb)

    print("[main] waiting for first data fetch…")
    _wait_for_first_data(store)

    idx = 0
    current_key: str | None = None   # page to stay on when the list is rebuilt
    _page_entered = time.monotonic()
    while True:
        # Deploy / power-off requested from the stats overlay — handled on the
        # main thread so nothing else can overwrite the status screen.
        if _deploy_req.is_set():
            _deploy_req.clear()
            _do_deploy(cfg, layout)
            # Normally never reached (service is restarted by deploy script).
            _stats_active = False

        if _shutdown_req.is_set():
            _shutdown_req.clear()
            if _do_shutdown(cfg, layout):
                return
            _stats_active = False

        layout = load_layout(font_path, display_w=W, display_h=H)

        # ── Sleep mode ────────────────────────────────────────────────────────
        _now_dt = local_now(cfg)
        _asleep = _in_sleep_window(cfg, _now_dt)
        _wake_s = cfg.get("sleep", {}).get("wake_minutes", 60) * 60
        _manually_awake = (time.monotonic() - _sleep_woke_at) < _wake_s
        if _asleep and not _manually_awake:
            _fetch_gate.clear()  # pause all background fetching while asleep
            _spotify_page_active = False
            _asleep_now   = True
            _stats_active = False   # never leave its hidden buttons armed
            # Bounce "zzz" around the screen (screensaver drift, ≈30s per step)
            _sleep_x_off += _sleep_dx
            _sleep_y_off += _sleep_dy
            if abs(_sleep_x_off) >= 60:
                _sleep_dx = -_sleep_dx
                _sleep_x_off = max(-60, min(60, _sleep_x_off))
            if abs(_sleep_y_off) >= 40:
                _sleep_dy = -_sleep_dy
                _sleep_y_off = max(-40, min(40, _sleep_y_off))
            _write_frame(render_sleep_frame(W, H, _sleep_x_off, _sleep_y_off,
                                            rotate_180=(rot == 180), layout=layout), fb)
            try:
                _nav_q.get(timeout=30)
                _sleep_woke_at = time.monotonic()
                _drain(_nav_q)
                store.display.fetched_at = 0.0
            except queue.Empty:
                pass
            continue

        _asleep_now = False
        _fetch_gate.set()  # resume fetching — awake or manually woken

        # ── Stats overlay ─────────────────────────────────────────────────────
        if _stats_active:
            _spotify_page_active = False   # release the hold on other fetches
            try:
                _write_frame(stats_mod.render_stats_rgb565(_stats_mon, W, H, rot == 180), fb)
            except Exception as exc:
                print(f"[stats] {exc!r}")
            try:
                _nav_q.get(timeout=2)
                _drain(_nav_q)   # page changes don't apply under the overlay
            except queue.Empty:
                pass
            _page_entered = time.monotonic()   # give the page its full dwell afterwards
            continue

        # ── Pages ─────────────────────────────────────────────────────────────
        try:
            pages = list(get_display(store).get("pages") or []) + _custom_image_pages(cfg)
        except Exception as exc:
            print(f"[pages] {exc!r}")
            pages = []
        if not pages:
            _spotify_page_active = False
            try:
                _nav_q.get(timeout=1)
            except queue.Empty:
                pass
            continue

        # The list changes as pages come and go (Spotify, commute). Stay on the
        # page we meant to show; if it's gone, its position holds the next one.
        keys = [_page_key(p) for p in pages]
        if current_key in keys:
            idx = keys.index(current_key)
        else:
            idx %= len(pages)
            current_key   = keys[idx]
            _page_entered = time.monotonic()

        page  = pages[idx]
        name  = page.get("_name", "")
        dwell = _dwell_for(page, layout, default_dwell)
        _spotify_page_active = (name == "spotify")
        try:
            _write_frame(render_page_rgb565(page, layout, rotate_180=(rot == 180)), fb)
        except Exception as exc:
            print(f"[render] {name}: {exc!r}")

        scrolling = (name == "spotify"  and spotify_needs_scroll()
                     and not spotify_scroll_complete()) or \
                    (name == "calendar" and calendar_needs_scroll()
                     and not calendar_scroll_complete())
        # A title still scrolling gets up to 3× the dwell to finish.
        remaining = (dwell * 3 if scrolling else dwell) - (time.monotonic() - _page_entered)

        if name == "spotify" or scrolling:
            wait = _SPOTIFY_SCROLL_TICK   # progress bar / marquee animation
        else:
            # Redraw on the minute so the clock and countdowns are never behind
            now  = local_now(cfg)
            wait = 60 - now.second - now.microsecond / 1e6 + 0.05
        step = 0
        try:
            step = _nav_q.get(timeout=max(0.01, min(wait, remaining)))
            if step == 0:
                continue   # state changed (stats, deploy, …) — re-evaluate
        except queue.Empty:
            if time.monotonic() - _page_entered >= (dwell * 3 if scrolling else dwell):
                step = 1
            elif wait == _SPOTIFY_SCROLL_TICK:
                continue   # animation tick — keep the page object so caches stay warm
        if step:
            idx = (idx + step) % len(pages)
            current_key   = keys[idx]
            _page_entered = time.monotonic()
        store.display.fetched_at = 0.0


if __name__ == "__main__":
    main()
