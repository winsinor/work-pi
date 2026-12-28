#!/usr/bin/env python3
"""Measure how long each part of the dashboard takes on this machine.

    sudo python3 /home/pi/work-dashboard/timing_report.py

Changes nothing: it draws the sample pages in memory and reads the current
settings. The dashboard can keep running, though its own work adds some noise.
Contains no addresses, links or passwords, so the output is safe to share.
Add --calendar to also time downloading and reading your calendar.
"""
from __future__ import annotations

import time

_started = time.perf_counter()

import argparse
import copy
import os
import platform
import statistics

import config
import data
import drawing
import now_playing_page
import pages
import render
import stats
import text_page
from demo_pages import DEMO_PAGES
from page_layout import load_layout
from work_display import NOW_PLAYING_TICK_S, SCROLL_TICK_S

_IMPORT_S = time.perf_counter() - _started


def measure(action, repeats: int = 5) -> tuple[float, float]:
    """(median, slowest) in milliseconds."""
    times = []
    for _ in range(repeats):
        t = time.perf_counter()
        action()
        times.append((time.perf_counter() - t) * 1000)
    return statistics.median(times), max(times)


def show(name: str, result: tuple[float, float]) -> float:
    median, slowest = result
    print(f"  {name:<34}{median:>9.1f}{slowest:>10.1f}")
    return median


def machine() -> str:
    try:
        with open("/proc/device-tree/model") as f:
            model = f.read().strip("\0\n")
    except OSError:
        model = platform.machine()
    return f"{model}, Python {platform.python_version()}, numpy {'yes' if drawing.NUMPY else 'NO (slow)'}"


def sample_store(cfg: dict) -> data.DataStore:
    """A store holding plausible data, so page building does its normal work."""
    store = data.DataStore(cfg)
    day   = data.local_now(cfg).replace(hour=0, minute=0, second=0, microsecond=0)
    hours = [(day + data.timedelta(hours=h)).strftime("%Y-%m-%dT%H:00") for h in range(48)]
    store.weather.set({
        "current": {"temperature_2m": 70, "weather_code": 61},
        "daily":   {"temperature_2m_max": [75], "temperature_2m_min": [60]},
        "hourly":  {"time": hours, "temperature_2m": [70] * 48,
                    "precipitation_probability": [40] * 48, "weather_code": [61] * 48}})
    store.calendar.set({"events": [], "all_day": []})
    return store


def main() -> None:
    parser = argparse.ArgumentParser(description="Time each part of the dashboard.")
    parser.add_argument("--calendar", action="store_true", help="also download and read your calendar")
    args = parser.parse_args()

    cfg    = config.load()
    W, H   = cfg["display"]["width"], cfg["display"]["height"]
    layout = load_layout(config.resolve_font_path(cfg), W, H)
    dwell  = cfg["display"].get("page_dwell_s", 8)

    print(machine())
    print(f"Load average {os.getloadavg()[0]:.2f}, display {W}x{H}, {dwell}s per page\n")
    print(f"Starting up: loading the program took {_IMPORT_S:.1f}s\n")

    print(f"  {'milliseconds':<34}{'typical':>9}{'slowest':>10}")
    show("load the Spotify logo (once)", measure(now_playing_page.prepare_logo, 1))
    print("Drawing a page")
    drawn = [show(name, measure(lambda p=page: render.render_page_rgb565(p, layout), 3))
             for name, page in DEMO_PAGES.items()]

    song = copy.deepcopy(DEMO_PAGES["spotify"])
    render.render_page_rgb565(song, layout)
    tick = show("spotify, progress bar only", measure(lambda: render.render_page_rgb565(song, layout), 15))
    scroll = {"_name": "calendar", "lines": [{"text": "A long meeting title " * 12, "wrap": True}]}
    render.render_page_rgb565(scroll, layout)
    roll = show("calendar, scrolling title", measure(lambda: render.render_page_rgb565(scroll, layout), 15))

    print("Parts of a page")
    page  = {**DEMO_PAGES["forecast"]}
    image = text_page.TextPage(page, layout).render()
    show("sky background",         measure(lambda: drawing.fill_gradient(image, (18, 44, 92), (44, 92, 158))))
    show("status glow background", measure(lambda: drawing.fill_vignette(image, (160, 62, 29), (0, 0, 0))))
    show("convert to screen format", measure(lambda: drawing.to_rgb565(image)))
    monitor = stats.StatsMonitor()
    show("stats overlay", measure(lambda: stats.render_stats_rgb565(monitor, W, H)))
    store = sample_store(cfg)
    show("work out what to show", measure(lambda: pages.build_display(store)))

    if args.calendar:
        print("Calendar (runs in the background)")
        start = time.perf_counter()
        try:
            events = data.fetch_calendar(data.DataStore(cfg))
            print(f"  download and read: {time.perf_counter() - start:.1f}s, "
                  f"{len(events['events'])} meetings, {len(events['all_day'])} all-day")
        except Exception as exc:
            print(f"  failed: {type(exc).__name__}")   # the message could contain the private link

    typical = statistics.mean(drawn)
    print("\nWhat that means")
    print(f"  Changing pages uses about {typical / dwell / 10:.1f}% of the processor")
    for name, ms, wait_s in (("the now-playing page", tick, NOW_PLAYING_TICK_S),
                             ("a scrolling title", roll, SCROLL_TICK_S)):
        print(f"  While showing {name}, about {ms / (ms + wait_s * 1000) * 100:.0f}%")


if __name__ == "__main__":
    main()
