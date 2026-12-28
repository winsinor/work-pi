"""Tells systemd the display loop is still alive.

work-dashboard.service sets WatchdogSec: if ping() isn't called for that long,
systemd kills the service and starts it again. Only the display loop may ping —
a ping from any other thread would hide a frozen screen. Does nothing when not
started by systemd.
"""
from __future__ import annotations

import faulthandler
import os
import socket
import time

_PING_EVERY_S = 10   # the display loop can run 15×/s; systemd needs far fewer
_last_ping = float("-inf")


def start() -> None:
    """systemd stops a frozen service with SIGABRT; log where it was stuck."""
    faulthandler.enable()


def ping() -> None:
    global _last_ping
    address = os.environ.get("NOTIFY_SOCKET")
    now = time.monotonic()
    if not address or now - _last_ping < _PING_EVERY_S:
        return
    _last_ping = now
    if address.startswith("@"):   # abstract socket
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.settimeout(1)
            s.sendto(b"WATCHDOG=1", address)
    except OSError as exc:
        print(f"[watchdog] {exc}")
