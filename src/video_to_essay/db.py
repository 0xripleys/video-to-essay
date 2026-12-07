"""Postgres database for video-to-essay."""

import atexit
import os
import threading
import uuid
from contextlib import AbstractContextManager
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

# A video whose processing claim is older than this is assumed abandoned
# (worker crashed / container redeployed mid-run) and can be claimed again.
STALE_CLAIM_SECONDS = int(os.environ.get("PROCESS_STALE_CLAIM_SECONDS", "7200"))
# After this many claims without finishing, stop retrying and mark the video failed.
MAX_PROCESSING_ATTEMPTS = 3
# Download attempts before a video is marked failed.
MAX_DOWNLOAD_ATTEMPTS = 3
# Delivery attempts before a delivery is marked failed; retries back off
# exponentially (1, 2, 4, 8 ... minutes) via last_attempt_at.
MAX_DELIVERY_ATTEMPTS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    workos_user_id TEXT UNIQUE NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY,
    youtube_channel_id TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    thumbnail_url TEXT,
    description TEXT,
    last_checked_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS videos (
    id TEXT PRIMARY KEY,
    youtube_video_id TEXT UNIQUE NOT NULL,
    youtube_url TEXT NOT NULL,
    video_title TEXT,
    channel_id TEXT REFERENCES channels(id),
    matched_playlist_ids TEXT[],
    downloaded_at TIMESTAMPTZ,
    processing_started_at TIMESTAMPTZ,
    processing_worker_id TEXT,
    processed_at TIMESTAMPTZ,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id),
    channel_id TEXT NOT NULL REFERENCES channels(id),
    playlist_ids TEXT[],
    poll_interval_hours INTEGER NOT NULL DEFAULT 1,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE(user_id, channel_id)
);

CREATE TABLE IF NOT EXISTS deliveries (
    id TEXT PRIMARY KEY,
    video_id TEXT NOT NULL REFERENCES videos(id),
    user_id TEXT NOT NULL REFERENCES users(id),
    source TEXT NOT NULL CHECK(source IN ('one_off', 'subscription')),
    subscription_id TEXT REFERENCES subscriptions(id),
    sent_at TIMESTAMPTZ,
    error TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    UNIQUE(video_id, user_id)
);
"""


def _uid() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dsn() -> str:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("DATABASE_URL environment variable is required")
    return dsn


_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()


def _get_pool(dsn: str) -> ConnectionPool:
    """One small connection pool per DSN (tests swap DATABASE_URL per session)."""
    pool = _pools.get(dsn)
    if pool is None:
        with _pools_lock:
            pool = _pools.get(dsn)
            if pool is None:
                pool = ConnectionPool(
                    dsn,
                    min_size=0,
                    max_size=int(os.environ.get("DB_POOL_MAX_SIZE", "4")),
                    max_idle=300,
                    # Supabase's transaction pooler (port 6543) can't hold
                    # server-side prepared statements across transactions.
                    kwargs={"row_factory": dict_row, "prepare_threshold": None},
                    # Pooled connections can be dropped by the server while idle.
                    check=ConnectionPool.check_connection,
                    open=True,
                    name="video-to-essay",
                )
                if not _pools:
                    atexit.register(close_pools)
                _pools[dsn] = pool
    return pool


def _connect() -> AbstractContextManager[psycopg.Connection[Any]]:
    """Borrow a pooled connection: `with _connect() as conn:`.

    On exit the transaction is committed (or rolled back on error) and the
    connection goes back to the pool instead of being closed.
    """
    return _get_pool(_dsn()).connection()


def close_pools() -> None:
    with _pools_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()


MIGRATIONS = [
    "ALTER TABLE channels ADD COLUMN IF NOT EXISTS thumbnail_url TEXT",
    "ALTER TABLE channels ADD COLUMN IF NOT EXISTS description TEXT",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS playlist_ids TEXT[]",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS matched_playlist_ids TEXT[]",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS is_livestream BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE subscriptions ADD COLUMN IF NOT EXISTS exclude_livestreams BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS processing_started_at TIMESTAMPTZ",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS processing_worker_id TEXT",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS processing_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE videos ADD COLUMN IF NOT EXISTS download_attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE deliveries ADD COLUMN IF NOT EXISTS last_attempt_at TIMESTAMPTZ",
]


def init_db() -> None:
    """Create tables if they don't exist."""
    with psycopg.connect(_dsn()) as conn:
        for statement in SCHEMA.strip().split(";"):
            statement = statement.strip()
            if statement:
                conn.execute(statement)
        for migration in MIGRATIONS:
            conn.execute(migration)
        conn.commit()


