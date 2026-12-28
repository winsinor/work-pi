import time

import pytest
from PIL import ImageDraw

import stats
from drawing import rotate_rgb565


class Fixed:
    def __init__(self, **values):
        self.values = values

    def get(self):
        return self.values


FULL = dict(cpu_pct=42.0, ram_used=300 << 20, ram_total=512 << 20, disk_used=5 << 30, disk_total=29 << 30,
            temp_c=48.3, rx_bps=2048.0, tx_bps=10.0, uptime_s=93784)


@pytest.fixture
def texts(monkeypatch):
    drawn = []
    real = ImageDraw.ImageDraw.text
    monkeypatch.setattr(ImageDraw.ImageDraw, "text",
                        lambda self, xy, text, *a, **k: drawn.append(text) or real(self, xy, text, *a, **k))
    return drawn


def test_overlay_shows_the_values(texts):
    frame = stats.render_stats_rgb565(Fixed(**FULL), 320, 240)
    assert len(frame) == 320 * 240 * 2
    for text in ("42%", "59%", "17%", "TEMP 48.3 C", "MEM 300.0 MB / 512.0 MB", "DOWN 2.0 KB/s",
                 "UPTIME 1d 2h 3m", "Hold to Power Off", "Hold to Deploy"):
        assert text in texts


def test_overlay_before_the_first_sample(texts):
    stats.render_stats_rgb565(Fixed(), 320, 240)
    assert "TEMP --" in texts and "0%" in texts


def test_overlay_can_be_turned_upside_down():
    normal = stats.render_stats_rgb565(Fixed(**FULL), 320, 240)
    assert stats.render_stats_rgb565(Fixed(**FULL), 320, 240, rotate_180=True) == rotate_rgb565(normal)


def test_monitor_reads_this_machine():
    monitor = stats.StatsMonitor()
    deadline = time.monotonic() + 5
    while not monitor.get() and time.monotonic() < deadline:
        time.sleep(0.02)
    sample = monitor.get()
    assert 0 < sample["ram_used"] < sample["ram_total"]
    assert 0 < sample["disk_used"] <= sample["disk_total"]
    assert sample["uptime_s"] > 0 and 0 <= sample["cpu_pct"] <= 100


def test_cpu_and_network_rates(monkeypatch):
    monkeypatch.setattr(stats.threading.Thread, "start", lambda self: None)
    monitor = stats.StatsMonitor()
    cpu = iter([(100, 200), (150, 300), (150, 300)])
    net = iter([(1000, 0), (5000, 0), (10, 0)])       # the last one: counters were reset
    clock = iter([10.0, 12.0, 13.0])
    monkeypatch.setattr(monitor, "_stat", lambda: next(cpu))
    monkeypatch.setattr(monitor, "_net_bytes", lambda: next(net))
    monkeypatch.setattr(stats.time, "monotonic", lambda: next(clock))
    seen = []
    for _ in range(3):
        monitor._sample()
        seen.append((monitor.get()["cpu_pct"], monitor.get()["rx_bps"]))
    assert seen == [(0.0, 0.0), (50.0, 2000.0), (0.0, 0.0)]


@pytest.mark.parametrize("seconds, text", [(59, "0m"), (3600, "1h 0m"), (90000, "1d 1h 0m")])
def test_uptime_text(seconds, text):
    assert stats._fmt_uptime(seconds) == text


@pytest.mark.parametrize("size, text", [(0, "0.0 B"), (1536, "1.5 KB"), (3 << 40, "3072.0 GB")])
def test_size_text(size, text):
    assert stats._fmt_bytes(size) == text
