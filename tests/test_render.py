import json
import os
import subprocess
import sys

import numpy as np
import pytest
from PIL import Image, ImageDraw

import data
import drawing
from demo_pages import DEMO_PAGES
import pages
import page_layout
import render
import now_playing_page
import setup_server
import weather_icons

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT = next((p for p in ("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
                         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
             if os.path.exists(p)), None)


def boxes(page_name):
    layout = page_layout.load_layout(FONT, 320, 240)
    info = {}
    render.render_page_pil(DEMO_PAGES[page_name], layout, _out=info)
    return info["line_centers"]


@pytest.mark.parametrize("name", sorted(DEMO_PAGES))
def test_demo_pages_render(name):
    layout = page_layout.load_layout(FONT, 320, 240)
    for rotate in (False, True):
        frame = render.render_page_rgb565(DEMO_PAGES[name], layout, rotate_180=rotate)
        assert len(frame) == 320 * 240 * 2


def test_calendar_lines_are_in_order_and_apart():
    centers = boxes("calendar")
    assert len(centers) == 5
    assert all(b - a >= 15 for a, b in zip(centers, centers[1:]))


OLD_CALENDAR = [{"y": 48, "h": 28}, {"y": 105, "h": 34}, {"y": 156, "h": 27}, {"y": 201, "h": 17}]


def test_old_four_line_calendar_layout_is_migrated():
    positions = page_layout.apply_layout_overrides({"line_positions": {"calendar": OLD_CALENDAR}})
    ys = [p["y"] for p in positions["line_positions"]["calendar"]]
    assert ys[:3] == [48, 105, 156] and ys[4] == 201 and 156 < ys[3] < 201


def test_deploy_merge_migrates_the_same_way(tmp_path):
    inst = tmp_path / "layout.json"
    inst.write_text(json.dumps({"pages": {}, "line_positions": {"calendar": OLD_CALENDAR}}))
    cmd = [sys.executable, os.path.join(ROOT, "merge_layout.py"),
           os.path.join(ROOT, "work_layout.json"), str(inst)]
    for _ in range(2):   # running it again must change nothing
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)
        ys = [p["y"] for p in json.loads(inst.read_text())["line_positions"]["calendar"]]
        assert ys == [48, 105, 156, 179, 201]


@pytest.mark.parametrize("overrides", [
    {"aqi": {"cx": None}}, {"icon": {"radius": 0}}, {"icon": {"radius": None}},
    {"icon": {"radius": 1}}, {"line_positions": {"forecast": {"0": {"h": 40}}}},
    {"line_positions": {"forecast": [None, None]}}, {"line_positions": None},
    {"icon": None}, {"aqi": {"cx": 0, "y": None}},
])
def test_odd_layout_values_do_not_crash(overrides):
    png, _ = setup_server._render_preview("forecast", overrides, None, 1)
    assert png.startswith(b"\x89PNG")


@pytest.mark.parametrize("title,whole", [
    ("Californication", True), ("Untitled/Unmastered", True),
    ("Bittersweet Symphony", True), ("Supercalifragilisticexpialidocious", False),
])
def test_spotify_title_shrinks_before_truncating(title, whole):
    layout = page_layout.load_layout(FONT, 320, 240)
    draw = ImageDraw.Draw(Image.new("RGB", (320, 240)))
    _, one, two, _ = now_playing_page._wrap_title(draw, title, 154, layout)
    assert (f"{one} {two}".strip() == title) == whole


def test_new_page_never_gets_an_old_pages_frame():
    """Python reuses the id() of freed objects, so the cache must not key on it."""
    layout = page_layout.load_layout(FONT, 320, 240)
    title = "Quarterly planning review with the whole leadership team " * 4   # scrolls, so it's cached

    def lines(countdown):
        return [{"text": title, "wrap": True, "color": "white"},
                {"text": countdown, "size": 3, "color": "red"}]

    def countdown_pixels(p):
        return render.render_page_rgb565(p, layout)[320 * 2 * 88:320 * 2 * 122]

    old = {"_name": "calendar", "title": "Calendar", "lines": lines("in 58 min")}
    before = countdown_pixels(old)
    later  = lines("in 1 min")
    del old   # CPython hands this memory to the next dict created
    new = {"_name": "calendar", "title": "Calendar", "lines": later}
    assert countdown_pixels(new) != before


def test_phone_photo_rotation_tag_is_applied(tmp_path):
    path = tmp_path / "p.jpg"
    img = Image.new("RGB", (400, 300), "blue")
    img.paste("red", (0, 0, 400, 100))          # red along the stored top edge
    exif = Image.Exif()
    exif[0x0112] = 6                            # display rotated 90° clockwise
    img.save(path, exif=exif)
    out = render.render_page_pil({"_name": "custom_image", "image_path": str(path)},
                                 page_layout.load_layout(FONT, 320, 240))
    r, g, b = out.getpixel((310, 120))          # so it belongs on the right
    assert r > 200 and b < 80
    r, g, b = out.getpixel((20, 120))
    assert b > 200 and r < 80


def test_error_pages_are_not_cut_off(cfg):
    layout = page_layout.load_layout(FONT, 320, 240)
    store = data.DataStore(cfg)
    store.weather.error = store.calendar.error = "Check network connection"
    for page in (pages.build_weather_page(store), pages.build_calendar_page(store)):
        moved = {**layout, "line_positions": {page["_name"]: [{"y": 5, "h": 60, "x": 10}]}}
        assert (render.render_page_pil(page, layout).tobytes()
                == render.render_page_pil(page, moved).tobytes())


# ── Weather page ──────────────────────────────────────────────────────────────

