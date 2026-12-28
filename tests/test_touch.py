"""Feeds raw input events through a pipe, as the kernel would."""
import os
import queue
import struct
import time

import pytest

import stats
import touch
import work_display as w
from drawing import rotate_rgb565

SYN = (0, 0, 0)


class Panel:
    """A pretend touch controller. Coordinates are raw ADC values."""

    def __init__(self, path):
        os.mkfifo(path)
        self.path, self.events = str(path), queue.Queue()

    def start(self, config=None, tap=None, hold=None):
        touch.start_touch(self.path, 320, 240, {"touch": config or {}},
                          tap or (lambda x, y: self.events.put(("tap", x, y))),
                          hold or (lambda x, y: self.events.put(("hold", x, y))))
        self.pipe = open(self.path, "wb", buffering=0)

    def send(self, *events):
        for etype, code, value in events:
            self.pipe.write(struct.pack(touch._FMT, 0, 0, etype, code, value))

    def press(self, x, y, move=(0, 0), hold=0.0):
        # The XPT2046 reports the press before the position, one axis at a time
        self.send((touch.EV_KEY, touch.BTN_TOUCH, 1), (touch.EV_ABS, touch.ABS_X, x), SYN,
                  (touch.EV_ABS, touch.ABS_Y, y), SYN)
        time.sleep(hold)
        if any(move):
            self.send((touch.EV_ABS, touch.ABS_X, x + move[0]), (touch.EV_ABS, touch.ABS_Y, y + move[1]), SYN)
        self.send((touch.EV_KEY, touch.BTN_TOUCH, 0), SYN)

    def next(self):
        return self.events.get(timeout=2)


@pytest.fixture
def panel(tmp_path, monkeypatch):
    monkeypatch.setattr(touch, "LONG_PRESS_S", 0.15)
    p = Panel(tmp_path / "event4")
    yield p
    p.pipe.close()


def raw(x, y):
    """The raw reading for a screen position, with the default calibration."""
    return 200 + x * 3700 // 320 + 6, 200 + y * 3700 // 240 + 8


def near(event, kind, x, y):
    assert event[0] == kind and abs(event[1] - x) <= 1 and abs(event[2] - y) <= 1, event


def test_tap_and_hold_positions(panel):
    panel.start()
    panel.press(*raw(40, 200))
    near(panel.next(), "tap", 40, 200)
    panel.press(*raw(300, 20), hold=0.25)
    near(panel.next(), "hold", 300, 20)


def test_position_is_never_left_over_from_the_last_touch(panel):
    panel.start()
    panel.press(*raw(10, 10))
    panel.next()
    panel.press(*raw(300, 230))
    near(panel.next(), "tap", 300, 230)


def test_drags_and_presses_without_a_position_are_ignored(panel):
    panel.start()
    panel.press(*raw(50, 50), move=(900, 0))
    panel.send((touch.EV_KEY, touch.BTN_TOUCH, 1), (touch.EV_ABS, touch.ABS_X, 900),
               (touch.EV_KEY, touch.BTN_TOUCH, 0))
    panel.press(*raw(60, 60), move=(80, 60))   # a slightly wobbly finger is still a tap
    near(panel.next(), "tap", 60, 60)
    assert panel.events.empty()


@pytest.mark.parametrize("config, expected", [
    ({"flip_x": True}, (279, 200)),
    ({"flip_y": True}, (40, 39)),
    ({"flip_x": True, "flip_y": True}, (279, 39)),
    ({"swap_axes": True}, (200 * 320 // 240, 40 * 240 // 320)),
])
def test_direction_settings(panel, config, expected):
    panel.start(config)
    panel.press(*raw(40, 200))
    near(panel.next(), "tap", *expected)


def test_readings_outside_the_calibration_stay_on_screen(panel):
    panel.start()
    panel.press(1, 4095)
    assert panel.next() == ("tap", 0, 239)


def test_reader_survives_the_device_going_away(panel, monkeypatch):
    real_sleep = time.sleep
    monkeypatch.setattr(touch.time, "sleep", lambda s: real_sleep(min(s, 0.05)))
    panel.start()
    panel.press(*raw(10, 10))
    panel.next()
    panel.pipe.close()
    real_sleep(0.1)
    panel.pipe = open(panel.path, "wb", buffering=0)
    panel.press(*raw(100, 100))
    near(panel.next(), "tap", 100, 100)


@pytest.mark.parametrize("rotated", [False, True])
def test_holding_the_drawn_buttons_does_what_they_say(panel, cfg, rotated):
    """From finger to action, aiming at the buttons where the overlay draws them."""
    cfg["display"].update(width=320, height=240, rotation=180 if rotated else 0)
    dash = w.Dashboard(cfg, w.Screen(cfg))
    dash.stats_on = True
    frame = stats.render_stats_rgb565(dash.stats, 320, 240, rotated)
    if rotated:
        frame = rotate_rgb565(frame)   # what someone looking at the turned screen sees

    def centre_of(red, green, blue):
        value = struct.pack("<H", (red & 0xF8) << 8 | (green & 0xFC) << 3 | blue >> 3)
        hits = [i // 2 for i in range(0, len(frame), 2) if frame[i:i + 2] == value]
        xs, ys = [i % 320 for i in hits], [i // 320 for i in hits]
        return (min(xs) + max(xs)) // 2, (min(ys) + max(ys)) // 2

    done = queue.Queue()

    def hold(x, y):
        dash.on_long_press(x, y)
        done.put(None)
    panel.start(hold=hold)
    try:
        for colour, wanted, other in (((120, 20, 20), w._shutdown_req, w._deploy_req),
                                      ((10, 60, 120), w._deploy_req, w._shutdown_req)):
            panel.press(*raw(*centre_of(*colour)), hold=0.25)
            done.get(timeout=2)
            assert wanted.is_set() and not other.is_set()
            wanted.clear()
        panel.press(*raw(160, 60), hold=0.25)   # above the buttons
        done.get(timeout=2)
        assert not w._shutdown_req.is_set() and not w._deploy_req.is_set()
    finally:
        w._shutdown_req.clear()
        w._deploy_req.clear()


# ── Finding the device ────────────────────────────────────────────────────────

DEVICES = """\
I: Bus=0003 Vendor=046d
N: Name="USB Keyboard"
H: Handlers=sysrq kbd event0

I: Bus=001c Vendor=0000
N: Name="ADS7846 Touchscreen"
H: Handlers=mouse0 event4
"""


def test_find_touch_device(monkeypatch, tmp_path):
    listing = tmp_path / "devices"
    listing.write_text(DEVICES)
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real_open(
        listing if p == "/proc/bus/input/devices" else p, *a, **k))
    present = {"/dev/input/event0", "/dev/input/event4"}
    monkeypatch.setattr(touch.os.path, "exists", lambda p: p in present)
    assert touch.find_touch_device() == "/dev/input/event4"
    assert touch.find_touch_device({"touch": {"device": "/dev/input/event0"}}) == "/dev/input/event0"
    assert touch.find_touch_device({"touch": {"device": "/dev/gone"}}) == "/dev/input/event4"
    listing.write_text("")
    assert touch.find_touch_device() == "/dev/input/event0"
    present.clear()
    assert touch.find_touch_device() is None
