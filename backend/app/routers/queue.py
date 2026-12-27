import logging
from urllib.parse import urlparse
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from .. import queue_engine, spotify_client
from ..deps import get_current_user, make_rate_limiter, require_discoverable_for_lan

router = APIRouter(prefix="/api/queue", tags=["queue"], dependencies=[Depends(require_discoverable_for_lan)])
logger = logging.getLogger("spotify-jam-app")

_search_rate_limit = make_rate_limiter(max_requests=30, window_seconds=60, scope="queue_search")
_playlist_rate_limit = make_rate_limiter(max_requests=20, window_seconds=60, scope="queue_playlist")
_batch_rate_limit = make_rate_limiter(max_requests=10, window_seconds=60, scope="queue_batch")


class AddSongRequest(BaseModel):
    uri: str
    name: str = Field(..., min_length=1, max_length=300)
    artist: str = Field(..., min_length=1, max_length=300)
    album_art_url: str | None = Field(default=None, max_length=2048)
    duration_ms: int | None = Field(default=None, ge=0, le=86_400_000)

    @field_validator("uri")
    @classmethod
    def validate_uri(cls, v: str) -> str:
        cleaned = v.strip()
        if not spotify_client.is_valid_track_uri(cleaned):
            raise ValueError("Invalid Spotify track URI")
        return cleaned

    @field_validator("name", "artist")
    @classmethod
    def strip_text(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty")
        return cleaned

    @field_validator("album_art_url")
    @classmethod
    def validate_art_url(cls, v: str | None) -> str | None:
        if v is None or v == "":
            return None
        parsed = urlparse(v)
        if parsed.scheme not in ("https", "http") or not parsed.netloc:
            raise ValueError("Invalid album art URL")
        return v


class BatchAddSongRequest(BaseModel):
    tracks: list[AddSongRequest] = Field(..., max_length=500)


class ReorderRequest(BaseModel):
    new_position: int = Field(..., ge=0, le=1_000_000)


class AutoPushRequest(BaseModel):
    enabled: bool


def _first_image_url(item: dict) -> str | None:
    album = item.get("album") or {}
    images = album.get("images") or []
    if isinstance(images, list) and images and isinstance(images[0], dict):
        url = images[0].get("url")
        if isinstance(url, str) and url.startswith(("https://", "http://")):
            return url
    return None


@router.get("/auto-push")
async def get_auto_push(user: dict = Depends(get_current_user)):
    return {"enabled": queue_engine.AUTO_PUSH_ENABLED}


@router.post("/auto-push")
async def set_auto_push(body: AutoPushRequest, user: dict = Depends(get_current_user)):
    from ..deps import require_admin
    require_admin(user)
    queue_engine.AUTO_PUSH_ENABLED = body.enabled
    return {"enabled": queue_engine.AUTO_PUSH_ENABLED}


@router.get("/search", dependencies=[Depends(_search_rate_limit)])
async def search(q: str = Query(..., max_length=200), user: dict = Depends(get_current_user)):
    if not q or not q.strip():
        return []
    try:
        return await spotify_client.search_tracks(q.strip())
    except RuntimeError:
        raise HTTPException(
            status_code=400,
            detail="No Spotify account connected yet. Please go to Settings and click 'Connect Spotify Account' first.",
        )
    except Exception as e:
        logger.warning("Spotify track search error: %s", e)
        raise HTTPException(status_code=400, detail="Search failed. Please try again.")


@router.get("/search-playlists", dependencies=[Depends(_playlist_rate_limit)])
async def search_playlists(q: str = Query(default="", max_length=500), user: dict = Depends(get_current_user)):
    q = (q or "").strip()
    if not q:
        return {"playlists": [], "direct": False}
    try:
        playlist_id = spotify_client.extract_playlist_id(q)
        if playlist_id:
            try:
                summary = await spotify_client.get_playlist_summary(playlist_id)
                return {
                    "playlists": [summary],
                    "direct": True,
                }
            except Exception as e:
                logger.debug("Direct playlist fetch by id/url failed, falling back to search: %s", e)

        results = await spotify_client.search_playlists(q)
        return {"playlists": results, "direct": False}
    except RuntimeError:
        raise HTTPException(
            status_code=400,
            detail="No Spotify account connected yet. Please go to Settings and click 'Connect Spotify Account' first.",
        )
    except Exception as e:
        logger.warning("Spotify playlist search error: %s", e)
        raise HTTPException(status_code=400, detail="Playlist search failed. Please try again.")


@router.get("/playlist/{playlist_id}", dependencies=[Depends(_playlist_rate_limit)])
async def get_playlist(
    playlist_id: str,
    offset: int = Query(default=0, ge=0, le=100_000),
    limit: int = Query(default=100, ge=1, le=100),
    user: dict = Depends(get_current_user),
):
    if not spotify_client.extract_playlist_id(playlist_id):
        raise HTTPException(status_code=400, detail="Invalid Spotify playlist ID.")
    try:
        return await spotify_client.get_playlist_details(playlist_id, offset=offset, limit=limit)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError:
        raise HTTPException(
            status_code=400,
            detail="No Spotify account connected yet. Please go to Settings and click 'Connect Spotify Account' first.",
        )
    except Exception as e:
        logger.warning("Error fetching playlist details: %s", e)
        raise HTTPException(status_code=400, detail="Failed to fetch playlist. Please verify the link and try again.")


@router.get("/user-playlists", dependencies=[Depends(_playlist_rate_limit)])
async def get_user_playlists(user: dict = Depends(get_current_user)):
    try:
        playlists = await spotify_client.get_user_playlists()
        return {"playlists": playlists}
    except Exception as e:
        logger.debug("Error fetching user playlists: %s", e)
        return {"playlists": []}


@router.get("/now-playing")
async def get_now_playing(user: dict = Depends(get_current_user)):
    try:
        data = await spotify_client.get_currently_playing()
        if not data or not data.get("item"):
            return None
        item = data["item"]
        artists = item.get("artists") or []
        return {
            "is_playing": data.get("is_playing", False),
            "progress_ms": data.get("progress_ms", 0),
            "duration_ms": item.get("duration_ms", 0),
            "track_name": item.get("name"),
            "artist_name": ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")),
            "album_art_url": _first_image_url(item),
            "uri": item.get("uri"),
        }
    except Exception as e:
        logger.debug("Error fetching currently playing: %s", e)
        return None


@router.get("/spotify-live")
async def get_spotify_live_queue(user: dict = Depends(get_current_user)):
    try:
        import httpx
        token = await spotify_client._get_access_token()
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.spotify.com/v1/me/player/queue",
                headers={"Authorization": f"Bearer {token}"},
                timeout=4.0,
            )
        if resp.status_code != 200:
            return {"queue": []}
        data = resp.json()
        queue = []
        # Check which URIs were recently pushed by our app
        from ..database import get_db
        with get_db() as conn:
            rows = conn.execute(
                "SELECT DISTINCT track_uri FROM queue_items WHERE status IN ('pending', 'pushed', 'playing')"
            ).fetchall()
            app_uris = {r["track_uri"] for r in rows}

        for item in (data.get("queue") or [])[:20]:
            if not item or not isinstance(item, dict):
                continue
            artists = item.get("artists") or []
            queue.append({
                "uri": item.get("uri"),
                "track_name": item.get("name"),
                "artist_name": ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name")),
                "album_art_url": _first_image_url(item),
                "duration_ms": item.get("duration_ms", 0),
                "is_app_pushed": item.get("uri") in app_uris,
            })
        return {"queue": queue}
    except Exception as e:
        logger.debug("Error fetching live queue: %s", e)
        return {"queue": []}


