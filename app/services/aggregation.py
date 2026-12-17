"""
Background aggregation job for click events.

Instead of updating urls.click_count on every redirect (which causes
row-level lock contention under load), clicks are written to a separate
click_events table and periodically aggregated here.

Pattern from Milestone 4: Hybrid Write Pattern
- Redirect path: INSERT into click_events (fast, no lock)
- This job: Atomic batch claim + UPDATE urls.click_count (off the hot path)
"""

import asyncio
import logging
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from sqlalchemy import text, bindparam
from app.db.database import SessionLocal
from app.core.cache import (
    acquire_distributed_lock,
    release_distributed_lock,
    pop_buffered_clicks,
    delete_buffered_key,
)

logger = logging.getLogger("url_shortener.aggregation")

AGGREGATION_INTERVAL = 60  # seconds
AGGREGATION_LOCK_KEY = "lock:click_aggregation"
AGGREGATION_LOCK_TTL = 55  # seconds (< interval so next cycle can run)
BATCH_SIZE = 5000
EVENT_RETENTION_DAYS = 7  # prune processed click_events older than 7 days


async def run_aggregation_loop():
    """
    Background task that aggregates click_events every 60 seconds.
    Runs the synchronous DB work in a worker thread so the event loop stays non-blocking.
    """
    logger.info("🔄 Click aggregation background job started (interval=%ds)", AGGREGATION_INTERVAL)

    while True:
        try:
            await asyncio.sleep(AGGREGATION_INTERVAL)
            await asyncio.to_thread(aggregate_clicks)
        except asyncio.CancelledError:
            logger.info("Aggregation job cancelled — shutting down")
            break
        except Exception as e:
            logger.error("Aggregation job error: %s", e, exc_info=True)
            await asyncio.sleep(AGGREGATION_INTERVAL)


def _aggregate_batch_postgres(db) -> tuple[int, int]:
    """
    Atomically claim up to BATCH_SIZE unprocessed click_events using
    FOR UPDATE SKIP LOCKED and update urls.click_count in one SQL statement.
    Returns (rows_claimed, unique_short_codes_updated).
    """
    result = db.execute(
        text("""
            WITH claimed AS (
                UPDATE click_events
                SET processed = TRUE
                WHERE id IN (
                    SELECT id
                    FROM click_events
                    WHERE processed = FALSE
                    ORDER BY id
                    LIMIT :batch_size
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING short_code
            ),
            counts AS (
                SELECT short_code, COUNT(*) AS new_clicks
                FROM claimed
                GROUP BY short_code
            ),
            updated AS (
                UPDATE urls u
                SET click_count = u.click_count + c.new_clicks
                FROM counts c
                WHERE u.short_code = c.short_code
                RETURNING c.short_code, c.new_clicks
            )
            SELECT
                (SELECT COUNT(*) FROM claimed) AS total_claimed,
                (SELECT COUNT(*) FROM updated) AS codes_updated
        """),
        {"batch_size": BATCH_SIZE},
    )
    row = result.fetchone()
    return (row[0] or 0, row[1] or 0) if row else (0, 0)


def _aggregate_batch_generic(db) -> tuple[int, int]:
    """
    Fallback for non-PostgreSQL dialects (e.g. SQLite in local dev).
    Claims exact row IDs so concurrent inserts between SELECT and UPDATE are never lost.
    """
    rows = db.execute(
        text("""
            SELECT id, short_code
            FROM click_events
            WHERE processed = FALSE
            ORDER BY id
            LIMIT :batch_size
        """),
        {"batch_size": BATCH_SIZE},
    ).fetchall()

    if not rows:
        return 0, 0

    claimed_ids = [r[0] for r in rows]
    counts = Counter(r[1] for r in rows)

    db.execute(
        text("UPDATE click_events SET processed = TRUE WHERE id IN :ids AND processed = FALSE")
        .bindparams(bindparam("ids", expanding=True)),
        {"ids": claimed_ids},
    )

    for short_code, new_clicks in counts.items():
        db.execute(
            text("UPDATE urls SET click_count = click_count + :new_clicks WHERE short_code = :code"),
            {"new_clicks": new_clicks, "code": short_code},
        )

    return len(claimed_ids), len(counts)


def _prune_old_processed_events(db) -> int:
    """
    Delete processed click_events older than EVENT_RETENTION_DAYS in a bounded batch
    to prevent unbounded table and index growth.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=EVENT_RETENTION_DAYS)
    is_postgres = db.bind is not None and db.bind.dialect.name == "postgresql"
    if is_postgres:
        result = db.execute(
            text("""
                DELETE FROM click_events
                WHERE id IN (
                    SELECT id FROM click_events
                    WHERE processed = TRUE AND created_at < :cutoff
                    LIMIT :batch_size
                )
            """),
            {"cutoff": cutoff.replace(tzinfo=None), "batch_size": BATCH_SIZE},
        )
    else:
        result = db.execute(
            text("""
                DELETE FROM click_events
                WHERE processed = TRUE AND created_at < :cutoff
            """),
            {"cutoff": cutoff.replace(tzinfo=None)},
        )
    return result.rowcount or 0


def aggregate_clicks():
    """
    Aggregate unprocessed click_events into urls.click_count.
    Uses a Redis distributed lock to avoid redundant work across Gunicorn workers,
    and atomic DB row-claiming to prevent double-counting and click loss.
    """
    lock_token = str(uuid.uuid4())
    if not acquire_distributed_lock(AGGREGATION_LOCK_KEY, lock_token, ttl=AGGREGATION_LOCK_TTL):
        logger.debug("Skipping aggregation — another worker holds the lock")
        return

    db = SessionLocal()
    try:
        is_postgres = db.bind is not None and db.bind.dialect.name == "postgresql"
        batch_fn = _aggregate_batch_postgres if is_postgres else _aggregate_batch_generic

        total_claimed = 0
        total_codes = 0

        while True:
            claimed, codes = batch_fn(db)
            db.commit()

            if claimed == 0:
                break

            total_claimed += claimed
            total_codes += codes

            if claimed < BATCH_SIZE:
                break

        # Also flush any Redis-buffered clicks from the hot redirect path
        temp_key, buffered = pop_buffered_clicks()
        if buffered:
            for short_code, new_clicks in buffered.items():
                db.execute(
                    text("UPDATE urls SET click_count = click_count + :new_clicks WHERE short_code = :code"),
                    {"new_clicks": new_clicks, "code": short_code},
                )
            db.commit()
            delete_buffered_key(temp_key)
            total_claimed += sum(buffered.values())
            total_codes += len(buffered)

        if total_claimed > 0:
            logger.info("✅ Aggregated %d clicks across %d short codes", total_claimed, total_codes)
        else:
            logger.debug("No unprocessed click events to aggregate")

        # Prune old processed events to keep click_events table bounded
        pruned = _prune_old_processed_events(db)
        if pruned > 0:
            db.commit()
            logger.info("🧹 Pruned %d processed click_events older than %d days", pruned, EVENT_RETENTION_DAYS)

    except Exception as e:
        db.rollback()
        logger.error("Aggregation failed: %s", e, exc_info=True)
    finally:
        db.close()
        release_distributed_lock(AGGREGATION_LOCK_KEY, lock_token)
