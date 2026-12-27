import logging
import logging.handlers
import sys

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .config import APP_VERSION, FRONTEND_DIR, LOG_DIR
from .database import get_db, init_db, now
from .mdns import start_mdns, stop_mdns
from .routers import auth, logs, queue, settings, spotify, users
from .scheduler import start_scheduler
from .security import hash_password

# ---- logging: rotating file + stdout, capturable by "export logs" ----
handler = logging.handlers.RotatingFileHandler(
    LOG_DIR / "app.log", maxBytes=5_000_000, backupCount=5
)
handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler(sys.stdout)])
logger = logging.getLogger("spotify-jam-app")

app = FastAPI(title="Spotify Jam App", version=APP_VERSION)

# Allow loopback desktop/dev origins and local LAN / mDNS origins serving this app.
# Do not use wildcard "*" origins with credentials/Authorization headers.
ALLOWED_ORIGIN_REGEX = (
    r"^https?://("
    r"127\.0\.0\.1|localhost|"
    r"10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
    r"192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3}|"
    r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.local"
    r")(:\d{1,5})?$"
)

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    # TODO(security): Next.js static export emits inline hydration scripts/styles, so
    # 'unsafe-inline' is required here until runtime nonce injection is introduced.
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com data:; "
        "img-src 'self' https://*.scdn.co https://*.spotifycdn.com https://i.scdn.co data:; "
        "connect-src 'self' http://127.0.0.1:9000 http://localhost:9000; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
    )
    if request.url.path.startswith("/api/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


app.include_router(auth.router)
app.include_router(users.router)
app.include_router(queue.router)
app.include_router(settings.router)
app.include_router(spotify.router)
app.include_router(logs.router)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error processing %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error"},
    )


@app.get("/version")
def version():
    return {"version": APP_VERSION}


# Serves the same Next.js static build to LAN browser clients
# Mounted last / at "/" so it only catches requests the API routers above didn't already match.
FRONTEND_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")


@app.on_event("startup")
async def on_startup():
    init_db()
    _bootstrap_admin_if_needed()
    start_scheduler()
    await start_mdns()
    logger.info("app started, version=%s", APP_VERSION)


@app.on_event("shutdown")
async def on_shutdown():
    await stop_mdns()


def _bootstrap_admin_if_needed():
    """First run only: create the admin account with a known default
    password (admin/admin) and force a change on first login — simpler
    than a generated password buried in a log file, same security outcome
    since the account is unusable until it's changed."""
    with get_db() as conn:
        existing = conn.execute("SELECT id FROM users WHERE role = 'admin'").fetchone()
        if existing:
            return
        conn.execute(
            """INSERT INTO users (username, password_hash, role, display_name, must_change_password, created_at)
               VALUES ('admin', ?, 'admin', 'Admin', 1, ?)""",
            (hash_password("admin"), now()),
        )
        conn.commit()
    logger.warning("FIRST RUN: created admin account. username=admin password=admin — MUST be changed on first login.")
    print("\n>>> First-run login: admin / admin — you'll be forced to set a new password.\n")
