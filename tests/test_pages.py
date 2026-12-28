"""Backgrounds, sleep hours and the pages shown around the normal rotation."""
from datetime import datetime

import pytest

import data
import page_layout
import pages
import render
import work_display as w
from test_render import FONT

DAILY = {"sunrise": ["2026-06-10T05:30"], "sunset": ["2026-06-10T20:30"]}


@pytest.mark.parametrize("hour, phase", [(2, "night"), (5, "dawn"), (12, "day"), (20, "dusk"), (23, "night")])
def test_sun_phase(hour, phase):
    now = datetime(2026, 6, 10, hour, 0 if hour != 5 else 20)
    assert pages._sun_phase(DAILY, now) == phase
    if phase in ("day", "night"):
        assert pages._sun_phase({}, now) == phase


def test_sky_reflects_the_weather():
    noon, night = datetime(2026, 6, 10, 12), datetime(2026, 6, 10, 23)
    clear = pages._sky_gradient({"weather_code": 0}, DAILY, noon)
    rain  = pages._sky_gradient({"weather_code": 61, "precipitation_probability": 90}, DAILY, noon)
    dark  = pages._sky_gradient({"weather_code": 0}, DAILY, night)
    assert clear[1][2] - clear[1][0] > 80               # blue
    assert max(rain[0]) - min(rain[0]) < 20             # grey
    assert sum(dark[0]) < sum(clear[0]) / 2
    for hour in (5, 20):                                # warm at dawn and dusk
        r, _, b = pages._sky_gradient({"weather_code": 0}, DAILY, datetime(2026, 6, 10, hour, 20))[1]
        assert r / b > 1.5 * clear[1][0] / clear[1][2]
    pages._sky_gradient({"weather_code": None, "precipitation_probability": None}, {}, noon)


@pytest.mark.parametrize("page", [
    pages.build_loading_page(), pages.build_deploy_page(), pages.build_shutdown_page(),
    pages.build_deploy_failed_page(), pages.build_error_page("Something went wrong " * 8),
    pages.build_setup_page("192.168.100.100", 8080), pages.build_setup_page("127.0.0.1", 8080),
], ids=lambda p: p["title"])
def test_system_pages_fit_the_screen(page):
    info = {}
    layout = page_layout.load_layout(FONT, 320, 240)
    img = render.render_page_pil(page, layout, _out=info)
    left, top, right, bottom = img.convert("L").point(lambda v: 255 * (v > 90)).getbbox()
    assert left >= 1 and right <= 319 and top >= 1 and bottom <= 239, (left, top, right, bottom)


def sleeping(when, **sleep):
    return w._in_sleep_window({"sleep": {"enabled": True, "start_h": 22, "end_h": 7, "days": [0, 1, 2, 3, 4],
                                         "all_day_days": [], **sleep}}, when)


def test_sleep_hours():
    monday = lambda hour: datetime(2026, 12, 28, hour)      # noqa: E731
    saturday = lambda hour: datetime(2027, 1, 2, hour)      # noqa: E731
    assert sleeping(monday(23)) and not sleeping(monday(12)) and not sleeping(monday(7))
    assert not sleeping(monday(3))                    # belongs to Sunday night
    assert sleeping(saturday(3)) and not sleeping(saturday(23))
    assert sleeping(saturday(12), all_day_days=[5])
    assert sleeping(monday(13), start_h=13, end_h=14) and not sleeping(monday(14), start_h=13, end_h=14)
    assert not sleeping(monday(23), enabled=False)


def test_stale_data_is_marked(cfg):
    store = data.DataStore(cfg)
    store.calendar.set({"events": [], "all_day": []})
    assert not pages.build_calendar_page(store).get("stale")
    store.calendar.fetched_at -= store.calendar.ttl * 2 + 1
    assert pages.build_calendar_page(store)["stale"]
