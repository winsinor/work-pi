"""What's playing right now, from Spotify and/or a Navidrome server.

Each fetch_*() returns a track dict, or None when nothing is playing:
source, track, artist, album, playlist, art, progress_ms, duration_ms.
`art` identifies the cover image; pass it to fetch_art(). Like data.py, only
background threads may call the fetchers.
"""
from __future__ import annotations

import base64
import hashlib
import secrets
import time

import requests

import config
from data import DataStore


class TryLater(RuntimeError):
    """Don't ask this service again for a while."""

    def __init__(self, reason: str, retry_after: float):
        super().__init__(f"{reason}, retrying in {retry_after:.0f}s")
        self.retry_after = retry_after


# Hide the page if we can't confirm for this long that the track is still playing
_MAX_AGE_S = 60.0


def get_now_playing(store: DataStore) -> dict | None:
    """The cached track. Navidrome wins if both are playing."""
    for cache in (store.navidrome, store.spotify):
        if cache.get() and cache.age() <= max(_MAX_AGE_S, 3 * cache.ttl):
            return cache.get()
    return None


def fetch_art(cfg: dict, art: str) -> bytes:
    """Download the cover image named by a track's `art`."""
    if art.startswith(_NAVIDROME_ART):
        nav = cfg["navidrome"]
        r = _navidrome_post(nav["url"], nav["username"], nav["password"], "getCoverArt",
                            id=art[len(_NAVIDROME_ART):], size=300)
        return r.content
    r = requests.get(art, timeout=6)
    r.raise_for_status()
    return r.content


# ── Navidrome ─────────────────────────────────────────────────────────────────────
#
# Uses the Subsonic API: https://www.navidrome.org/docs/developers/subsonic-api/

_NAVIDROME_ART = "navidrome:"
_WRONG_LOGIN   = 40      # Subsonic error code
_LOGIN_RETRY_S = 600.0   # Navidrome locks out clients that keep failing to log in


def navidrome_url(url: str) -> str:
    """Clean up a typed server address: scheme optional, no trailing slash."""
    url = (url or "").strip().rstrip("/")
    return url if not url or "://" in url else f"http://{url}"


def navidrome_configured(cfg: dict) -> bool:
    nav = cfg.get("navidrome") or {}
    return all((nav.get(k) or "").strip() for k in ("url", "username", "password"))


def _navidrome_post(url: str, username: str, password: str, method: str, **params):
    # Sent as a form so the login never appears in a URL, which proxies log.
    # The API wants md5(password + random salt) instead of the password.
    salt = secrets.token_hex(8)
    r = requests.post(
        f"{navidrome_url(url)}/rest/{method}",
        data={"u": username.strip(), "s": salt, "t": hashlib.md5((password + salt).encode()).hexdigest(),
              "v": "1.16.1", "c": "work-pi", "f": "json", **params},
        timeout=5, allow_redirects=False)
    if r.is_redirect:   # following it would turn the POST into a GET and lose the login
        raise RuntimeError(f"The server redirects to {r.headers['Location'].split('/rest/')[0]} — use that address")
    r.raise_for_status()
    return r


def navidrome_call(url: str, username: str, password: str, method: str) -> dict:
    """Call a Subsonic API method. Raises with a readable message if it fails."""
    r = _navidrome_post(url, username, password, method)
    try:
        body = r.json()["subsonic-response"]
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("That address isn't a Navidrome server") from None
    if body.get("status") != "ok":
        error = body.get("error") or {}
        message = error.get("message") or "Navidrome refused the request"
        if error.get("code") == _WRONG_LOGIN:
            raise TryLater(message, _LOGIN_RETRY_S)
        raise RuntimeError(message)
    return body


def fetch_navidrome(store: DataStore) -> dict | None:
    if not navidrome_configured(store.cfg):
        return None
    nav   = store.cfg["navidrome"]
    body  = navidrome_call(nav["url"], nav["username"], nav["password"], "getNowPlaying")
    # The list holds every user's players, most recently started first. Servers
    # without playback reporting have no `state`; they only list playing songs.
    name  = nav["username"].strip().lower()
    entry = next((e for e in (body.get("nowPlaying") or {}).get("entry") or []
                  if (e.get("username") or "").lower() == name
                  and (e.get("state") or "playing") in ("playing", "starting")), None)
    if entry is None:
        return None
    duration = int((entry.get("duration") or 0) * 1000)
    progress = entry.get("positionMs")
    if progress is None:   # older servers only say how many minutes ago it started
        progress = (entry.get("minutesAgo") or 0) * 60_000
    return {
        "source":      "navidrome",
        "track":       entry.get("title") or "",
        "artist":      entry.get("artist") or "",
        "album":       entry.get("album") or "",
        "art":         _NAVIDROME_ART + entry["coverArt"] if entry.get("coverArt") else None,
        "progress_ms": min(int(progress), duration) if duration else int(progress),
        "duration_ms": duration,
        "playlist":    "",
    }


