from datetime import datetime, timedelta, timezone
import logging
import secrets
import threading
import time
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from ..config import SPOTIFY_REDIRECT_URI
from ..database import get_db, now, write_audit_log
from ..deps import require_admin
from ..security import decrypt, encrypt
from ..spotify_helpers import get_spotify_credentials

router = APIRouter(prefix="/api/spotify", tags=["spotify"])
logger = logging.getLogger("spotify-jam-app")

SCOPES = "user-read-playback-state user-modify-playback-state user-read-currently-playing streaming playlist-read-private playlist-read-collaborative"

_STATE_TTL_SECONDS = 600
_state_lock = threading.Lock()
_pending_oauth_states: dict[str, tuple[float, int]] = {}


def _create_oauth_state(admin_id: int) -> str:
    state = secrets.token_urlsafe(32)
    now_ts = time.monotonic()
    with _state_lock:
        expired = [k for k, (exp, _) in _pending_oauth_states.items() if exp <= now_ts]
        for k in expired:
            del _pending_oauth_states[k]
        while len(_pending_oauth_states) >= 50:
            oldest_key = min(_pending_oauth_states, key=lambda k: _pending_oauth_states[k][0])
            del _pending_oauth_states[oldest_key]
        _pending_oauth_states[state] = (now_ts + _STATE_TTL_SECONDS, admin_id)
    return state


def _consume_oauth_state(state: str | None) -> int | None:
    if not state:
        return None
    now_ts = time.monotonic()
    with _state_lock:
        matched_key = None
        for k in list(_pending_oauth_states.keys()):
            if secrets.compare_digest(k, state):
                matched_key = k
                break
        if matched_key is None:
            return None
        exp, admin_id = _pending_oauth_states.pop(matched_key)
    if exp <= now_ts:
        return None
    return admin_id


@router.get("/status")
def spotify_status(admin: dict = Depends(require_admin)):
    """Check if a Spotify account is currently linked."""
    with get_db() as conn:
        row = conn.execute("SELECT spotify_user_id, connected_at FROM spotify_account ORDER BY id DESC LIMIT 1").fetchone()
    if row:
        return {"connected": True, "spotify_user_id": row["spotify_user_id"], "connected_at": row["connected_at"]}
    return {"connected": False, "spotify_user_id": None, "connected_at": None}


@router.get("/connect")
def connect(admin: dict = Depends(require_admin)):
    """Admin-only — kicks off OAuth. Frontend opens this URL in a browser
    window; Spotify redirects back to /callback below."""
    client_id, client_secret = get_spotify_credentials()
    if not client_id or not client_secret:
        raise HTTPException(
            status_code=400,
            detail="Spotify Client ID and Secret are not configured yet. Please enter them in Settings.",
        )

    state = _create_oauth_state(admin["id"])
    params = urlencode({
        "response_type": "code",
        "client_id": client_id,
        "scope": SCOPES,
        "redirect_uri": SPOTIFY_REDIRECT_URI,
        "state": state,
    })
    return {"auth_url": f"https://accounts.spotify.com/authorize?{params}"}