@router.get("")
def list_queue(
    all: bool = False,
    limit: int | None = Query(default=None, ge=1, le=500),
    user: dict = Depends(get_current_user),
):
    include_all = all and user.get("role") == "admin"
    return queue_engine.list_pending(include_all=include_all, limit=limit)


@router.post("")
def add(body: AddSongRequest, user: dict = Depends(get_current_user)):
    item_id = queue_engine.add_song(user["id"], body.model_dump())
    return {"id": item_id}


@router.post("/batch", dependencies=[Depends(_batch_rate_limit)])
def add_batch(body: BatchAddSongRequest, user: dict = Depends(get_current_user)):
    if not body.tracks:
        raise HTTPException(status_code=400, detail="No tracks provided.")
    if user.get("role") != "admin" and len(body.tracks) > 50:
        raise HTTPException(
            status_code=400,
            detail="Members can add at most 50 songs per batch. Please select up to 50 songs.",
        )
    # Deduplicate tracks within the same batch request while preserving order
    seen_uris: set[str] = set()
    unique_tracks: list[dict] = []
    for t in body.tracks:
        if t.uri not in seen_uris:
            seen_uris.add(t.uri)
            unique_tracks.append(t.model_dump())
    item_ids = queue_engine.add_songs_batch(user["id"], unique_tracks)
    return {"added_count": len(item_ids), "ids": item_ids}


@router.delete("/{item_id}")
def remove(item_id: int, user: dict = Depends(get_current_user)):
    try:
        queue_engine.remove_song(user["id"], user["role"], item_id)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@router.patch("/{item_id}/position")
def reorder(item_id: int, body: ReorderRequest, user: dict = Depends(get_current_user)):
    try:
        queue_engine.reorder_song(user["id"], item_id, body.new_position, user_role=user["role"])
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@router.post("/{item_id}/push")
async def push_now(item_id: int, user: dict = Depends(get_current_user)):
    try:
        res = await queue_engine.push_item_now(item_id, user_id=user["id"], user_role=user["role"])
        return res
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.warning("Failed to push queue item %s to Spotify: %s", item_id, e)
        raise HTTPException(status_code=400, detail="Failed to push song to Spotify. Check that an active playback device is open.")


@router.post("/skip")
async def skip_now(user: dict = Depends(get_current_user)):
    from ..deps import require_admin
    require_admin(user)
    try:
        await spotify_client.skip_track()
        return {"ok": True}
    except Exception as e:
        logger.warning("Failed to skip Spotify track: %s", e)
        raise HTTPException(status_code=400, detail="Failed to skip track on Spotify.")
