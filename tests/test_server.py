"""The setup server, driven over real HTTP."""
import http.client
import io
import json
import socket
import threading
import time

import pytest
from PIL import Image

import config
import setup_server as ss


@pytest.fixture
def server(tmp_path, monkeypatch):
    class Done:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(ss.subprocess, "run", lambda *a, **k: Done())
    monkeypatch.setattr(ss, "_CUSTOM_IMAGES_DIR", str(tmp_path / "img"))
    monkeypatch.setattr(ss, "_LAYOUT_FILE", str(tmp_path / "layout.json"))
    monkeypatch.setattr(ss, "_login_fails", {})
    monkeypatch.setattr(ss, "_server", None)
    ss.config_saved.clear()
    cfg = config.load()
    cfg["setup_bind"] = "localhost"
    cfg["addresses"].update(home="h", work="w")
    cfg["api_keys"]["tomtom"] = "secret-key"
    config.save(cfg)
    ss.start(0)
    yield ss._server.server_address[1]
    ss.stop()


def call(port, method, path, body=None, headers=None, timeout=5):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    if isinstance(body, (dict, list)):
        body = json.dumps(body)
    conn.request(method, path, body, headers or {})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data, resp


def test_idle_connection_does_not_block_others(server):
    idle = [socket.create_connection(("127.0.0.1", server)) for _ in range(3)]
    try:
        started = time.time()
        assert call(server, "GET", "/api/config")[0] == 200
        assert time.time() - started < 2
    finally:
        for s in idle:
            s.close()


def test_spotify_callback_escapes_html(server):
    _, body, _ = call(server, "GET", "/spotify/callback?error=%3Cscript%3Ealert(1)%3C/script%3E")
    assert b"<script>alert" not in body and b"&lt;script&gt;" in body


@pytest.mark.parametrize("bad", [
    {"display": None}, {"setup_port": 0}, {"display": {"width": 0}}, [], "x", {"weather": {"update_interval_s": None}},
])
def test_bad_settings_are_refused_and_nothing_changes(server, bad):
    before = config.load()
    status, body, _ = call(server, "POST", "/api/config", json.dumps(bad))
    assert status == 400 and json.loads(body)["error"]
    assert config.load() == before
    assert not ss.config_saved.is_set()


def test_masked_secret_round_trip(server):
    shown = json.loads(call(server, "GET", "/api/config")[1])
    assert shown["api_keys"]["tomtom"] == "__SAVED__" and "auth" not in shown
    assert call(server, "POST", "/api/config", shown)[0] == 200
    assert config.load()["api_keys"]["tomtom"] == "secret-key"


def test_parallel_saves_do_not_lose_changes(server):
    keys = ["home", "work", "waypoint"]
    threads = [threading.Thread(target=call, args=(server, "POST", "/api/config", {"addresses": {k: "new"}}))
               for k in keys]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert [config.load()["addresses"][k] for k in keys] == ["new"] * 3


def test_password_gate_and_parallel_guess_limit(server):
    assert call(server, "POST", "/api/auth/set-password", {"new": "longenough"})[0] == 200
    assert call(server, "GET", "/api/config")[0] == 401
    status, _, resp = call(server, "POST", "/api/auth/login", {"password": "longenough"})
    cookie = resp.getheader("Set-Cookie").split(";")[0]
    assert status == 200
    assert call(server, "GET", "/api/config", headers={"Cookie": cookie})[0] == 200

    codes = []
    threads = [threading.Thread(target=lambda: codes.append(
        call(server, "POST", "/api/auth/login", {"password": "wrong"}, timeout=30)[0])) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == [401] * 8 + [429] * 12


def upload(port, name, data):
    body = (b'--B\r\nContent-Disposition: form-data; name="image"; filename="' + name.encode()
            + b'"\r\nContent-Type: image/png\r\n\r\n' + data + b"\r\n--B--\r\n")
    return call(port, "POST", "/api/upload-image", body,
                {"Content-Type": "multipart/form-data; boundary=B"})[0]


def test_only_real_images_are_accepted(server):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, "PNG")
    assert upload(server, "fake.png", b"not an image") == 400
    assert upload(server, "ok.png", buf.getvalue()) == 200
    assert json.loads(call(server, "GET", "/api/custom-images")[1])["images"] == ["ok.png"]


def test_layout_save_refuses_junk(server):
    assert call(server, "POST", "/work/layout/save", "[]")[0] == 400
    assert call(server, "POST", "/work/layout/save", "")[0] == 400
    assert call(server, "POST", "/work/layout/save", {"icon": {"radius": 40}})[0] == 200
    assert json.loads(call(server, "GET", "/work/layout")[1])["icon"]["radius"] == 40


def test_private_files_stay_private(server):
    for path in ("/editor/../config.json", "/icons/../config.json", "/editor/%2e%2e/config.json"):
        assert call(server, "GET", path)[0] in (403, 404)


def test_wifi_names_may_contain_colons():
    assert ss._nmcli_fields(r"Cafe\: Guest:80:WPA2") == ["Cafe: Guest", "80", "WPA2"]


def test_second_start_reports_the_real_address(server):
    assert ss.start(server) == "127.0.0.1"


def test_moves_to_tailscale_once_it_is_up(monkeypatch):
    """127.0.0.2 stands in for the Tailscale address that appears after boot."""
    address = [None]
    monkeypatch.setattr(ss, "_server", None)
    monkeypatch.setattr(ss, "_BIND_RETRY_S", 0.05)
    monkeypatch.setattr(ss, "_tailscale_ip", lambda: address[0])
    cfg = config.load()
    cfg["setup_bind"] = "tailscale"
    config.save(cfg)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    try:
        assert ss.start(port) == "127.0.0.1"
        address[0] = "127.0.0.2"
        deadline = time.time() + 5
        while ss.start(port) != "127.0.0.2" and time.time() < deadline:
            time.sleep(0.05)
        assert ss.start(port) == "127.0.0.2"
        time.sleep(0.7)   # old listener winds down
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", port), timeout=1)
        socket.create_connection(("127.0.0.2", port), timeout=1).close()
    finally:
        ss.stop()
