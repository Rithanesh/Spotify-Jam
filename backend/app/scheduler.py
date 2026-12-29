"""
Two recurring jobs:
  1. push_next_if_needed — every few seconds, push the next pending song
     to Spotify's real queue once the current one's about to finish.
  2. cleanup_old_logs — daily, delete old finished queue_items and
     non-dashboard audit_log rows older than the retention window
     (default 60 days, app_settings-configurable) while keeping
     dashboard song history (`action = 'song_added'`) intact.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from .database import get_db, now
from .queue_engine import push_next_if_needed

logger = logging.getLogger("spotify-jam-app.scheduler")

# Audit actions backing the user/admin dashboards — never purged by retention cleanup.
PRESERVED_DASHBOARD_ACTIONS = ("song_added",)


def cleanup_old_logs():
    with get_db() as conn:
        retention_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'queue_log_retention_days'"
        ).fetchone()
        try:
            retention_days = max(1, int(retention_row["value"])) if retention_row else 60
        except (TypeError, ValueError):
            retention_days = 60

        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        placeholders = ",".join("?" for _ in PRESERVED_DASHBOARD_ACTIONS)

        deleted_audit = conn.execute(
            f"DELETE FROM audit_log WHERE created_at < ? AND action NOT IN ({placeholders})",
            (cutoff, *PRESERVED_DASHBOARD_ACTIONS),
        ).rowcount
        deleted_queue = conn.execute(
            "DELETE FROM queue_items WHERE status IN ('played','removed','skipped') AND added_at < ?",
            (cutoff,),
        ).rowcount
        conn.commit()
        if deleted_audit or deleted_queue:
            # keep DB file compact after a bulk delete
            conn.execute("VACUUM")

    logger.info(
        "log cleanup: removed %d audit_log rows (kept dashboard history) and %d queue_items rows older than %d days",
        deleted_audit, deleted_queue, retention_days,
    )


async def _push_loop_tick():
    try:
        await push_next_if_needed()
    except Exception:
        logger.exception("push_next_if_needed failed")


def start_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    scheduler.add_job(_push_loop_tick, "interval", seconds=5, id="push_next_song")
    scheduler.add_job(cleanup_old_logs, "cron", hour=3, minute=0, id="cleanup_old_logs")  # daily at 3am
    scheduler.start()
    return scheduler
