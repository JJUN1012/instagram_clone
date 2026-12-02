import asyncio
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta

from fastapi import Response

from app.database import get_db, load_query

SESSION_MAX_AGE = 30 * 24 * 60 * 60
SESSION_LIFETIME = timedelta(seconds=SESSION_MAX_AGE)
SESSION_CLEANUP_INTERVAL = 6 * 60 * 60

logger = logging.getLogger(__name__)


def set_session_cookie(response: Response, session_id: str) -> None:
    response.set_cookie(
        key="session_id",
        value=session_id,
        httponly=True,
        max_age=SESSION_MAX_AGE,
        samesite="lax",
    )


def delete_expired_sessions() -> None:
    with contextmanager(get_db)() as db:
        with db.cursor() as cursor:
            cursor.execute(
                load_query("auth.sql", "delete_expired_sessions"),
                (datetime.now(),),
            )
        db.commit()


async def run_session_cleanup(stop: asyncio.Event) -> None:
    # Clean up on startup too, including sessions that expired while offline.
    while not stop.is_set():
        try:
            await asyncio.to_thread(delete_expired_sessions)
        except Exception:
            logger.exception("Failed to delete expired sessions")

        try:
            await asyncio.wait_for(stop.wait(), timeout=SESSION_CLEANUP_INTERVAL)
        except asyncio.TimeoutError:
            pass
