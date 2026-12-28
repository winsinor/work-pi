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
import watchdog
from data import (
    CalendarError, DataStore,
    fetch_aqi, fetch_calendar, fetch_commute, fetch_weather,
    in_commute_window, local_now,
)
from now_playing import TryLater, fetch_art, fetch_navidrome, fetch_spotify
from now_playing_page import prefetch_art, prepare_logo
from pages import (
    build_setup_page, build_loading_page, build_shutdown_page, build_deploy_page,
    build_deploy_failed_page,
    get_display,
)
from page_layout import load_layout
from render import render_page_rgb565, render_sleep_frame, solid_frame
from scrolling import calendar_needs_scroll, calendar_scroll_complete

SCROLL_TICK_S      = 0.067   # seconds between redraws of a scrolling title (≈15 fps)
NOW_PLAYING_TICK_S = 0.25    # the times change once a second and the bar moves slower still

# Set while the now-playing page is on screen; the other fetch threads hold off so
# they don't make its progress bar stutter.
_now_playing_on_screen = threading.Event()

_ci_files_cache: dict = {"mtime": -1.0, "files": []}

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

_DEPLOY_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy")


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


class Screen:
    """The physical display: its size, rotation, framebuffer and current layout."""

    def __init__(self, cfg: dict):
        display      = cfg["display"]
        self.W       = display["width"]
        self.H       = display["height"]
        self.fb      = display["framebuffer"]
        self.rotated = display.get("rotation", 0) == 180
        self._font   = cfg_module.resolve_font_path(cfg)
        self.reload_layout()

    def reload_layout(self) -> None:
        """Pick up layout-editor changes. Cheap when the file hasn't changed."""
        self.layout = load_layout(self._font, display_w=self.W, display_h=self.H)

    def write(self, frame: bytes) -> None:
        _write_frame(frame, self.fb)

    def show(self, page: dict) -> None:
        self.write(render_page_rgb565(page, self.layout, rotate_180=self.rotated))


# ── Deploy and shutdown ─────────────────────────────────────────────────────────────

def _do_deploy(screen: Screen) -> None:
    print("[deploy] starting deploy from stats overlay…")
    screen.show(build_deploy_page())
    # Run as its own systemd unit: the script ends by restarting this service,
    # which would otherwise kill it too, and it needs to write outside the
    # folders this service is limited to. Its output is in the journal under
    # work-dashboard-deploy.
    try:
        proc = subprocess.Popen(
            ["systemd-run", "--unit=work-dashboard-deploy", "--collect", "--wait", "--quiet",
             "/bin/bash", _DEPLOY_SCRIPT],
            stdin=subprocess.DEVNULL)
    except OSError as exc:
        result = str(exc)
    else:
        result = _wait_for(proc, _DEPLOY_TIMEOUT_S)
    # Normally never reached: a successful deploy restarts this service.
    if result != 0:
        print(f"[deploy] failed ({result}) — see: journalctl -u work-dashboard-deploy")
        screen.show(build_deploy_failed_page())
        time.sleep(6)


def _wait_for(proc: subprocess.Popen, timeout: float) -> int | str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        watchdog.ping()
        try:
            return proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    subprocess.run(["systemctl", "stop", "work-dashboard-deploy.service"])
    return "timeout"


def _do_shutdown(screen: Screen) -> bool:
    """Power off. Returns False if the shutdown command failed."""
    print("[shutdown] shutting down…")
    screen.write(solid_frame(screen.W, screen.H, (80, 0, 0)))
    time.sleep(1)

    # This frame stays on screen after the Pi halts. We can't signal "safe to
    # unplug" ourselves: the SD card is still being written after this process
    # is stopped. The Pi's activity LED is the only reliable sign.
    screen.show(build_shutdown_page())

    sudo = [] if os.geteuid() == 0 else ["sudo"]
    rc = subprocess.run([*sudo, "shutdown", "-h", "now"]).returncode
    if rc != 0:
        print(f"[shutdown] command failed ({rc})")
        return False
    time.sleep(120)   # wait for systemd to stop us, leaving the message up
    return True


# ── GPIO buttons ───────────────────────────────────────────────────────────────────

def _start_button_threads(cfg: dict, advance_fn, toggle_stats_fn) -> bool:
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
        # Back off while the now-playing page animates, to avoid stutter
        if not _now_playing_on_screen.is_set() and time.monotonic() >= retry_at:
            try:
                if active() and not cache.fresh():
                    cache.set(fetch())
            except Exception as exc:
                print(f"[{name}] {_describe(exc)}")
                cache.error = str(exc) if isinstance(exc, CalendarError) else "Check network connection"
                retry_at = time.monotonic() + _RETRY_S
        time.sleep(_POLL_S)