# ── Spotify ───────────────────────────────────────────────────────────────────────

_spotify_token: dict = {"access_token": None, "expires_at": 0.0}


def _spotify_access_token(cfg: dict) -> str | None:
    """Return a valid Spotify access token, refreshing if necessary."""
    sp = cfg.get("spotify") or {}
    # Reload from disk if refresh token missing — handles OAuth done after service start
    if not (sp.get("refresh_token") or "").strip():
        sp = config.load().get("spotify") or {}
    client_id     = (sp.get("client_id") or "").strip()
    client_secret = (sp.get("client_secret") or "").strip()
    refresh_token = (sp.get("refresh_token") or "").strip()
    if not all([client_id, client_secret, refresh_token]):
        return None
    if _spotify_token["access_token"] and time.time() < _spotify_token["expires_at"] - 30:
        return _spotify_token["access_token"]
    creds = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    r = requests.post(
        "https://accounts.spotify.com/api/token",
        headers={"Authorization": f"Basic {creds}",
                 "Content-Type": "application/x-www-form-urlencoded"},
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        timeout=10,
    )
    r.raise_for_status()
    d = r.json()
    _spotify_token["access_token"] = d["access_token"]
    _spotify_token["expires_at"]   = time.time() + d.get("expires_in", 3600)
    return _spotify_token["access_token"]


_playlist_name_cache: dict = {}


def _fetch_playlist_name(token: str, uri: str) -> str:
    if uri in _playlist_name_cache:
        return _playlist_name_cache[uri]
    try:
        pid = uri.split(":")[-1]
        r = requests.get(
            f"https://api.spotify.com/v1/playlists/{pid}",
            headers={"Authorization": f"Bearer {token}"},
            params={"fields": "name"},
            timeout=5,
        )
    except Exception:
        return ""
    if r.status_code == 200:
        name = r.json().get("name") or ""
    elif r.status_code in (403, 404):
        name = ""   # Spotify-owned playlists aren't readable — don't ask again every poll
    else:
        return ""
    if len(_playlist_name_cache) >= 100:
        _playlist_name_cache.clear()
    _playlist_name_cache[uri] = name
    return name


def fetch_spotify(store: DataStore) -> dict | None:
    """Return currently-playing track info, or None if nothing playing."""
    token = _spotify_access_token(store.cfg)
    if not token:
        return None
    r = requests.get(
        "https://api.spotify.com/v1/me/player/currently-playing",
        headers={"Authorization": f"Bearer {token}"},
        timeout=5,
    )
    if r.status_code == 204:   # no content — nothing playing
        return None
    if r.status_code == 401:   # revoked or expired early — get a new token next time
        _spotify_token["access_token"] = None
    if r.status_code == 429:
        try:
            wait = float(r.headers.get("Retry-After", 30))
        except ValueError:
            wait = 30.0
        raise TryLater("rate limited", min(wait, 3600.0))
    r.raise_for_status()
    data = r.json()
    if not data.get("is_playing"):
        return None
    item = data.get("item") or {}
    if not item:
        return None
    album = item.get("album") or {}
    return {
        "source":      "spotify",
        "track":       item.get("name") or "",
        "artist":      ", ".join(a.get("name") or "" for a in item.get("artists") or []),
        "album":       album.get("name") or "",
        "art":         _spotify_art_url(album.get("images") or []),
        "progress_ms": data.get("progress_ms") or 0,
        "duration_ms": item.get("duration_ms") or 0,
        "playlist":    _spotify_context_name(token, data.get("context") or {}),
    }


def _spotify_art_url(images: list[dict]) -> str | None:
    """The smallest image that's big enough, else the biggest."""
    images = sorted(images, key=lambda x: x.get("width") or 0)   # width can be null
    big_enough = [img for img in images if (img.get("width") or 0) >= 150]
    return (big_enough or images[-1:] or [{}])[0].get("url")


def _spotify_context_name(token: str, context: dict) -> str:
    if context.get("type") == "playlist":
        return _fetch_playlist_name(token, context.get("uri", ""))
    return "Liked Songs" if context.get("type") == "collection" else ""
