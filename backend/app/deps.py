from collections import defaultdict, deque
from datetime import datetime, timezone
import threading
import time

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt

from .config import JWT_ALGORITHM
from .database import get_db
from .security import get_jwt_secret

bearer_scheme = HTTPBearer(auto_error=False)

_rate_lock = threading.Lock()
_rate_buckets: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def make_rate_limiter(max_requests: int, window_seconds: int, scope: str):
    """Lightweight in-memory sliding-window rate limiter keyed by (scope, client_ip)."""
    def _dependency(request: Request):
        client_host = request.client.host if request.client else "unknown"
        key = (scope, client_host)
        now_ts = time.monotonic()
        cutoff = now_ts - window_seconds
        with _rate_lock:
            bucket = _rate_buckets[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= max_requests:
                raise HTTPException(
                    status_code=429,
                    detail="Too many requests. Please try again in a moment.",
                )
            bucket.append(now_ts)
            # Prune stale keys opportunistically so memory stays bounded
            if len(_rate_buckets) > 2048:
                stale_keys = [k for k, dq in _rate_buckets.items() if not dq or dq[-1] <= cutoff]
                for sk in stale_keys:
                    del _rate_buckets[sk]
    return _dependency


def decode_token(token: str) -> dict:
    try:
        payload = jwt.decode(
            token,
            get_jwt_secret(),
            algorithms=[JWT_ALGORITHM],
            options={"require_exp": True, "require_sub": True},
        )
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    sub = payload.get("sub")
    if sub is None or not str(sub).isdigit():
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return payload


def get_current_user(creds: HTTPAuthorizationCredentials = Depends(bearer_scheme)):
    if creds is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    payload = decode_token(creds.credentials)
    user_id = int(payload["sub"])
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ? AND is_active = 1", (user_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=401, detail="User not found or deactivated")

        # Verify token_version so logout, password change/reset, and deactivation
        # immediately revoke previously issued JWTs.
        row_keys = row.keys()
        db_token_version = int(row["token_version"]) if "token_version" in row_keys else 0
        token_version = payload.get("tv", 0)
        if not isinstance(token_version, int) or token_version != db_token_version:
            raise HTTPException(status_code=401, detail="Session has been revoked. Please sign in again.")

        # Only write to SQLite if last_seen_at is older than 30 seconds
        now_dt = datetime.now(timezone.utc)
        last_seen = row["last_seen_at"]
        should_update = True
        if last_seen:
            try:
                prev_dt = datetime.fromisoformat(last_seen)
                if (now_dt - prev_dt).total_seconds() < 30:
                    should_update = False
            except Exception:
                pass
        if should_update:
            conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (now_dt.isoformat(), row["id"]))
            conn.commit()
    return dict(row)


def require_admin(user: dict = Depends(get_current_user)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def require_discoverable_for_lan(request: Request):
    """
    Gate for any route reachable from the LAN-bound listener. Requests
    coming in on the loopback-only Electron UI connection are always fine;
    requests arriving via the LAN port are only allowed while the admin's
    "discoverable on network" toggle is on. This is checked per-request
    (not just at socket-bind time) so flipping the toggle takes effect
    immediately without restarting anything.
    """
    with get_db() as conn:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'discoverable_on_network'"
        ).fetchone()
    is_discoverable = row and row["value"] == "true"

    client_host = request.client.host if request.client else ""
    is_loopback = client_host in ("127.0.0.1", "::1", "localhost")

    if not is_loopback and not is_discoverable:
        raise HTTPException(status_code=403, detail="Network access is currently disabled by the admin")
