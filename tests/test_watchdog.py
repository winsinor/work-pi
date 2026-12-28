"""The display loop must report in, and only while it's really running."""
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

import setup_server
import watchdog
import work_display as w

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def systemd(tmp_path, monkeypatch):
    """The socket systemd listens on."""
    path = str(tmp_path / "notify")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(path)
    sock.settimeout(0.05)
    monkeypatch.setenv("NOTIFY_SOCKET", path)
    monkeypatch.setattr(watchdog, "_last_ping", float("-inf"))
    monkeypatch.setattr(watchdog, "_PING_EVERY_S", 0)

    def pings():
        count = 0
        while True:
            try:
                assert sock.recv(100) == b"WATCHDOG=1"
                count += 1
            except socket.timeout:
                return count
    yield pings
    sock.close()


def test_ping_reaches_systemd_but_not_too_often(systemd, monkeypatch):
    monkeypatch.setattr(watchdog, "_PING_EVERY_S", 10)
    for _ in range(50):
        watchdog.ping()
    assert systemd() == 1


def test_ping_is_harmless_without_systemd(monkeypatch, tmp_path):
    monkeypatch.setattr(watchdog, "_PING_EVERY_S", 0)
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
    watchdog.ping()
    monkeypatch.setenv("NOTIFY_SOCKET", str(tmp_path / "gone"))
    watchdog.ping()


def test_every_loop_step_pings(systemd, cfg, monkeypatch):
    dash = w.Dashboard(cfg, w.Screen(cfg))
    monkeypatch.setattr(dash, "_wait", lambda timeout: None)
    monkeypatch.setattr(w, "_write_frame", lambda *a: None)
    for _ in range(3):
        assert dash.step()
    dash.stats_on = True
    dash.step()
    cfg["sleep"].update(enabled=True, all_day_days=list(range(7)))
    dash.step()
    w._fetch_gate.set()
    assert systemd() == 5


def test_a_stuck_display_stops_pinging(systemd, cfg, monkeypatch):
    stuck, free = threading.Event(), threading.Event()

    def write(*args):
        stuck.set()
        free.wait(5)
    monkeypatch.setattr(w, "_write_frame", write)
    dash = w.Dashboard(cfg, w.Screen(cfg))
    thread = threading.Thread(target=dash.step, daemon=True)
    thread.start()
    assert stuck.wait(5)
    systemd()               # the ping from before it got stuck
    time.sleep(0.3)
    assert systemd() == 0   # nothing else keeps a frozen screen "alive"
    dash.next_page()
    free.set()
    thread.join(3)


def test_long_deploy_and_setup_keep_pinging(systemd, cfg, monkeypatch):
    proc = subprocess.Popen(["sleep", "0.2"])
    assert w._wait_for(proc, 10) == 0
    assert systemd() >= 1

    monkeypatch.setattr(setup_server, "start", lambda port: "127.0.0.1")
    saved = threading.Event()
    saved.set()
    monkeypatch.setattr(setup_server, "config_saved", saved)
    monkeypatch.setattr(w, "_write_frame", lambda *a: None)
    monkeypatch.setattr(w, "_restart", lambda: None)
    w._run_setup_mode(8080, w.Screen(cfg))
    assert systemd() == 1


def test_a_frozen_program_logs_where_it_was_stuck():
    """systemd sends SIGABRT; the log should then name the function."""
    code = ("import watchdog, time, os, signal, threading\n"
            "watchdog.start()\n"
            "threading.Timer(0.2, lambda: os.kill(os.getpid(), signal.SIGABRT)).start()\n"
            "def stuck_here(): time.sleep(30)\n"
            "stuck_here()\n")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode != 0 and "stuck_here" in result.stderr


def test_waits_are_shorter_than_the_limit():
    """WatchdogSec in the unit has to outlast the longest gap between pings."""
    with open(os.path.join(ROOT, "work-dashboard.service")) as f:
        limit = next(int(line.split("=")[1]) for line in f if line.startswith("WatchdogSec="))
    # The longest: 45s for the first data, 60s to the next minute, 120s after power off
    assert limit >= 240
