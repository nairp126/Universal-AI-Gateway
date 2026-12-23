from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.dialects import postgresql

from app.core.config import LoggingSettings
from app.services import log_retention


def _sessions(*rowcounts):
    session = AsyncMock()
    session.execute.side_effect = [MagicMock(rowcount=n) for n in rowcounts]
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = session
    return session, factory


@pytest.mark.asyncio
async def test_deletes_in_batches_until_a_short_one():
    size = log_retention.BATCH_SIZE
    session, factory = _sessions(size, size, 7)
    with patch.object(log_retention.db_manager, "create_session_factory", return_value=factory):
        assert await log_retention.delete_old_logs(90) == 2 * size + 7
    assert session.commit.await_count == 3


@pytest.mark.asyncio
async def test_only_rows_past_the_cutoff_are_selected():
    session, factory = _sessions(0)
    with patch.object(log_retention.db_manager, "create_session_factory", return_value=factory):
        await log_retention.delete_old_logs(90)
    sql = str(session.execute.await_args.args[0].compile(dialect=postgresql.dialect()))
    assert "request_logs.created_at < " in sql
    assert "SKIP LOCKED" in sql


def test_retention_defaults_to_90_days_and_rejects_negatives(monkeypatch):
    monkeypatch.delenv("REQUEST_LOG_RETENTION_DAYS", raising=False)
    assert LoggingSettings().request_log_retention_days == 90
    monkeypatch.setenv("REQUEST_LOG_RETENTION_DAYS", "-1")
    with pytest.raises(ValueError):
        LoggingSettings()