# --- Users ---


def create_user(email: str, workos_user_id: str) -> str:
    user_id = _uid()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO users (id, email, workos_user_id, created_at) VALUES (%s, %s, %s, %s)",
            (user_id, email, workos_user_id, _now()),
        )
        conn.commit()
    return user_id


def get_user_by_workos_id(workos_user_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE workos_user_id = %s", (workos_user_id,)
        ).fetchone()
    return dict(row) if row else None


def upsert_user(email: str, workos_user_id: str) -> dict[str, Any]:
    """Create user if not exists, return user dict."""
    user = get_user_by_workos_id(workos_user_id)
    if user:
        return user
    user_id = create_user(email, workos_user_id)
    return {"id": user_id, "email": email, "workos_user_id": workos_user_id}


# --- Channels ---


def create_channel(youtube_channel_id: str, name: str) -> str:
    channel_id = _uid()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO channels (id, youtube_channel_id, name, created_at) VALUES (%s, %s, %s, %s)",
            (channel_id, youtube_channel_id, name, _now()),
        )
        conn.commit()
    return channel_id


def get_channel_by_youtube_id(youtube_channel_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM channels WHERE youtube_channel_id = %s",
            (youtube_channel_id,),
        ).fetchone()
    return dict(row) if row else None


def get_or_create_channel(youtube_channel_id: str, name: str) -> dict[str, Any]:
    channel = get_channel_by_youtube_id(youtube_channel_id)
    if channel:
        return channel
    channel_id = create_channel(youtube_channel_id, name)
    return {
        "id": channel_id,
        "youtube_channel_id": youtube_channel_id,
        "name": name,
    }


def update_channel_checked(channel_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE channels SET last_checked_at = %s WHERE id = %s",
            (_now(), channel_id),
        )
        conn.commit()


def update_channel_name(channel_id: str, name: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE channels SET name = %s WHERE id = %s",
            (name, channel_id),
        )
        conn.commit()


def get_channels_due_for_check() -> list[dict[str, Any]]:
    """Return channels where at least one active subscriber's poll interval has elapsed."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT c.*, MIN(s.poll_interval_hours) as min_interval
            FROM channels c
            JOIN subscriptions s ON s.channel_id = c.id AND s.active = TRUE
            WHERE c.last_checked_at IS NULL
               OR c.last_checked_at + (
                   (SELECT MIN(s2.poll_interval_hours)
                    FROM subscriptions s2
                    WHERE s2.channel_id = c.id AND s2.active = TRUE
                   ) || ' hours')::interval <= NOW()
            GROUP BY c.id
            """
        ).fetchall()
    return [dict(r) for r in rows]


# --- Subscriptions ---


def create_subscription(
    user_id: str,
    channel_id: str,
    poll_interval_hours: int = 1,
    playlist_ids: list[str] | None = None,
) -> str:
    sub_id = _uid()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO subscriptions (id, user_id, channel_id, playlist_ids, poll_interval_hours, active, created_at) VALUES (%s, %s, %s, %s, %s, TRUE, %s)",
            (sub_id, user_id, channel_id, playlist_ids, poll_interval_hours, _now()),
        )
        conn.commit()
    return sub_id


