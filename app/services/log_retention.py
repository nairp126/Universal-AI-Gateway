"""Deletes request log rows older than the retention period."""

import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from app.db.database import db_manager
from app.db.models import RequestLog

logger = logging.getLogger(__name__)

# Small batches, so a large backlog never holds locks for long
BATCH_SIZE = 5_000
INTERVAL_SECONDS = 3600


async def delete_old_logs(days: int) -> int:
    """Delete rows older than ``days`` days and return how many went."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    # Every worker runs this, so each one skips the rows another is deleting
    batch = (
        select(RequestLog.id)
        .where(RequestLog.created_at < cutoff)
        .limit(BATCH_SIZE)
        .with_for_update(skip_locked=True)
    )
    statement = (
        delete(RequestLog)
        .where(RequestLog.id.in_(batch))
        .execution_options(synchronize_session=False)
    )
    sessions = db_manager.create_session_factory()
    total = 0
    while True:
        async with sessions() as session:
            removed = (await session.execute(statement)).rowcount
            await session.commit()
        total += removed
        if removed < BATCH_SIZE:
            return total


async def run_log_cleanup(days: int) -> None:
    """Clean up shortly after start, then every hour, until cancelled."""
    await asyncio.sleep(random.uniform(30, 90))
    while True:
        try:
            removed = await delete_old_logs(days)
            if removed:
                logger.info("Deleted %d request log rows older than %d days", removed, days)
        except Exception as exc:
            logger.error("Request log cleanup failed: %s", exc)
        await asyncio.sleep(INTERVAL_SECONDS)