def weather_store(cfg, code=2, temp=50.0, aqi=42):
    store = data.DataStore(cfg)
    store.weather.set({
        "current": {"temperature_2m": temp, "weather_code": code, "wind_speed_10m": 9,
                    "relative_humidity_2m": 55, "wind_direction_10m": 200},
        "daily": {"temperature_2m_max": [temp], "temperature_2m_min": [temp],
                  "sunrise": ["2026-12-28T07:50"], "sunset": ["2026-12-28T17:10"]},
        "hourly": {"time": [], "temperature_2m": [], "precipitation_probability": [], "weather_code": []},
    })
    store.aqi.set({"aqi": aqi})
    return store


OPEN_METEO_CODES = [0, 1, 2, 3, 45, 48, 51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77,
                    80, 81, 82, 85, 86, 95, 96, 99]


@pytest.mark.parametrize("code", OPEN_METEO_CODES)
def test_every_weather_code_has_icon_and_description(cfg, code):
    page = pages.build_weather_page(weather_store(cfg, code))
    assert page["lines"][1]["text"]
    assert page["weather_icon"] in ("sun", "cloud", "partly_cloudy", "rain", "heavy_rain",
                                    "thunderstorm", "snow", "fog")
    if code in (77, 85, 86):
        assert page["weather_icon"] == "snow"


def test_line_positions_do_not_shift_for_unknown_codes(cfg):
    known, odd = (pages.build_weather_page(weather_store(cfg, c)) for c in (2, 42))
    assert odd["lines"][2] == known["lines"][2]


def test_no_minus_zero(cfg):
    assert pages.build_weather_page(weather_store(cfg, temp=-0.3))["lines"][0]["text"] == "0°F"


def test_three_digit_temperature_clears_the_aqi_value(cfg):
    layout = page_layout.load_layout(FONT, 320, 240)
    page = pages.build_weather_page(weather_store(cfg, temp=104, aqi=155))
    with_aqi = render.render_page_pil(page, layout).copy()
    bare = render.render_page_pil({**page, "lines": []}, layout).copy()
    x0 = layout["aqi"]["cx"] - 24
    box = (x0, 0, x0 + 48, 45)
    assert with_aqi.crop(box).tobytes() == bare.crop(box).tobytes()


def test_same_picture_with_and_without_numpy(monkeypatch):
    """The slow path only runs on a Pi without numpy, so nobody would notice it breaking."""
    monkeypatch.setattr(now_playing_page.time, "time", lambda: 1000.0)   # holds the progress bar still
    layout = page_layout.load_layout(FONT, 320, 240)
    fast = {name: render.render_page_rgb565(page, layout, True) for name, page in DEMO_PAGES.items()}
    monkeypatch.setattr(drawing, "NUMPY", False)
    render.invalidate_layout_cache()
    for name, page in DEMO_PAGES.items():
        slow = render.render_page_rgb565(page, layout, True)
        assert len(slow) == len(fast[name])
        # Gradients round differently by at most one step per colour
        a, b = (np.frombuffer(f, "<u2").astype(int) for f in (slow, fast[name]))
        for shift, mask in ((11, 31), (5, 63), (0, 31)):
            assert abs((a >> shift & mask) - (b >> shift & mask)).max() <= 1, name


@pytest.mark.parametrize("files", [True, False])
def test_every_weather_icon_draws_something(monkeypatch, files):
    monkeypatch.setattr(weather_icons, "_static_icon_cache", {})
    if not files:
        monkeypatch.setattr(weather_icons, "_ICONS_DIR", "/nonexistent")
    seen = set()
    for name in sorted(set(data.WMO_ICONS.values())):
        img = Image.new("RGB", (100, 100))
        weather_icons.draw_weather_icon(img, ImageDraw.Draw(img), name, 50, 50, 40)
        assert img.getbbox(), name
        seen.add(img.tobytes())
    assert len(seen) >= 6


@pytest.mark.parametrize("size", [(480, 320), (160, 128)])
def test_layout_scales_to_other_displays(size):
    render.invalidate_layout_cache()
    layout = page_layout.load_layout(FONT, *size)
    assert (layout["canvas"]["width"], layout["canvas"]["height"]) == size
    for name in ("forecast", "calendar", "commute"):
        info = {}
        img = render.render_page_pil(DEMO_PAGES[name], layout, _out=info)
        assert img.size == size
        assert all(0 <= y <= size[1] for y in info["line_centers"] if y is not None), name


def test_timing_report_runs():
    out = subprocess.run([sys.executable, "timing_report.py"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    assert "Changing pages uses about" in out.stdout


def test_screen_format_matches_the_definition():
    rng = np.random.default_rng(1)
    pixels = rng.integers(0, 256, (24, 32, 3), np.uint8)
    got = drawing.to_rgb565_array(Image.fromarray(pixels))
    for y, x in np.ndindex(24, 32):
        r, g, b = map(int, pixels[y, x])
        assert got[y, x] == (r >> 3) << 11 | (g >> 2) << 5 | b >> 3


@pytest.mark.parametrize("size", [(320, 240), (128, 160)])
def test_glow_matches_the_definition(size):
    edge, center = (160, 62, 29), (3, 0, 9)
    img = Image.new("RGB", size)
    drawing.fill_vignette(img, edge, center)
    for x in range(0, size[0], 7):
        for y in (0, 1, 5, 13, 29, size[1] // 2, size[1] - 1):
            want = drawing.vignette_at(edge, center, x, y, *size)
            assert all(abs(a - b) <= 1 for a, b in zip(img.getpixel((x, y)), want)), (x, y)
