"""One global AI-judging limiter.

The provider key has a per-minute token budget shared by every company. Two
workers judging at the same time do not double the throughput; they make each
other wait on a 429. The scheduler already refuses to enqueue a second drain,
but a manual comparison can race a drain, and two processes can race each
other. This advisory lock is the last, cheap gate: the holder does the AI work,
the other caller returns at once and is retried by its own schedule.

The lock is session-level and lives on a dedicated connection, not on the
request's transaction: a batch can take a minute, and holding a database
transaction open for it would be wrong. Closing the connection releases it,
including when the process dies.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from sqlalchemy import text

from app.core.db import engine

SIMILARITY_AI_LOCK_KEY = "bidkaro_similarity_ai"


@contextmanager
def similarity_ai_lock() -> Iterator[bool]:
    """Yield whether this caller owns the one AI-judging slot."""

    connection = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    acquired = False
    try:
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_lock(hashtext(:key))"),
                {"key": SIMILARITY_AI_LOCK_KEY},
            ).scalar()
        )
        yield acquired
    finally:
        if acquired:
            try:
                connection.execute(
                    text("SELECT pg_advisory_unlock(hashtext(:key))"),
                    {"key": SIMILARITY_AI_LOCK_KEY},
                )
            except Exception:  # noqa: BLE001 - release must never mask a result
                pass
        connection.close()