@router.get("/callback")
async def callback(request: Request, code: str = "", state: str = ""):
    client_host = request.client.host if request.client else ""
    redirect_host = urlparse(SPOTIFY_REDIRECT_URI).hostname or "127.0.0.1"
    if client_host not in ("127.0.0.1", "::1", "localhost", redirect_host):
        raise HTTPException(status_code=403, detail="Callback is only permitted from the local host.")

    admin_id = _consume_oauth_state(state)
    if admin_id is None:
        raise HTTPException(status_code=400, detail="Invalid or expired OAuth state. Please try connecting again.")
    if not code:
        raise HTTPException(status_code=400, detail="Missing authorization code.")

    client_id, client_secret = get_spotify_credentials()
    if not client_id or not client_secret:
        raise HTTPException(status_code=400, detail="Spotify credentials are not configured")

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "authorization_code", "code": code, "redirect_uri": SPOTIFY_REDIRECT_URI},
                auth=(client_id, client_secret),
                timeout=10.0,
            )
            resp.raise_for_status()
            tokens = resp.json()

            profile_resp = await client.get(
                "https://api.spotify.com/v1/me",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                timeout=10.0,
            )
            profile_resp.raise_for_status()
            profile = profile_resp.json()
    except Exception as e:
        logger.warning("Spotify OAuth token exchange failed: %s", e)
        raise HTTPException(status_code=400, detail="Spotify authentication failed. Please try again.")

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        with get_db() as conn:
            prev = conn.execute("SELECT refresh_token_enc FROM spotify_account ORDER BY id DESC LIMIT 1").fetchone()
        if prev and prev["refresh_token_enc"]:
            refresh_token = decrypt(prev["refresh_token_enc"])
        else:
            raise HTTPException(status_code=400, detail="Spotify did not return a refresh token. Please try reconnecting.")

    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=int(tokens.get("expires_in", 3600)))).isoformat()
    spotify_user_id = profile.get("id") or "unknown"

    with get_db() as conn:
        conn.execute(
            """INSERT INTO spotify_account
               (spotify_user_id, access_token_enc, refresh_token_enc, scope, expires_at, connected_by, connected_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (spotify_user_id, encrypt(tokens["access_token"]), encrypt(refresh_token),
             tokens.get("scope", SCOPES), expires_at, admin_id, now()),
        )
        write_audit_log(conn, admin_id, "spotify_connected", metadata={"spotify_user_id": spotify_user_id})
        conn.commit()

    # This runs in the OS browser (see SpotifyPanel.tsx / main.js openExternal),
    # not inside the Electron window — there's no localhost:3000 to redirect
    # to in a packaged app, so just confirm and tell the user to tab back.
    return HTMLResponse("""
        <html><body style="font-family: system-ui; background:#14151A; color:#EDEDF2;
        display:flex; align-items:center; justify-content:center; height:100vh; margin:0;">
          <div style="text-align:center;">
            <h2>Spotify connected</h2>
            <p style="color:#8B8D98;">You can close this tab and go back to the app.</p>
          </div>
        </body></html>
    """)


@router.get("/devices")
async def list_devices(admin: dict = Depends(require_admin)):
    from .. import spotify_client
    try:
        token = await spotify_client._get_access_token()
    except Exception as e:
        logger.info("No active Spotify access token: %s", e)
        return []

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                "https://api.spotify.com/v1/me/player/devices",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5.0,
            )
            resp.raise_for_status()
        devices = resp.json().get("devices") or []
    except Exception as e:
        logger.warning("Error fetching Spotify devices: %s", e)
        return []

    with get_db() as conn:
        target_row = conn.execute("SELECT spotify_device_id FROM playback_devices WHERE is_target = 1").fetchone()
        target_id = target_row["spotify_device_id"] if target_row else None

        for d in devices:
            if not isinstance(d, dict) or not d.get("id"):
                continue
            dev_id = d["id"]
            dev_name = d.get("name") or "Unknown Device"
            existing = conn.execute(
                "SELECT id FROM playback_devices WHERE spotify_device_id = ?", (dev_id,)
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE playback_devices SET name = ?, last_seen_at = ? WHERE id = ?",
                    (dev_name, now(), existing["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO playback_devices (spotify_device_id, name, last_seen_at) VALUES (?, ?, ?)",
                    (dev_id, dev_name, now()),
                )
            d["is_target"] = bool(target_id and dev_id == target_id)
        conn.commit()
    return devices


@router.post("/devices/{device_id}/select")
def select_target_device(device_id: str, admin: dict = Depends(require_admin)):
    if not device_id or len(device_id) > 128:
        raise HTTPException(status_code=400, detail="Invalid device ID")
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM playback_devices WHERE spotify_device_id = ?", (device_id,)
        ).fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Device not found. Refresh devices and try again.")
        conn.execute("UPDATE playback_devices SET is_target = 0")
        conn.execute(
            "UPDATE playback_devices SET is_target = 1, last_seen_at = ? WHERE spotify_device_id = ?",
            (now(), device_id),
        )
        write_audit_log(conn, admin["id"], "target_device_selected", metadata={"device_id": device_id})
        conn.commit()
    return {"ok": True}