def list_user_subscriptions(user_id: str) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT s.*, c.youtube_channel_id, c.name as channel_name
            FROM subscriptions s
            JOIN channels c ON c.id = s.channel_id
            WHERE s.user_id = %s AND s.active = TRUE
            ORDER BY s.created_at DESC
            """,
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_subscription(sub_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM subscriptions WHERE id = %s", (sub_id,)
        ).fetchone()
    return dict(row) if row else None


def get_channel_subscriptions(channel_id: str) -> list[dict[str, Any]]:
    """Return all active subscriptions for a channel."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM subscriptions WHERE channel_id = %s AND active = TRUE",
            (channel_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def deactivate_subscription(sub_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE subscriptions SET active = FALSE WHERE id = %s", (sub_id,)
        )
        conn.commit()


def update_subscription_interval(sub_id: str, poll_interval_hours: int) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE subscriptions SET poll_interval_hours = %s WHERE id = %s",
            (poll_interval_hours, sub_id),
        )
        conn.commit()


# --- Videos ---


def create_video(
    youtube_video_id: str,
    youtube_url: str,
    channel_id: str | None = None,
    video_title: str | None = None,
    matched_playlist_ids: list[str] | None = None,
    is_livestream: bool = False,
    published_at: "datetime | str | None" = None,
) -> str:
    video_id = _uid()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO videos (id, youtube_video_id, youtube_url, video_title, channel_id, matched_playlist_ids, is_livestream, published_at, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (video_id, youtube_video_id, youtube_url, video_title, channel_id, matched_playlist_ids, is_livestream, published_at, _now()),
        )
        conn.commit()
    return video_id


def get_video(video_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM videos WHERE id = %s", (video_id,)
        ).fetchone()
    return dict(row) if row else None


def get_video_by_youtube_id(youtube_video_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM videos WHERE youtube_video_id = %s", (youtube_video_id,)
        ).fetchone()
    return dict(row) if row else None


def get_or_create_video(
    youtube_video_id: str,
    youtube_url: str,
    channel_id: str | None = None,
    video_title: str | None = None,
) -> dict[str, Any]:
    video = get_video_by_youtube_id(youtube_video_id)
    if video:
        return video
    vid = create_video(youtube_video_id, youtube_url, channel_id, video_title)
    return {
        "id": vid,
        "youtube_video_id": youtube_video_id,
        "youtube_url": youtube_url,
        "video_title": video_title,
        "channel_id": channel_id,
    }


def list_user_videos(user_id: str) -> list[dict[str, Any]]:
    """List all videos for a user: one-offs (via deliveries) + subscription videos."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (v.id) v.*, c.name as channel_name,
                   d.source, d.sent_at as delivery_sent_at
            FROM videos v
            LEFT JOIN channels c ON c.id = v.channel_id
            LEFT JOIN deliveries d ON d.video_id = v.id AND d.user_id = %s
            WHERE d.user_id = %s
               OR v.channel_id IN (
                   SELECT s.channel_id FROM subscriptions s
                   WHERE s.user_id = %s AND s.active = TRUE
               )
            ORDER BY v.id, v.created_at DESC
            """,
            (user_id, user_id, user_id),
        ).fetchall()
    return [dict(r) for r in rows]


def get_videos_pending_download() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM videos WHERE downloaded_at IS NULL AND error IS NULL ORDER BY created_at ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def record_download_failure(video_id: str, error: str, *, permanent: bool = False) -> bool:
    """Count a failed download attempt. Returns True if the video is now marked failed.

    Transient failures leave the video pending so the next poll retries it,
    until MAX_DOWNLOAD_ATTEMPTS is reached.
    """
    with _connect() as conn:
        row = conn.execute(
            """
            UPDATE videos
            SET download_attempts = download_attempts + 1,
                error = CASE
                    WHEN %s OR download_attempts + 1 >= %s THEN %s
                    ELSE NULL
                END
            WHERE id = %s
            RETURNING error
            """,
            (permanent, MAX_DOWNLOAD_ATTEMPTS, error, video_id),
        ).fetchone()
        conn.commit()
    return bool(row and row["error"])


