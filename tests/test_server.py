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


# ── Every address the pages use ───────────────────────────────────────────────

def test_every_route_has_a_handler_that_accepts_the_call():
    import inspect
    handler = ss.SetupHandler
    for names, args in ((handler._GET.values(), 1), ([m for _, m in handler._GET_PREFIX], 2),
                        (handler._POST.values(), 2), ([m for _, m in handler._POST_PREFIX], 3)):
        for name in names:
            assert len(inspect.signature(getattr(handler, name)).parameters) == args, name


@pytest.mark.parametrize("path, content_type", [
    ("/", "text/html"), ("/setup", "text/html"), ("/editor/work", "text/html"),
    ("/work/editor/app.js", "javascript"), ("/icons/fog.png", "image/png"),
    ("/work/icon/sun", "image/png"), ("/work/layout", "application/json"),
    ("/api/auth/status", "application/json"), ("/api/wifi/scan", "application/json"),
    ("/api/wifi/status", "application/json"), ("/api/custom-images", "application/json"),
    ("/api/spotify/status", "application/json"), ("/api/spotify/redirect-uri", "application/json"),
])
def test_pages_load(server, path, content_type):
    status, body, resp = call(server, "GET", path)
    assert status == 200 and body and content_type in resp.getheader("Content-Type")


def test_unknown_addresses(server):
    assert call(server, "GET", "/nope")[0] == 404
    assert call(server, "POST", "/nope", {})[0] == 404


@pytest.mark.parametrize("body", [b"", b"[]", b"null", b"{oops"])
@pytest.mark.parametrize("path", sorted(set(ss.SetupHandler._POST) - {"/api/auth/logout", "/api/upload-image"}))
def test_junk_is_refused_everywhere(server, path, body):
    assert call(server, "POST", path, body)[0] == 400
    assert not ss.config_saved.is_set()


def test_logout_ends_the_session(server):
    _, _, resp = call(server, "POST", "/api/auth/set-password", {"new": "longenough"})
    cookie = resp.getheader("Set-Cookie").split(";")[0]
    assert call(server, "GET", "/api/config")[0] == 401
    assert call(server, "GET", "/api/config", headers={"Cookie": cookie})[0] == 200
    status, _, resp = call(server, "POST", "/api/auth/logout", b"", {"Cookie": cookie})
    assert status == 200 and "Max-Age=0" in resp.getheader("Set-Cookie")


@pytest.mark.parametrize("rotation", [0, 180])
def test_screenshot_is_upright(server, tmp_path, rotation):
    red, blue = b"\x00\xf8", b"\x1f\x00"
    pixels = red + blue * (320 * 240 - 1)
    if rotation:
        pixels = blue * (320 * 240 - 1) + red
    (tmp_path / "fb").write_bytes(pixels)
    cfg = config.load()
    cfg["display"].update(framebuffer=str(tmp_path / "fb"), width=320, height=240, rotation=rotation)
    config.save(cfg)
    img = Image.open(io.BytesIO(call(server, "GET", "/api/screenshot")[1]))
    assert img.size == (320, 240)
    assert img.getpixel((0, 0)) == (248, 0, 0) and img.getpixel((1, 0)) == (0, 0, 248)


def test_location_lookup(server, monkeypatch):
    replies = {"nominatim": [{"lat": "42.3", "lon": "-83.0", "display_name": "Detroit"}],
               "timeapi": {"timeZone": "America/Detroit"}}

    def get_json(url):
        reply = next(v for k, v in replies.items() if k in url)
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(ss, "_get_json", get_json)
    look = lambda: call(server, "GET", "/api/geocode?q=Detroit%20MI")   # noqa: E731
    assert json.loads(look()[1]) == {"lat": 42.3, "lon": -83.0, "display_name": "Detroit",
                                     "timezone": "America/Detroit"}
    replies["timeapi"] = OSError("down")
    assert "timezone" not in json.loads(look()[1])
    replies["nominatim"] = []
    assert look()[0] == 404
    replies["nominatim"] = OSError("down")
    assert look()[0] == 502
    assert call(server, "GET", "/api/geocode")[0] == 400


def test_editor_preview(server):
    status, body, resp = call(server, "POST", "/work/preview/calendar?scale=2", b"{}")
    assert status == 200 and Image.open(io.BytesIO(body)).size == (640, 480)
    assert all(isinstance(y, int) for y in json.loads(resp.getheader("X-Line-Centers")))


def test_upload_then_delete_image(server):
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, "PNG")
    body = (b'--X\r\nContent-Disposition: form-data; name="image"; filename="a.png"\r\n\r\n'
            + buf.getvalue() + b"\r\n--X--\r\n")
    headers = {"Content-Type": "multipart/form-data; boundary=X"}
    assert call(server, "POST", "/api/upload-image", body, headers)[0] == 200
    listed = lambda: json.loads(call(server, "GET", "/api/custom-images")[1])["images"]   # noqa: E731
    assert listed() == ["a.png"]
    assert call(server, "POST", "/api/delete-image", {"filename": "../layout.json"})[0] == 400
    assert call(server, "POST", "/api/delete-image", {"filename": "a.png"})[0] == 200
    assert listed() == []


def test_joining_wifi_remembers_it(server, monkeypatch):
    monkeypatch.setattr(ss, "_NM_UNMANAGED_CONF", "/nonexistent")
    monkeypatch.setattr(ss, "_wifi_connect", lambda ssid, pw: {"status": "connected", "ip": "10.0.0.2"})
    assert call(server, "POST", "/api/wifi/connect", {"ssid": "Home", "password": "pw"})[0] == 200
    assert config.load()["wifi"] == {"ssid": "Home", "password": "pw"}


