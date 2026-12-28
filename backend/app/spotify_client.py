"""
Thin wrapper around the Spotify Web API. Two important limits baked into
the design elsewhere in this app because of Spotify's API, not a choice
we made:
  - There is no endpoint to reorder or remove items from a device's live
    playback queue. Only `queue_track` (add) exists.
  - There is no endpoint to *read back* the live queue either.
Because of this, `queue_items` in our own DB is the real queue, and only
the next pending item gets pushed here right before it's due to play.
See app/services/queue_engine.py.
"""
import re
import httpx

from .database import get_db
from .security import decrypt, encrypt
from .spotify_helpers import get_spotify_credentials

BASE_URL = "https://api.spotify.com/v1"
_SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{15,40}$")
_SPOTIFY_URI_TRACK_RE = re.compile(r"^spotify:track:[A-Za-z0-9]{15,40}$")


def _first_image_url(images) -> str | None:
    if isinstance(images, list) and images:
        first = images[0]
        if isinstance(first, dict):
            url = first.get("url")
            if isinstance(url, str) and url.startswith(("https://", "http://")):
                return url
    return None


def _is_token_fresh(expires_at_str: str | None) -> bool:
    if not expires_at_str:
        return False
    from datetime import datetime, timedelta, timezone
    try:
        expires_dt = datetime.fromisoformat(expires_at_str.replace("Z", "+00:00"))
        if expires_dt.tzinfo is None:
            expires_dt = expires_dt.replace(tzinfo=timezone.utc)
        return expires_dt > datetime.now(timezone.utc) + timedelta(seconds=30)
    except ValueError:
        return False


async def _get_access_token() -> str:
    with get_db() as conn:
        row = conn.execute("SELECT * FROM spotify_account ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        raise RuntimeError("No Spotify account connected yet")

    from datetime import datetime, timezone
    if _is_token_fresh(row["expires_at"]):
        return decrypt(row["access_token_enc"])

    # expired — refresh
    client_id, client_secret = get_spotify_credentials()
    if not client_id or not client_secret:
        raise RuntimeError("Spotify Client ID and Secret are not configured")

    refresh_token = decrypt(row["refresh_token_enc"])
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://accounts.spotify.com/api/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            auth=(client_id, client_secret),
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()

    new_access = data["access_token"]
    new_refresh = data.get("refresh_token")
    new_expiry = datetime.now(timezone.utc).timestamp() + int(data.get("expires_in", 3600))
    expires_iso = datetime.fromtimestamp(new_expiry, tz=timezone.utc).isoformat()

    with get_db() as conn:
        if new_refresh:
            conn.execute(
                "UPDATE spotify_account SET access_token_enc = ?, refresh_token_enc = ?, expires_at = ? WHERE id = ?",
                (encrypt(new_access), encrypt(new_refresh), expires_iso, row["id"]),
            )
        else:
            conn.execute(
                "UPDATE spotify_account SET access_token_enc = ?, expires_at = ? WHERE id = ?",
                (encrypt(new_access), expires_iso, row["id"]),
            )
        conn.commit()

    return new_access


async def search_tracks(query: str, limit: int = 10) -> list[dict]:
    limit = max(1, min(limit, 10))
    token = await _get_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/search",
            params={"q": query, "type": "track", "limit": limit},
            headers={"Authorization": f"Bearer {token}"},
            timeout=10.0,
        )
        resp.raise_for_status()
    items = (resp.json().get("tracks") or {}).get("items") or []
    results = []
    for t in items:
        if not t or not isinstance(t, dict) or not t.get("uri"):
            continue
        album = t.get("album") or {}
        artists = t.get("artists") or []
        results.append({
            "uri": t["uri"],
            "name": t.get("name", "Unknown Track"),
            "artist": ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")),
            "album_art_url": _first_image_url(album.get("images")),
            "duration_ms": t.get("duration_ms", 0),
        })
    return results


