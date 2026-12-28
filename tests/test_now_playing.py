"""Spotify and Navidrome. The Navidrome replies are copied from a real 0.63 server."""
import hashlib
import io
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from PIL import Image

import data
import now_playing
import now_playing_page
import pages
import work_display

class Reply:
    def __init__(self, body=None, status=200, headers=None):
        self.body, self.status_code, self.headers = body, status, headers or {}

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise now_playing.requests.HTTPError(str(self.status_code))


TRACK = {"name": "S", "artists": [{"name": "A"}], "duration_ms": 1, "album": {
    "name": "x", "images": [{"url": "u1", "width": None}, {"url": "u2", "width": 300}]}}


@pytest.fixture
def spotify(cfg, monkeypatch):
    monkeypatch.setattr(now_playing, "_spotify_access_token", lambda c: "t")
    now_playing._playlist_name_cache.clear()
    return data.DataStore(cfg)


def test_null_image_widths(spotify, monkeypatch):
    monkeypatch.setattr(now_playing.requests, "get", lambda *a, **k: Reply({"is_playing": True, "item": TRACK}))
    assert now_playing.fetch_spotify(spotify)["art"] == "u2"


def test_unreadable_playlist_is_asked_for_once(spotify, monkeypatch):
    calls = []

    def get(url, **k):
        calls.append(url)
        if "playlists" in url:
            return Reply(status=404)
        return Reply({"is_playing": True, "item": TRACK,
                      "context": {"type": "playlist", "uri": "spotify:playlist:1"}})
    monkeypatch.setattr(now_playing.requests, "get", get)
    for _ in range(5):
        now_playing.fetch_spotify(spotify)
    assert sum("playlists" in u for u in calls) == 1


def test_rate_limit_is_respected(spotify, monkeypatch):
    monkeypatch.setattr(now_playing.requests, "get", lambda *a, **k: Reply(status=429, headers={"Retry-After": "77"}))
    with pytest.raises(now_playing.TryLater) as info:
        now_playing.fetch_spotify(spotify)
    assert info.value.retry_after == 77


def test_song_disappears_when_we_lose_contact(spotify):
    spotify.spotify.set({"track": "Old"})
    assert now_playing.get_now_playing(spotify)
    spotify.spotify.fetched_at -= 120
    assert now_playing.get_now_playing(spotify) is None


# ── Navidrome ─────────────────────────────────────────────────────────────────

PASSWORD = "pa ss&wörd"


def entry(**changes):
    return {"id": "1", "title": "Song", "artist": "Artist", "album": "Album", "coverArt": "mf-1",
            "duration": 90, "username": "Win", "minutesAgo": 0, "playerId": 1, "playerName": "phone",
            "state": "playing", "positionMs": 31004, "playbackRate": 1, **changes}