def _now_playing_loop(name: str, store: DataStore, cache, fetch) -> None:
    last_key = None
    while True:
        _fetch_gate.wait()
        delay = cache.ttl
        try:
            track = fetch(store)
            if track and name == "spotify":
                prepare_logo()
            cache.set(track)
            # Only rebuild the display when the track changes. Otherwise the page
            # object stays the same between polls and the render cache stays warm.
            key = tuple((track or {}).get(k) for k in ("track", "artist", "playlist"))
            if key != last_key:
                last_key = key
                store.display.fetched_at = 0
            if track:
                prefetch_art(track["art"], lambda art: fetch_art(store.cfg, art))
        except TryLater as exc:
            print(f"[{name}] {exc}")
            delay = max(delay, exc.retry_after)
        except Exception as exc:
            print(f"[{name}] {_describe(exc)}")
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
    for player in (("spotify",   store, store.spotify,   fetch_spotify),
                   ("navidrome", store, store.navidrome, fetch_navidrome)):
        threading.Thread(target=_now_playing_loop, args=player, daemon=True).start()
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

def _run_setup_mode(port: int, screen: Screen) -> None:
    """Show setup URL on screen and block until config is saved."""
    # The network is often still coming up when we start, so keep checking the
    # address instead of leaving a wrong "WiFi not connected" on screen.
    shown = None
    while True:
        watchdog.ping()
        ip = setup_server.start(port)
        if ip != shown:
            shown = ip
            print(f"[setup] open http://{ip}:{port} to configure")
            screen.show(build_setup_page(ip, port))
        if setup_server.config_saved.wait(timeout=10):
            break
    print("[setup] config saved — restarting")
    _restart()


def _restart() -> None:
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