async def push_to_live_queue(track_uri: str, device_id: str | None = None) -> None:
    token = await _get_access_token()
    params = {"uri": track_uri}

    async with httpx.AsyncClient() as client:
        # If no explicit device_id, check if there is an active playing device
        if not device_id:
            try:
                pb = await client.get(
                    f"{BASE_URL}/me/player",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=3.0,
                )
                if pb.status_code == 200:
                    active_dev = pb.json().get("device", {})
                    if active_dev.get("id"):
                        device_id = active_dev["id"]
            except Exception:
                pass

        if device_id:
            params["device_id"] = device_id

        resp = await client.post(
            f"{BASE_URL}/me/player/queue",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        resp.raise_for_status()


async def skip_track(device_id: str | None = None) -> None:
    token = await _get_access_token()
    params = {}
    async with httpx.AsyncClient() as client:
        if not device_id:
            try:
                pb = await client.get(
                    f"{BASE_URL}/me/player",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=3.0,
                )
                if pb.status_code == 200:
                    active_dev = pb.json().get("device", {})
                    if active_dev.get("id"):
                        device_id = active_dev["id"]
            except Exception:
                pass

        if device_id:
            params["device_id"] = device_id

        resp = await client.post(
            f"{BASE_URL}/me/player/next",
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
        resp.raise_for_status()


async def get_currently_playing() -> dict | None:
    token = await _get_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/me/player/currently-playing",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5.0,
        )
    if resp.status_code == 204 or resp.status_code >= 400:
        return None
    return resp.json()


def is_valid_track_uri(uri: str) -> bool:
    return bool(isinstance(uri, str) and _SPOTIFY_URI_TRACK_RE.fullmatch(uri.strip()))


def extract_playlist_id(query: str) -> str | None:
    q = (query or "").strip()
    candidate = None
    if q.startswith("spotify:playlist:"):
        candidate = q.split("spotify:playlist:", 1)[1].split("?", 1)[0].split(":", 1)[0].strip()
    else:
        match = re.search(r"https?://open\.spotify\.com/(?:[a-zA-Z0-9_-]+/)?playlist/([A-Za-z0-9]+)", q)
        if not match:
            match = re.search(r"^open\.spotify\.com/(?:[a-zA-Z0-9_-]+/)?playlist/([A-Za-z0-9]+)", q)
        if match:
            candidate = match.group(1)
        elif re.fullmatch(r"[A-Za-z0-9]{22}", q):
            candidate = q
    if candidate and _SPOTIFY_ID_RE.fullmatch(candidate):
        return candidate
    return None


def _normalize_playlist_summary(p: dict) -> dict:
    owner = p.get("owner") or {}
    # Spotify's Web API (Feb 2026+) renamed playlist `tracks` -> `items`.
    tracks = p.get("items")
    if not isinstance(tracks, dict):
        tracks = p.get("tracks")
    if not isinstance(tracks, dict):
        tracks = {}
    return {
        "id": p["id"],
        "name": p.get("name") or "Untitled Playlist",
        "description": p.get("description") or "",
        "cover_url": _first_image_url(p.get("images")),
        "owner": owner.get("display_name") or "Spotify User",
        "total_tracks": tracks.get("total", 0) or 0,
        "uri": p.get("uri"),
    }


async def search_playlists(query: str, limit: int = 15) -> list[dict]:
    limit = max(1, min(limit, 50))
    token = await _get_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/search",
            params={"q": query, "type": "playlist", "limit": limit},
            headers={"Authorization": f"Bearer {token}"},
            timeout=8.0,
        )
        resp.raise_for_status()
    items = (resp.json().get("playlists") or {}).get("items") or []
    results = []
    for p in items:
        if not p or not isinstance(p, dict) or not p.get("id") or not _SPOTIFY_ID_RE.fullmatch(str(p["id"])):
            continue
        results.append(_normalize_playlist_summary(p))
    return results


