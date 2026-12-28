"""Runs the real main() against a fake framebuffer, clock-independent and offline."""
import gc
import queue
import threading
import time
from datetime import datetime

import pytest

import config
import data
import setup_server
import work_display as w


class Stop(BaseException):
    pass


class Rig:
    """The running dashboard plus its inputs and a log of what reached the screen."""

    def __init__(self):
        self.frames = []       # (monotonic time, label)
        self.commands = []
        self.stop = False
        self.tap = self.hold = self.k2 = self.k3 = None

    def labels(self):
        return [label for _, label in self.frames]

    def wait(self, label, timeout=5.0, since=0):
        """Seconds until `label` is on screen."""
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            if label in self.labels()[since:]:
                return time.monotonic() - started
            time.sleep(0.01)
        raise AssertionError(f"{label!r} not shown within {timeout}s; saw {self.labels()[-8:]}")


@pytest.fixture
def rig(cfg, monkeypatch):
    r = Rig()
    r.cfg = cfg
    cfg["display"].update(width=320, height=240, page_dwell_s=8)
    cfg["custom_images"].update(display_start_h=0, display_end_h=0)
    monkeypatch.setattr(config, "load", lambda: cfg)
    monkeypatch.setattr(setup_server, "start", lambda port: "127.0.0.1")
    monkeypatch.setattr(setup_server, "config_saved", threading.Event())
    monkeypatch.setattr(w, "_hide_console_cursor", lambda: None)

    class Dashboard(w.Dashboard):
        def __init__(self, *args):
            super().__init__(*args)
            r.dash = self
    monkeypatch.setattr(w, "Dashboard", Dashboard)
    monkeypatch.setattr(w, "_custom_image_pages", lambda c: [])
    monkeypatch.setattr(w, "_start_fetch_threads", lambda store: setattr(r, "store", store))
    monkeypatch.setattr(w, "_wait_for_first_data", lambda store: None)
    monkeypatch.setattr(w.touch_mod, "find_touch_device", lambda c: "/dev/null")

    def start_touch(dev, W, H, c, tap, hold):
        r.tap, r.hold = tap, hold
    monkeypatch.setattr(w.touch_mod, "start_touch", start_touch)

    def buttons(c, advance, stats):
        r.k3, r.k2 = advance, stats
        return True
    monkeypatch.setattr(w, "_start_button_threads", buttons)

    # Frames carry their page name instead of pixels
    monkeypatch.setattr(w, "render_page_rgb565", lambda page, layout, rotate_180=False: page["_name"] + ":" + (page.get("title") or ""))
    monkeypatch.setattr(w, "render_sleep_frame", lambda *a, **k: "sleep")
    monkeypatch.setattr(w, "solid_frame", lambda *a: "solid")
    monkeypatch.setattr(w.stats_mod, "render_stats_rgb565", lambda *a: "stats")
    monkeypatch.setattr(w.stats_mod, "StatsMonitor", lambda: None)

    def write(frame, fb):
        if r.stop:
            raise Stop
        r.frames.append((time.monotonic(), frame.split(":")[0]))
    monkeypatch.setattr(w, "_write_frame", write)

    class Result:
        returncode = 0
    monkeypatch.setattr(w.subprocess, "run", lambda cmd, **k: r.commands.append(cmd) or Result())

    def run():
        try:
            w.main()
        except Stop:
            pass

    def start():
        r.thread = threading.Thread(target=run, daemon=True)
        r.thread.start()
        while r.tap is None:
            time.sleep(0.01)
    r.start = start
    w._shutdown_req.clear()
    w._deploy_req.clear()
    yield r
    r.stop = True
    if r.tap:
        r.k3()
    r.thread.join(3)
    assert not r.thread.is_alive()


def sleeping(rig, on=True):
    rig.cfg["sleep"].update(enabled=on, all_day_days=[0, 1, 2, 3, 4, 5, 6])


def test_stats_overlay_opens_at_once(rig):
    rig.start()
    rig.wait("clock")
    rig.hold(160, 120)
    assert rig.wait("stats") < 0.5
    rig.tap(10, 10)
    assert rig.wait("clock", since=len(rig.frames)) < 0.5