# ── Navidrome ─────────────────────────────────────────────────────────────────

NAV = {"url": "http://nas:4533", "username": "win", "password": "pw"}


@pytest.mark.parametrize("failure, message", [
    (None, None),
    (ss.TryLater("x", 1), "Wrong username or password"),
    (ss.requests.exceptions.ConnectionError("secret detail"), "Can't reach that address from the Pi"),
    (ss.requests.exceptions.InvalidURL("x"), "Can't reach that address from the Pi"),
    (ss.requests.exceptions.SSLError("x"), "Secure connection failed"),
    (RuntimeError("That address isn't a Navidrome server"), "isn't a Navidrome server"),
])
def test_navidrome_test_button(server, monkeypatch, failure, message):
    def navidrome_call(*args):
        assert args == ("http://nas:4533", "win", "pw", "ping")
        if failure:
            raise failure
    monkeypatch.setattr(ss, "navidrome_call", navidrome_call)
    status, body, _ = call(server, "POST", "/api/navidrome/test", NAV)
    if message:
        assert status == 502 and message in json.loads(body)["error"]
    else:
        assert status == 200


def test_saved_navidrome_password_is_hidden_and_only_used_for_its_server(server, monkeypatch):
    used = []
    monkeypatch.setattr(ss, "navidrome_call", lambda *args: used.append(args))
    assert call(server, "POST", "/api/config", {"navidrome": NAV})[0] == 200
    shown = json.loads(call(server, "GET", "/api/config")[1])["navidrome"]
    assert shown["password"] == ss._SECRET_SENTINEL
    assert call(server, "POST", "/api/navidrome/test", {**shown, "url": "nas:4533/"})[0] == 200
    assert used[0][2] == "pw"
    assert call(server, "POST", "/api/navidrome/test", {**shown, "url": "http://elsewhere"})[0] == 400
    assert len(used) == 1


# ── WiFi, Tailscale and Spotify sign-in ───────────────────────────────────────

class Output:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def answers(monkeypatch, replies):
    """Fake command output, chosen by the first words of the command."""
    ran = []

    def run(cmd, **kwargs):
        ran.append(cmd)
        reply = next((r for start, r in replies.items() if " ".join(cmd).startswith(start)), Output())
        if isinstance(reply, Exception):
            raise reply
        return reply
    monkeypatch.setattr(ss.subprocess, "run", run)
    return ran


def test_wifi_scan_and_status(monkeypatch):
    answers(monkeypatch, {
        "nmcli -t -f SSID": Output("Weak:20:WPA2\nHome\\:5G:80:WPA2\nHome\\:5G:60:WPA2\n:50:WPA2\nCafe::\n"),
        "nmcli -t -f ACTIVE": Output("no:Weak\nyes:Home\\:5G\n")})
    assert ss._wifi_scan() == [
        {"ssid": "Home:5G", "signal": 80, "security": "WPA2"},
        {"ssid": "Weak", "signal": 20, "security": "WPA2"},
        {"ssid": "Cafe", "signal": 0, "security": "Open"}]
    assert ss._wifi_status() == {"status": "connected", "ssid": "Home:5G"}
    answers(monkeypatch, {"nmcli": FileNotFoundError("nmcli")})
    assert "error" in ss._wifi_scan()[0]
    assert ss._wifi_status()["status"] == "unknown"


@pytest.mark.parametrize("cli, interfaces, expected", [
    (Output("100.101.102.103\n"), Output(), "100.101.102.103"),
    (FileNotFoundError("tailscale"), Output("3: tailscale0    inet 100.64.0.9/32 scope global"), "100.64.0.9"),
    (Output(), Output("2: wlan0    inet 192.168.1.5/24 scope global"), None),
])
def test_finding_the_tailscale_address(monkeypatch, cli, interfaces, expected):
    answers(monkeypatch, {"tailscale": cli, "ip -4": interfaces})
    assert ss._tailscale_ip() == expected
    # Without one it must stay private, never open to the whole network
    assert ss._resolve_bind("tailscale")[0] == (expected or "127.0.0.1")


def test_spotify_sign_in(server, monkeypatch):
    call(server, "POST", "/api/config", {"spotify": {"client_id": "id", "client_secret": "s"}})
    status = lambda: json.loads(call(server, "GET", "/api/spotify/status")[1])   # noqa: E731
    assert status() == {"connected": False, "has_credentials": True}
    assert "client_id=id" in json.loads(call(server, "GET", "/api/spotify/auth-url")[1])["auth_url"]
    sent = []

    def urlopen(req, timeout):
        sent.append(req.data)
        return io.BytesIO(b'{"refresh_token": "fresh"}')
    monkeypatch.setattr(ss.urllib.request, "urlopen", urlopen)
    assert b"Spotify connected" in call(server, "GET", "/spotify/callback?code=abc")[1]
    assert b"code=abc" in sent[0]
    assert config.load()["spotify"]["refresh_token"] == "fresh"
    assert status()["connected"]

    def refuse(req, timeout):
        raise OSError("<b>refused</b>")
    monkeypatch.setattr(ss.urllib.request, "urlopen", refuse)
    body = call(server, "GET", "/spotify/callback?code=abc")[1]
    assert b"exchange failed" in body and b"<b>refused" not in body