class Dashboard:
    """The display loop and everything that steers it."""

    def __init__(self, cfg: dict, screen: Screen):
        self.cfg    = cfg
        self.screen = screen
        self.store  = DataStore(cfg)
        self.stats  = stats_mod.StatsMonitor()

        # Touch and buttons run on other threads and only talk to the loop
        # through this queue, which is what the loop waits on: +1/-1 change
        # page, 0 means "state changed, look again".
        self.inputs: queue.Queue[int] = queue.Queue()
        self.stats_on = False
        self.asleep   = False           # showing the sleep screensaver
        self.woke_at  = float("-inf")   # time.monotonic() of the last manual wake

        self.zzz      = [0, 0]          # screensaver offset from screen centre
        self.zzz_step = [20, 15]        # px per redraw

        self.index       = 0
        self.current_key: str | None = None   # page to stay on when the list is rebuilt
        self.page_since  = time.monotonic()

    # ── Inputs (called from the touch and button threads) ─────────────────────
    # While asleep nothing on screen is a control, so any input only wakes it.

    def next_page(self) -> None:
        self.inputs.put(+1)

    def toggle_stats(self) -> None:
        if self.asleep:
            self.inputs.put(0)
        else:
            self._set_stats(not self.stats_on)

    def on_tap(self, x: int, y: int) -> None:
        if self.asleep:
            self.inputs.put(0)
        elif self.stats_on:
            self._set_stats(False)
        else:
            self.inputs.put(+1 if x >= self.screen.W // 2 else -1)

    def on_long_press(self, x: int, y: int) -> None:
        W, H = self.screen.W, self.screen.H
        if self.asleep:
            self.inputs.put(0)
        elif self.stats_on:
            # Bottom zone is split: left half = Power Off, right half = Deploy.
            if y >= int(H * stats_mod.POWEROFF_Y_FRAC):
                (_deploy_req if x >= W // 2 else _shutdown_req).set()
                self.inputs.put(0)
        elif W // 3 <= x <= 2 * W // 3:
            self._set_stats(True)

    def _set_stats(self, on: bool) -> None:
        self.stats_on = on
        print(f"[stats] {'on' if on else 'off'}")
        self.inputs.put(0)

    # ── Startup ───────────────────────────────────────────────────────────────

    def start(self) -> None:
        _start_button_threads(self.cfg, self.next_page, self.toggle_stats)
        _start_fetch_threads(self.store)
        device = touch_mod.find_touch_device(self.cfg)
        if device:
            touch_mod.start_touch(device, self.screen.W, self.screen.H, self.cfg,
                                  self.on_tap, self.on_long_press)
        else:
            print("[touch] no touch device found — touch disabled")
        threading.Thread(target=self._restart_when_saved, daemon=True).start()

        self.screen.show(build_loading_page())
        print("[main] waiting for first data fetch…")
        _wait_for_first_data(self.store)

    def _restart_when_saved(self) -> None:
        """Apply settings saved in the web UI. Most are read only once, at startup."""
        setup_server.config_saved.wait()
        print("[config] settings saved via web UI — restarting to apply")
        # Restarting closes the listening socket at once; without a pause the
        # browser's save request is cut off and it reports "Save failed".
        time.sleep(1.2)
        try:
            self.screen.show(build_loading_page())
        except Exception as exc:
            print(f"[config] pre-restart frame failed: {exc}")
        _restart()

    # ── Loop ──────────────────────────────────────────────────────────────────

    def run(self) -> None:
        self.start()
        self.page_since = time.monotonic()
        while self.step():
            pass

    def step(self) -> bool:
        """Draw what's due and wait for input or the next redraw. False = powering off."""
        watchdog.ping()
        # Requested from the stats overlay but handled here, so that nothing
        # else can draw over the status screen.
        if _deploy_req.is_set():
            _deploy_req.clear()
            _do_deploy(self.screen)
            self.stats_on = False
        if _shutdown_req.is_set():
            _shutdown_req.clear()
            if _do_shutdown(self.screen):
                return False
            self.stats_on = False

        self.screen.reload_layout()
        if self._should_sleep():
            self._sleep_step()
            return True
        self.asleep = False
        _fetch_gate.set()

        if self.stats_on:
            self._stats_step()
        else:
            self._page_step()
        return True

    def _wait(self, timeout: float) -> int | None:
        """The next input, or None if nothing happened in time."""
        try:
            return self.inputs.get(timeout=timeout)
        except queue.Empty:
            return None

    def _discard_inputs(self) -> None:
        while not self.inputs.empty():
            self.inputs.get_nowait()

    def _should_sleep(self) -> bool:
        awake_s = self.cfg.get("sleep", {}).get("wake_minutes", 60) * 60
        return (_in_sleep_window(self.cfg, local_now(self.cfg))
                and time.monotonic() - self.woke_at >= awake_s)

    def _sleep_step(self) -> None:
        _fetch_gate.clear()   # no network use while asleep
        _now_playing_on_screen.clear()
        self.asleep   = True
        self.stats_on = False   # never leave its hidden buttons armed
        # Drift "zzz" around the screen, bouncing at the limits
        for axis, limit in enumerate((60, 40)):
            self.zzz[axis] += self.zzz_step[axis]
            if abs(self.zzz[axis]) >= limit:
                self.zzz_step[axis] = -self.zzz_step[axis]
                self.zzz[axis] = max(-limit, min(limit, self.zzz[axis]))
        screen = self.screen
        screen.write(render_sleep_frame(screen.W, screen.H, *self.zzz,
                                        rotate_180=screen.rotated, layout=screen.layout))
        if self._wait(30) is not None:
            self.woke_at = time.monotonic()
            self._discard_inputs()
            self.store.display.fetched_at = 0.0

    def _stats_step(self) -> None:
        _now_playing_on_screen.clear()
        try:
            self.screen.write(stats_mod.render_stats_rgb565(
                self.stats, self.screen.W, self.screen.H, self.screen.rotated))
        except Exception as exc:
            print(f"[stats] {exc!r}")
        if self._wait(2) is not None:
            self._discard_inputs()   # page changes don't apply under the overlay
        self.page_since = time.monotonic()   # give the page its full dwell afterwards

    def _pages(self) -> list[dict]:
        try:
            return list(get_display(self.store).get("pages") or []) + _custom_image_pages(self.cfg)
        except Exception as exc:
            print(f"[pages] {exc!r}")
            return []

    def _go_to(self, index: int, keys: list[str]) -> None:
        self.index       = index % len(keys)
        self.current_key = keys[self.index]
        self.page_since  = time.monotonic()

    def _page_step(self) -> None:
        pages = self._pages()
        if not pages:
            _now_playing_on_screen.clear()
            self._wait(1)
            return

        # The list changes as pages come and go (Spotify, commute). Stay on the
        # page we meant to show; if it's gone, its position holds the next one.
        keys = [_page_key(p) for p in pages]
        if self.current_key in keys:
            self.index = keys.index(self.current_key)
        else:
            self._go_to(self.index, keys)

        page = pages[self.index]
        name = page.get("_name", "")
        if name == "spotify":
            _now_playing_on_screen.set()
        else:
            _now_playing_on_screen.clear()
        try:
            self.screen.show(page)
        except Exception as exc:
            print(f"[render] {name}: {exc!r}")

        dwell     = _dwell_for(page, self.screen.layout, self.cfg["display"].get("page_dwell_s", 8))
        scrolling = name == "calendar" and calendar_needs_scroll() and not calendar_scroll_complete()
        if scrolling:
            dwell *= 3   # let a long title finish
        animated = scrolling or name == "spotify"
        if animated:
            redraw_in = SCROLL_TICK_S if scrolling else NOW_PLAYING_TICK_S
        else:
            # Redraw on the minute so the clock and countdowns are never behind
            now       = local_now(self.cfg)
            redraw_in = 60 - now.second - now.microsecond / 1e6 + 0.05

        time_left = dwell - (time.monotonic() - self.page_since)
        step = self._wait(max(0.01, min(redraw_in, time_left)))
        if step == 0:
            return   # state changed (stats, deploy, …) — re-evaluate
        if step is None and time.monotonic() - self.page_since >= dwell:
            step = 1
        if step:
            self._go_to(self.index + step, keys)
        elif animated:
            return   # keep the same page object so render caches stay warm
        self.store.display.fetched_at = 0.0


def main():
    watchdog.start()
    _hide_console_cursor()
    cfg = cfg_module.load()
    cfg_module.remember_good()

    # Always start the setup server (enables reconfiguration at any time)
    port = cfg.get("setup_port", 8080)
    setup_server.start(port)

    screen = Screen(cfg)
    if cfg_module.is_complete(cfg):
        Dashboard(cfg, screen).run()
    else:
        _run_setup_mode(port, screen)


if __name__ == "__main__":
    main()