def test_touch_while_asleep_only_wakes(rig):
    """Holding where the power button would be must not power off a dark screen."""
    sleeping(rig)
    rig.start()
    rig.wait("sleep")
    for action in (lambda: rig.hold(160, 120), lambda: rig.hold(20, 230), rig.k2):
        rig.dash.woke_at = float("-inf")
        rig.k3()
        action()
        time.sleep(0.1)
    assert not w._shutdown_req.is_set() and not w._deploy_req.is_set()
    assert rig.commands == [] and "stats" not in rig.labels()
    rig.wait("clock")


def test_power_off_needs_the_overlay(rig, monkeypatch):
    real_sleep = time.sleep
    monkeypatch.setattr(w.time, "sleep", lambda s: real_sleep(min(s, 0.01)))
    monkeypatch.setattr(w.os, "geteuid", lambda: 0)   # as on the Pi
    rig.start()
    rig.wait("clock")
    rig.hold(20, 230)
    real_sleep(0.2)
    assert rig.commands == []
    rig.hold(160, 120)
    rig.wait("stats")
    rig.hold(20, 230)
    rig.thread.join(3)
    assert rig.commands == [["shutdown", "-h", "now"]]
    # Nothing that could be read as "safe to unplug" is drawn before the command
    assert rig.labels()[-2:] == ["solid", "shutdown"]


def test_pages_advance_and_go_back(rig):
    rig.start()
    rig.wait("clock")
    names = [w._page_key(p) for p in w.get_display(rig.store)["pages"]]
    assert names[0] == "clock" and len(names) > 1
    rig.tap(300, 100)
    rig.wait(rig.store.display.get()["pages"][1]["_name"])
    n = len(rig.frames)
    rig.tap(10, 100)
    rig.wait("clock", since=n)


def test_each_page_stays_for_its_dwell_time(rig, monkeypatch):
    rig.cfg["display"]["page_dwell_s"] = 1
    monkeypatch.setattr(w, "local_now", lambda c: datetime(2026, 12, 29, 9, 0, 1))
    rig.start()
    time.sleep(3.6)
    changes = [t for i, (t, label) in enumerate(rig.frames) if i and label != rig.frames[i - 1][1]]
    assert len(changes) >= 3
    assert all(0.9 < b - a < 1.3 for a, b in zip(changes, changes[1:]))


def test_clock_redraws_when_the_minute_changes(rig, monkeypatch):
    monkeypatch.setattr(w, "local_now", lambda c: datetime(2026, 12, 29, 9, 0, 59, 700000))
    rig.start()
    time.sleep(1.2)
    assert rig.labels().count("clock") >= 3
    assert set(rig.labels()) == {"loading", "clock"}


def test_page_list_changing_keeps_the_current_page(rig, monkeypatch):
    pages = [{"_name": n, "lines": []} for n in ("clock", "forecast", "calendar")]
    monkeypatch.setattr(w, "get_display", lambda store: {"pages": list(pages)})
    rig.start()
    rig.wait("clock")
    rig.k3()
    rig.wait("forecast")
    pages.insert(0, {"_name": "spotify", "lines": []})
    rig.k2()
    rig.wait("stats")
    n = len(rig.frames)
    rig.k2()
    rig.wait("forecast", since=n)
    assert "spotify" not in rig.labels()


def test_render_failure_does_not_stop_the_dashboard(rig, monkeypatch):
    good = w.render_page_rgb565

    def flaky(page, layout, rotate_180=False):
        if page["_name"] == "clock":
            raise ValueError("boom")
        return good(page, layout)
    monkeypatch.setattr(w, "render_page_rgb565", flaky)
    rig.cfg["display"]["page_dwell_s"] = 1
    rig.start()
    rig.wait("forecast", timeout=4)


# ── Fetching ──────────────────────────────────────────────────────────────────