@pytest.fixture
def navidrome(cfg):
    """A server that checks logins like the real one and lists `server.entries`."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            form = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
            server.requests.append((self.path, form))
            method = self.path.rsplit("/", 1)[1]
            if server.redirect:
                self.send_response(301)
                self.send_header("Location", server.redirect + self.path)
                self.end_headers()
                return
            token = hashlib.md5((PASSWORD + form["s"]).encode()).hexdigest()
            reply = {"status": "ok", "version": "1.16.1", "type": "navidrome"}
            if form["u"].lower() != "win" or form["t"] != token:
                reply = {"status": "failed", "error": {"code": 40, "message": "Wrong username or password"}}
            elif method == "getCoverArt":
                buf = io.BytesIO()
                Image.new("RGB", (300, 300), (200, 0, 0)).save(buf, "PNG")
                self.send_response(200)
                self.end_headers()
                self.wfile.write(buf.getvalue())
                return
            elif method == "getNowPlaying":
                reply["nowPlaying"] = {"entry": server.entries} if server.entries else {}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(server.raw or json.dumps({"subsonic-response": reply}).encode())

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.entries, server.requests, server.redirect, server.raw = [], [], None, None
    threading.Thread(target=server.serve_forever, daemon=True).start()
    cfg["navidrome"].update(url=f"127.0.0.1:{server.server_port}/", username="win", password=PASSWORD)
    server.store = data.DataStore(cfg)
    yield server
    server.shutdown()
    server.server_close()


def test_navidrome_track(navidrome):
    navidrome.entries = [entry()]
    assert now_playing.fetch_navidrome(navidrome.store) == {
        "source": "navidrome", "track": "Song", "artist": "Artist", "album": "Album", "playlist": "",
        "art": "navidrome:mf-1", "progress_ms": 31004, "duration_ms": 90000}


def test_navidrome_login_is_never_in_the_address(navidrome):
    now_playing.fetch_navidrome(navidrome.store)
    path, form = navidrome.requests[0]
    assert path == "/rest/getNowPlaying"
    assert PASSWORD not in form.values()


@pytest.mark.parametrize("entries, track", [
    ([], None),
    ([entry(username="bob", title="Bob's")], None),
    ([entry(username="bob", title="Bob's"), entry(title="Mine")], "Mine"),
    ([entry(state="paused")], None),
    ([entry(state="paused", title="Phone"), entry(title="Laptop")], "Laptop"),
    ([entry(state="starting")], "Song"),
])
def test_navidrome_picks_what_this_user_is_playing(navidrome, entries, track):
    navidrome.entries = entries
    assert (now_playing.fetch_navidrome(navidrome.store) or {}).get("track") == track


def test_older_navidrome_without_position(navidrome):
    old = entry(minutesAgo=1)
    for key in ("state", "positionMs", "playbackRate"):
        del old[key]
    navidrome.entries = [old]
    assert now_playing.fetch_navidrome(navidrome.store)["progress_ms"] == 60000
    navidrome.entries = [{**old, "minutesAgo": 7}]   # can't be past the end of the song
    assert now_playing.fetch_navidrome(navidrome.store)["progress_ms"] == 90000


def test_navidrome_song_without_tags_or_cover(navidrome):
    navidrome.entries = [{"id": "1", "title": "file", "username": "win"}]
    track = now_playing.fetch_navidrome(navidrome.store)
    assert track["art"] is None and track["artist"] == "" and track["duration_ms"] == 0
    navidrome.store.navidrome.set(track)
    assert pages.build_now_playing_page(navidrome.store)["track"] == "file"


def test_wrong_navidrome_login_is_not_repeated_every_poll(navidrome):
    navidrome.store.cfg["navidrome"]["password"] = "nope"
    with pytest.raises(now_playing.TryLater) as info:
        now_playing.fetch_navidrome(navidrome.store)
    assert info.value.retry_after >= 300


def test_navidrome_redirect_and_wrong_server_are_explained(navidrome):
    navidrome.redirect = "https://music.example"
    with pytest.raises(RuntimeError, match="redirects to https://music.example"):
        now_playing.fetch_navidrome(navidrome.store)
    navidrome.redirect, navidrome.raw = None, b"<html>router login</html>"
    with pytest.raises(RuntimeError, match="isn't a Navidrome server"):
        now_playing.fetch_navidrome(navidrome.store)


def test_navidrome_unused_unless_configured(cfg, monkeypatch):
    monkeypatch.setattr(now_playing.requests, "post", lambda *a, **k: pytest.fail("network call"))
    assert now_playing.fetch_navidrome(data.DataStore(cfg)) is None


def test_navidrome_wins_over_spotify_until_it_stops(navidrome):
    store = navidrome.store
    store.spotify.set({"track": "S"})
    store.navidrome.set({"track": "N"})
    assert now_playing.get_now_playing(store)["track"] == "N"
    store.navidrome.set(None)
    assert now_playing.get_now_playing(store)["track"] == "S"


def test_navidrome_cover_reaches_the_screen(navidrome, monkeypatch):
    navidrome.entries = [entry()]
    monkeypatch.setattr(now_playing_page, "_art_cache", {})
    stop = SystemExit()

    def sleep(seconds):
        raise stop
    monkeypatch.setattr(work_display.time, "sleep", sleep)
    store = navidrome.store
    with pytest.raises(SystemExit):   # one pass of the real fetch loop
        work_display._now_playing_loop("navidrome", store, store.navidrome, now_playing.fetch_navidrome)
    page = pages.build_now_playing_page(store)
    layout = {"canvas": {"width": 320, "height": 240}, "font": {"path": ""}}
    img = now_playing_page.render_now_playing(page, layout)
    assert img.getpixel((75, 120)) == (200, 0, 0)
    assert img.getpixel((10, 212)) == now_playing_page._BLUE


# ── Album art ─────────────────────────────────────────────────────────────────

def test_failed_art_is_not_retried_at_once(monkeypatch):
    monkeypatch.setattr(now_playing_page, "_art_cache", {})
    monkeypatch.setattr(now_playing_page, "_art_fail_at", {})
    calls = []
    for _ in range(5):
        now_playing_page.prefetch_art("u", lambda art: calls.append(art) or b"not an image")
    assert calls == ["u"]


def test_late_art_replaces_the_placeholder(monkeypatch):
    monkeypatch.setattr(now_playing_page, "_art_cache", {})
    now_playing_page.clear_frame_cache()
    page = {"source": "spotify", "track": "T", "art": "late", "duration_ms": 1000}
    layout = {"canvas": {"width": 320, "height": 240}, "font": {"path": ""}}
    before = now_playing_page.render_now_playing_fast(page, layout)
    now_playing_page._art_cache["late"] = Image.new("RGB", (150, 150), (0, 200, 0))
    assert now_playing_page.render_now_playing_fast(page, layout) != before


def test_progress_runs_between_polls_and_follows_seeks(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(now_playing_page.time, "time", lambda: clock[0])
    at = lambda ms: now_playing_page._interpolate_progress("song", ms, 200_000)   # noqa: E731
    assert at(10_000) == 10_000
    clock[0] += 5
    assert at(10_000) == 15_000
    assert at(16_000) == 15_000    # small drift is ignored, so the bar doesn't jitter
    assert at(90_000) == 90_000    # a seek isn't
    clock[0] += 500
    assert at(90_000) == 200_000


# ── Spotify, the rest of its replies ──────────────────────────────────────────

@pytest.mark.parametrize("reply", [Reply(status=204), Reply({"is_playing": False, "item": TRACK}),
                                   Reply({"is_playing": True, "item": None})])
def test_spotify_not_playing(spotify, monkeypatch, reply):
    monkeypatch.setattr(now_playing.requests, "get", lambda *a, **k: reply)
    assert now_playing.fetch_spotify(spotify) is None


def test_spotify_track(spotify, monkeypatch):
    monkeypatch.setattr(now_playing.requests, "get", lambda *a, **k: Reply(
        {"is_playing": True, "progress_ms": 5, "item": TRACK, "context": {"type": "collection"}}))
    assert now_playing.fetch_spotify(spotify) == {
        "source": "spotify", "track": "S", "artist": "A", "album": "x", "playlist": "Liked Songs",
        "art": "u2", "progress_ms": 5, "duration_ms": 1}


def test_spotify_token_is_reused_and_replaced_once_refused(cfg, monkeypatch):
    issued = []

    def post(url, **kwargs):
        issued.append(kwargs["data"]["refresh_token"])
        return Reply({"access_token": f"token{len(issued)}", "expires_in": 3600})
    used = []

    def get(url, headers, **kwargs):
        used.append(headers["Authorization"])
        return Reply(status=401 if len(used) == 2 else 204)
    monkeypatch.setattr(now_playing.requests, "post", post)
    monkeypatch.setattr(now_playing.requests, "get", get)
    monkeypatch.setattr(now_playing, "_spotify_token", {"access_token": None, "expires_at": 0.0})
    cfg["spotify"].update(client_id="i", client_secret="s", refresh_token="r")
    store = data.DataStore(cfg)
    now_playing.fetch_spotify(store)
    with pytest.raises(now_playing.requests.HTTPError):
        now_playing.fetch_spotify(store)
    now_playing.fetch_spotify(store)
    assert issued == ["r", "r"]
    assert used == ["Bearer token1", "Bearer token1", "Bearer token2"]


def test_spotify_unused_unless_connected(cfg, monkeypatch):
    monkeypatch.setattr(now_playing.requests, "post", lambda *a, **k: pytest.fail("network call"))
    monkeypatch.setattr(now_playing, "_spotify_token", {"access_token": None, "expires_at": 0.0})
    assert now_playing.fetch_spotify(data.DataStore(cfg)) is None


def test_logo_is_loaded_by_the_fetch_thread(cfg, monkeypatch, tmp_path):
    """The first load is slow on the Pi, so drawing mustn't be what triggers it."""
    logo = tmp_path / "logo.png"
    Image.new("RGBA", (3000, 900), (29, 185, 84, 255)).save(logo)
    monkeypatch.setattr(now_playing_page, "_SPOTIFY_LOGO_FILE", str(logo))
    monkeypatch.setattr(now_playing_page, "_spotify_logo_cache", {})

    def sleep(seconds):
        raise SystemExit
    monkeypatch.setattr(work_display.time, "sleep", sleep)
    store = data.DataStore(cfg)
    track = {"source": "spotify", "track": "T", "art": None}
    with pytest.raises(SystemExit):
        work_display._now_playing_loop("spotify", store, store.spotify, lambda s: track)
    monkeypatch.setattr(now_playing_page.Image, "open", lambda *a: pytest.fail("loaded while drawing"))
    layout = {"canvas": {"width": 320, "height": 240}, "font": {"path": ""}}
    assert now_playing_page.render_now_playing(track, layout).getpixel((300, 20)) == (29, 185, 84)