def get_videos_pending_processing() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT *
            FROM videos
            WHERE downloaded_at IS NOT NULL
              AND processed_at IS NULL
              AND error IS NULL
              AND (
                processing_started_at IS NULL
                OR processing_started_at < NOW() - make_interval(secs => %s)
              )
            ORDER BY created_at ASC
            """,
            (STALE_CLAIM_SECONDS,),
        ).fetchall()
    return [dict(r) for r in rows]


def claim_next_video_for_processing(worker_id: str) -> dict[str, Any] | None:
    """Atomically claim the oldest downloaded video that still needs processing.

    Claims older than STALE_CLAIM_SECONDS are treated as abandoned (the worker
    died mid-run) and can be claimed again. A video that has been claimed
    MAX_PROCESSING_ATTEMPTS times without finishing is marked failed instead of
    being retried forever (e.g. one that crashes the worker every time).
    """
    with _connect() as conn:
        conn.execute(
            """
            UPDATE videos
            SET error = 'Processing abandoned: claimed ' || processing_attempts
                        || ' times without finishing (worker crashed or timed out)',
                processing_started_at = NULL,
                processing_worker_id = NULL
            WHERE downloaded_at IS NOT NULL
              AND processed_at IS NULL
              AND error IS NULL
              AND processing_started_at < NOW() - make_interval(secs => %s)
              AND processing_attempts >= %s
            """,
            (STALE_CLAIM_SECONDS, MAX_PROCESSING_ATTEMPTS),
        )
        row = conn.execute(
            """
            WITH candidate AS (
                SELECT id
                FROM videos
                WHERE downloaded_at IS NOT NULL
                  AND processed_at IS NULL
                  AND error IS NULL
                  AND (
                    processing_started_at IS NULL
                    OR processing_started_at < NOW() - make_interval(secs => %s)
                  )
                ORDER BY created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE videos v
            SET processing_started_at = NOW(),
                processing_worker_id = %s,
                processing_attempts = v.processing_attempts + 1
            FROM candidate
            WHERE v.id = candidate.id
            RETURNING v.*
            """,
            (STALE_CLAIM_SECONDS, worker_id),
        ).fetchone()
        conn.commit()
    return dict(row) if row else None


def release_video_claim(video_id: str) -> None:
    """Hand a claimed video back to the queue without using up an attempt.

    Used when processing stops for reasons that aren't the video's fault
    (out of API credits, bad key, rate limited).
    """
    with _connect() as conn:
        conn.execute(
            """
            UPDATE videos
            SET processing_started_at = NULL,
                processing_worker_id = NULL,
                processing_attempts = GREATEST(processing_attempts - 1, 0)
            WHERE id = %s AND processed_at IS NULL
            """,
            (video_id,),
        )
        conn.commit()


def mark_video_downloaded(video_id: str, video_title: str | None = None) -> None:
    fields: dict[str, Any] = {"downloaded_at": _now(), "error": None}
    if video_title:
        fields["video_title"] = video_title
    _update_video(video_id, **fields)


def mark_video_needs_download(video_id: str) -> None:
    _update_video(
        video_id,
        downloaded_at=None,
        processing_started_at=None,
        processing_worker_id=None,
        error=None,
    )


def mark_video_processed(video_id: str) -> None:
    _update_video(video_id, processed_at=_now())


def mark_video_failed(video_id: str, error: str) -> None:
    _update_video(video_id, error=error)


def _update_video(video_id: str, **fields: Any) -> None:
    if not fields:
        return
    set_clause = ", ".join(f"{k} = %s" for k in fields)
    values = list(fields.values()) + [video_id]
    with _connect() as conn:
        conn.execute(f"UPDATE videos SET {set_clause} WHERE id = %s", values)
        conn.commit()


# --- Deliveries ---


def create_delivery(
    video_id: str,
    user_id: str,
    source: str,
    subscription_id: str | None = None,
) -> str | None:
    """Create a delivery record. Returns delivery id, or None if duplicate."""
    delivery_id = _uid()
    try:
        with _connect() as conn:
            conn.execute(
                "INSERT INTO deliveries (id, video_id, user_id, source, subscription_id, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
                (delivery_id, video_id, user_id, source, subscription_id, _now()),
            )
            conn.commit()
        return delivery_id
    except psycopg.errors.UniqueViolation:
        return None


def create_subscription_deliveries() -> int:
    """Create delivery rows for processed subscription videos that haven't been delivered yet.

    A video is only wired to a subscription if it was published after that
    subscription was created (``COALESCE(published_at, created_at) > s.created_at``),
    so subscribers never receive videos from before they subscribed. Legacy rows
    without ``published_at`` fall back to their discovery time (``created_at``).

    Returns the number of rows created.
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO deliveries (id, video_id, user_id, source, subscription_id, created_at)
            SELECT gen_random_uuid()::text, v.id, u.id, 'subscription', s.id, NOW()
            FROM videos v
            JOIN channels c ON c.id = v.channel_id
            JOIN subscriptions s ON s.channel_id = c.id AND s.active = TRUE
            JOIN users u ON u.id = s.user_id
            LEFT JOIN deliveries d ON d.video_id = v.id AND d.user_id = u.id
            WHERE v.processed_at IS NOT NULL
              AND d.id IS NULL
              AND (s.playlist_ids IS NULL OR v.matched_playlist_ids && s.playlist_ids)
              AND (s.exclude_livestreams = FALSE OR v.is_livestream = FALSE)
              AND COALESCE(v.published_at, v.created_at) > s.created_at
            ON CONFLICT DO NOTHING
            """
        )
        conn.commit()
        return cur.rowcount


def get_pending_deliveries() -> list[dict[str, Any]]:
    """Deliveries where the video is processed but email not yet sent."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT d.*, v.youtube_video_id, v.video_title, u.email,
                   c.name as channel_name
            FROM deliveries d
            JOIN videos v ON v.id = d.video_id
            JOIN users u ON u.id = d.user_id
            LEFT JOIN channels c ON c.id = v.channel_id
            WHERE d.sent_at IS NULL
              AND d.error IS NULL
              AND v.processed_at IS NOT NULL
              AND (
                d.last_attempt_at IS NULL
                OR d.last_attempt_at < NOW() - make_interval(mins => power(2, d.attempts - 1)::int)
              )
            """
        ).fetchall()
    return [dict(r) for r in rows]


def record_delivery_failure(delivery_id: str, error: str, *, permanent: bool = False) -> bool:
    """Count a failed send. Returns True if the delivery is now marked failed.

    Otherwise it stays pending and is retried with exponential backoff
    (1, 2, 4, 8 minutes) until MAX_DELIVERY_ATTEMPTS.
    """
    with _connect() as conn:
        row = conn.execute(
            """
            UPDATE deliveries
            SET attempts = attempts + 1,
                last_attempt_at = NOW(),
                error = CASE
                    WHEN %s OR attempts + 1 >= %s THEN %s
                    ELSE NULL
                END
            WHERE id = %s
            RETURNING error
            """,
            (permanent, MAX_DELIVERY_ATTEMPTS, error, delivery_id),
        ).fetchone()
        conn.commit()
    return bool(row and row["error"])



def mark_delivery_sent(delivery_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE deliveries SET sent_at = %s WHERE id = %s",
            (_now(), delivery_id),
        )
        conn.commit()


def mark_delivery_failed(delivery_id: str, error: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE deliveries SET error = %s WHERE id = %s",
            (error, delivery_id),
        )
        conn.commit()