def test_display_never_touches_the_network(cfg, monkeypatch):
    def explode(*a, **k):
        raise AssertionError("network call on the display thread")
    monkeypatch.setattr(data.requests, "get", explode)
    monkeypatch.setattr(data.requests, "post", explode)
    store = data.DataStore(cfg)
    assert [p["_name"] for p in w.get_display(store)["pages"]][0] == "clock"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_refresh_loop_waits_for_expiry_and_backs_off(monkeypatch):
    monkeypatch.setattr(w, "_POLL_S", 0.01)
    monkeypatch.setattr(w, "_RETRY_S", 0.2)
    calls = {"good": 0, "bad": 0}
    good, bad = data._Cache(600), data._Cache(600)
    done = threading.Event()

    def active():
        if done.is_set():
            raise SystemExit   # ends the thread
        return True

    def fetch_good():
        calls["good"] += 1
        return {}

    def fetch_bad():
        calls["bad"] += 1
        raise OSError("down")

    threads = [threading.Thread(target=w._refresh_loop, args=args, daemon=True) for args in (
        ("good", good, fetch_good, active), ("bad", bad, fetch_bad, active))]
    [t.start() for t in threads]
    time.sleep(1.1)
    done.set()
    [t.join(1) for t in threads]
    assert calls["good"] == 1
    assert 4 <= calls["bad"] <= 6
    assert bad.error == "Check network connection" and good.error is None


def test_log_never_contains_private_links():
    for text in ("404 Client Error: Not Found for url: https://outlook.example/PRIVATE/c.ics",
                 "HTTPSConnectionPool(host='x'): Max retries exceeded with url: /route?key=PRIVATE (Caused by y)"):
        assert "PRIVATE" not in w._describe(OSError(text))


def test_cache_survives_the_clock_jumping_back(monkeypatch):
    cache = data._Cache(60)
    cache.set("x")
    now = time.time()
    monkeypatch.setattr(data.time, "time", lambda: now - 86400)
    assert not cache.fresh()


# ── Spotify ───────────────────────────────────────────────────────────────────

class Reply:
    def __init__(self, body=None, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise data.requests.HTTPError(str(self.status_code))


TRACK = {"name": "S", "artists": [{"name": "A"}], "duration_ms": 1, "album": {
    "name": "x", "images": [{"url": "u1", "width": None}, {"url": "u2", "width": 300}]}}


@pytest.fixture
def spotify(cfg, monkeypatch):
    monkeypatch.setattr(data, "_spotify_access_token", lambda c: "t")
    data._playlist_name_cache.clear()
    return data.DataStore(cfg)


def test_null_image_widths(spotify, monkeypatch):
    monkeypatch.setattr(data.requests, "get", lambda *a, **k: Reply({"is_playing": True, "item": TRACK}))
    assert data.fetch_spotify(spotify)["art_url"] == "u2"


def test_unreadable_playlist_is_asked_for_once(spotify, monkeypatch):
    calls = []

    def get(url, **k):
        calls.append(url)
        if "playlists" in url:
            return Reply(status=404)
        return Reply({"is_playing": True, "item": TRACK,
                      "context": {"type": "playlist", "uri": "spotify:playlist:1"}})
    monkeypatch.setattr(data.requests, "get", get)
    for _ in range(5):
        data.fetch_spotify(spotify)
    assert sum("playlists" in u for u in calls) == 1


def test_rate_limit_is_respected(spotify, monkeypatch):
    monkeypatch.setattr(data.requests, "get", lambda *a, **k: Reply(status=429, headers={"Retry-After": "77"}))
    with pytest.raises(data.SpotifyRateLimited) as info:
        data.fetch_spotify(spotify)
    assert info.value.retry_after == 77


def test_song_disappears_when_we_lose_contact(spotify):
    spotify.spotify.set({"track": "Old"})
    assert data.get_spotify(spotify)
    spotify.spotify.fetched_at -= 120
    assert data.get_spotify(spotify) is None


# ── Buttons ───────────────────────────────────────────────────────────────────

def test_buttons_survive_garbage_collection_and_bounce(cfg):
    gpiozero = pytest.importorskip("gpiozero")
    from gpiozero.pins.mock import MockFactory
    gpiozero.Device.pin_factory = MockFactory()
    events = queue.Queue()
    assert w._start_button_threads(cfg, lambda: events.put("k3"), lambda: events.put("k2"))
    gc.collect()
    k2, k3 = (gpiozero.Device.pin_factory.pin(n) for n in (23, 24))
    for _ in range(3):              # one press whose contacts bounce
        k2.drive_low()
        time.sleep(0.002)
        k2.drive_high()
        time.sleep(0.002)
    time.sleep(w._BUTTON_DEBOUNCE_S)
    k3.drive_low()
    time.sleep(0.1)
    k3.drive_high()
    assert [events.get(timeout=1), events.get(timeout=1)] == ["k2", "k3"]
    assert events.empty()
