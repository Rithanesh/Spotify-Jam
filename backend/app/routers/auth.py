from datetime import datetime, timedelta, timezone
import re

from fastapi import APIRouter, Depends, HTTPException, Request
from jose import jwt
from pydantic import BaseModel

from ..config import ACCESS_TOKEN_EXPIRE_MINUTES, JWT_ALGORITHM
from ..database import get_db, now, write_audit_log
from ..deps import get_current_user, make_rate_limiter, require_discoverable_for_lan
from ..security import get_jwt_secret, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,50}$")
_login_rate_limit = make_rate_limiter(max_requests=15, window_seconds=60, scope="auth_login")
_register_rate_limit = make_rate_limiter(max_requests=10, window_seconds=60, scope="auth_register")
_invite_rate_limit = make_rate_limiter(max_requests=10, window_seconds=60, scope="auth_invite")


class LoginRequest(BaseModel):
    username: str
    password: str


class RegisterRequest(BaseModel):
    name: str
    username: str
    password: str


class RedeemInviteRequest(BaseModel):
    invite_code: str
    username: str
    password: str
    display_name: str | None = None


def _make_access_token(user_id: int, token_version: int = 0) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    return jwt.encode(
        {"sub": str(user_id), "tv": int(token_version), "exp": expire},
        get_jwt_secret(),
        algorithm=JWT_ALGORITHM,
    )


def _validate_new_password(password: str) -> None:
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if len(password) > 128:
        raise HTTPException(status_code=400, detail="Password must be 128 characters or fewer")


@router.post("/login", dependencies=[Depends(require_discoverable_for_lan), Depends(_login_rate_limit)])
def login(body: LoginRequest, request: Request):
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE username = ? AND is_active = 1", (body.username,)
        ).fetchone()
        if row is None or not verify_password(body.password, row["password_hash"]):
            raise HTTPException(status_code=401, detail="Incorrect username or password")

        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now(), row["id"]))
        conn.commit()

        write_audit_log(conn, row["id"], "login", ip_address=request.client.host if request.client else None)

    token_version = int(row["token_version"]) if "token_version" in row.keys() else 0
    token = _make_access_token(row["id"], token_version)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {"id": row["id"], "username": row["username"], "role": row["role"], "display_name": row["display_name"]},
        "must_change_password": bool(row["must_change_password"]),
    }


@router.post("/logout")
def logout(user: dict = Depends(get_current_user)):
    """
    Explicit sign-out: clears last_seen_at and increments token_version so
    existing JWTs are immediately invalidated.
    """
    with get_db() as conn:
        conn.execute(
            "UPDATE users SET last_seen_at = NULL, token_version = token_version + 1 WHERE id = ?",
            (user["id"],),
        )
        conn.execute("UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL", (now(), user["id"]))
        write_audit_log(conn, user["id"], "logout", entity_type="user", entity_id=user["id"])
        conn.commit()
    return {"ok": True}


@router.post("/register", dependencies=[Depends(require_discoverable_for_lan), Depends(_register_rate_limit)])
def register(body: RegisterRequest, request: Request):
    """
    Direct self-registration for users opening the shareable web link.
    Asks for name, username, and password.
    """
    name = body.name.strip()
    username = body.username.strip().lower()
    password = body.password

    if not name or len(name) > 80:
        raise HTTPException(status_code=400, detail="Name is required (max 80 characters)")
    if not _USERNAME_RE.fullmatch(username):
        raise HTTPException(
            status_code=400,
            detail="Username must be 3-50 characters and contain only letters, numbers, dots, underscores, or hyphens",
        )
    _validate_new_password(password)

    with get_db() as conn:
        existing = conn.execute("SELECT id FROM users WHERE LOWER(username) = ?", (username,)).fetchone()
        if existing:
            raise HTTPException(status_code=400, detail="Username is already taken")

        cur = conn.execute(
            """INSERT INTO users (username, password_hash, role, display_name, token_version, created_at)
               VALUES (?, ?, 'member', ?, 0, ?)""",
            (username, hash_password(password), name, now()),
        )
        user_id = cur.lastrowid
        write_audit_log(
            conn,
            user_id,
            "user_registered",
            entity_type="user",
            entity_id=user_id,
            ip_address=request.client.host if request.client else None,
        )
        conn.commit()

    token = _make_access_token(user_id, 0)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user_id,
            "username": username,
            "role": "member",
            "display_name": name,
        },
        "must_change_password": False,
    }