async def get_playlist_summary(playlist_id_or_url: str) -> dict:
    playlist_id = extract_playlist_id(playlist_id_or_url)
    if not playlist_id:
        raise ValueError("Invalid Spotify playlist ID or URL")
    token = await _get_access_token()
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/playlists/{playlist_id}",
            params={"fields": "id,name,description,images,owner(display_name),items(total),tracks(total),uri"},
            headers={"Authorization": f"Bearer {token}"},
            timeout=8.0,
        )
        resp.raise_for_status()
        data = resp.json()
    return _normalize_playlist_summary(data)


async def get_playlist_details(playlist_id_or_url: str, offset: int = 0, limit: int = 100) -> dict:
    playlist_id = extract_playlist_id(playlist_id_or_url)
    if not playlist_id:
        raw = (playlist_id_or_url or "").strip()
        if _SPOTIFY_ID_RE.fullmatch(raw):
            playlist_id = raw
        else:
            raise ValueError("Invalid Spotify playlist ID or URL")
    if offset < 0:
        raise ValueError("Offset must be non-negative")
    limit = max(1, min(limit, 100))
    token = await _get_access_token()

    async with httpx.AsyncClient() as client:
        if offset == 0:
            resp = await client.get(
                f"{BASE_URL}/playlists/{playlist_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=10.0,
            )
            resp.raise_for_status()
            data = resp.json()
            tracks_obj = data.get("items")
            if not isinstance(tracks_obj, dict):
                tracks_obj = data.get("tracks")
            if not isinstance(tracks_obj, dict):
                tracks_obj = {}
            total_tracks = tracks_obj.get("total", 0) or 0
            items = tracks_obj.get("items") or []
            playlist_name = data.get("name") or "Untitled Playlist"
            description = data.get("description") or ""
            owner_name = (data.get("owner") or {}).get("display_name") or "Unknown"
            cover_url = _first_image_url(data.get("images"))
            playlist_uri = data.get("uri")
        else:
            resp = await client.get(
                f"{BASE_URL}/playlists/{playlist_id}/items",
                params={"offset": offset, "limit": limit},
                headers={"Authorization": f"Bearer {token}"},
                timeout=10.0,
            )
            resp.raise_for_status()
            tracks_obj = resp.json()
            total_tracks = tracks_obj.get("total", 0) or 0
            items = tracks_obj.get("items") or []
            playlist_name = None
            description = None
            owner_name = None
            cover_url = None
            playlist_uri = None

    tracks = []
    for item in items:
        if not item or not isinstance(item, dict):
            continue
        # Spotify's Web API (Feb 2026+) renamed playlist entry `track` -> `item`.
        track = item.get("item")
        if not isinstance(track, dict):
            track = item.get("track")
        if not track or not isinstance(track, dict):
            continue
        track_uri = track.get("uri")
        if track.get("type") != "track" or not is_valid_track_uri(track_uri or ""):
            continue

        album = track.get("album") or {}
        artists = track.get("artists") or []
        tracks.append({
            "uri": track_uri,
            "name": track.get("name") or "Unknown Track",
            "artist": ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")),
            "album_art_url": _first_image_url(album.get("images")),
            "duration_ms": track.get("duration_ms", 0) or 0,
        })

    return {
        "id": playlist_id,
        "name": playlist_name,
        "description": description,
        "cover_url": cover_url,
        "owner": owner_name,
        "total_tracks": total_tracks,
        "tracks": tracks,
        "offset": offset,
        "limit": limit,
        "has_more": (offset + len(items)) < total_tracks,
        "uri": playlist_uri,
    }


async def get_user_playlists(limit: int = 30) -> list[dict]:
    limit = max(1, min(limit, 50))
    try:
        token = await _get_access_token()
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{BASE_URL}/me/playlists",
                params={"limit": limit},
                headers={"Authorization": f"Bearer {token}"},
                timeout=8.0,
            )
            if resp.status_code != 200:
                return []
            items = resp.json().get("items") or []

        results = []
        for p in items:
            if not p or not isinstance(p, dict) or not p.get("id") or not _SPOTIFY_ID_RE.fullmatch(str(p["id"])):
                continue
            results.append(_normalize_playlist_summary(p))
        return results
    except Exception:
        return []