@router.post("/redeem-invite", dependencies=[Depends(require_discoverable_for_lan), Depends(_invite_rate_limit)])
def redeem_invite(body: RedeemInviteRequest, request: Request):
    """Members set up their own account from an admin-issued invite code —
    the admin never has to type a password on someone else's behalf."""
    username = body.username.strip().lower()
    display_name = (body.display_name or username).strip()[:80]
    if not body.invite_code.strip():
        raise HTTPException(status_code=400, detail="Invite code is required")
    if not _USERNAME_RE.fullmatch(username):
        raise HTTPException(
            status_code=400,
            detail="Username must be 3-50 characters and contain only letters, numbers, dots, underscores, or hyphens",
        )
    _validate_new_password(body.password)

    with get_db() as conn:
        invites = conn.execute(
            "SELECT * FROM invites WHERE used_by IS NULL"
        ).fetchall()
        matched = None
        for inv in invites:
            if verify_password(body.invite_code.strip(), inv["code_hash"]):
                matched = inv
                break
        if matched is None:
            raise HTTPException(status_code=400, detail="Invalid or already-used invite code")
        if matched["expires_at"] and matched["expires_at"] < now():
            raise HTTPException(status_code=400, detail="This invite code has expired")

        existing = conn.execute("SELECT id FROM users WHERE LOWER(username) = ?", (username,)).fetchone()
        if existing:
            raise HTTPException(status_code=400, detail="Username already taken")

        cur = conn.execute(
            """INSERT INTO users (username, password_hash, role, display_name, token_version, created_by, created_at)
               VALUES (?, ?, ?, ?, 0, ?, ?)""",
            (username, hash_password(body.password), matched["role"], display_name,
             matched["created_by"], now()),
        )
        user_id = cur.lastrowid
        conn.execute(
            "UPDATE invites SET used_by = ?, used_at = ? WHERE id = ?", (user_id, now(), matched["id"])
        )
        write_audit_log(conn, user_id, "user_created", entity_type="user", entity_id=user_id,
                        ip_address=request.client.host if request.client else None)
        conn.commit()

    token = _make_access_token(user_id, 0)
    return {"access_token": token, "token_type": "bearer"}


@router.get("/me")
def me(user: dict = Depends(get_current_user)):
    return {
        "id": user["id"], "username": user["username"], "role": user["role"],
        "display_name": user["display_name"], "must_change_password": bool(user["must_change_password"]),
    }


class ChangePasswordRequest(BaseModel):
    new_password: str


@router.patch("/change-password")
def change_password(body: ChangePasswordRequest, user: dict = Depends(get_current_user)):
    _validate_new_password(body.new_password)
    if body.new_password == "admin":
        raise HTTPException(status_code=400, detail="Choose something other than the default password")
    with get_db() as conn:
        conn.execute(
            """UPDATE users
               SET password_hash = ?, must_change_password = 0, token_version = token_version + 1
               WHERE id = ?""",
            (hash_password(body.new_password), user["id"]),
        )
        conn.execute("UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL", (now(), user["id"]))
        new_tv_row = conn.execute("SELECT token_version FROM users WHERE id = ?", (user["id"],)).fetchone()
        new_tv = int(new_tv_row["token_version"]) if new_tv_row else 1
        write_audit_log(conn, user["id"], "password_changed", entity_type="user", entity_id=user["id"])
        conn.commit()
    return {"ok": True, "access_token": _make_access_token(user["id"], new_tv)}
