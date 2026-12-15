"""Load: Postgres connection, migrations and idempotent upserts."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path

import psycopg

from .config import SQL_DIR, Game
from .transform import GameDetails, PlayerCount, Price, ReviewPeriod, ReviewSummary

log = logging.getLogger(__name__)


def connect(url: str) -> psycopg.Connection:
    """Open an autocommit connection; multi-statement writes use explicit transactions.

    prepare_threshold=None turns off server-side prepared statements, which keeps
    things working behind connection poolers such as Neon's pooled endpoint.
    """
    return psycopg.connect(
        url,
        autocommit=True,
        prepare_threshold=None,
        connect_timeout=30,
        application_name="capcom-steam-pulse",
    )


MIGRATION_LOCK_ID = 7_243_001  # arbitrary; any job migrating at the same moment waits on it


def migrate(conn: psycopg.Connection, sql_dir: Path = SQL_DIR) -> list[str]:
    """Apply sql/*.sql in name order, skipping files that haven't changed since they were last applied.

    Runs in one transaction under an advisory lock, so if the hourly and daily jobs
    start together after a schema change, one applies it and the other waits.
    """
    ran: list[str] = []
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK_ID,))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                filename   TEXT PRIMARY KEY,
                checksum   TEXT        NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        applied = dict(conn.execute("SELECT filename, checksum FROM schema_migrations").fetchall())
        for path in sorted(sql_dir.glob("*.sql")):
            sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
            if applied.get(path.name) == checksum:
                continue
            log.info("Applying %s", path.name)
            conn.execute(sql)
            conn.execute(
                """
                INSERT INTO schema_migrations (filename, checksum) VALUES (%s, %s)
                ON CONFLICT (filename) DO UPDATE SET checksum = EXCLUDED.checksum, applied_at = now()
                """,
                (path.name, checksum),
            )
            ran.append(path.name)
    return ran


# --- games and runs --------------------------------------------------------------------


def sync_games(conn: psycopg.Connection, games: Sequence[Game]) -> None:
    """Make the games table match the config: add new games, untrack removed ones."""
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO games (app_id, name, franchise, is_tracked) VALUES (%s, %s, %s, TRUE)
            ON CONFLICT (app_id) DO UPDATE
            SET name = EXCLUDED.name, franchise = EXCLUDED.franchise, is_tracked = TRUE
            """,
            [(g.app_id, g.name, g.franchise) for g in games],
        )
        cur.execute(
            "UPDATE games SET is_tracked = FALSE WHERE NOT (app_id = ANY(%s))",
            ([g.app_id for g in games],),
        )


def update_game_details(conn: psycopg.Connection, details: Iterable[GameDetails], at: datetime) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """
            UPDATE games SET
                steam_name = %s, developers = %s, publishers = %s, release_date = %s,
                coming_soon = %s, genres = %s, is_free = %s, details_updated_at = %s
            WHERE app_id = %s
            """,
            [
                (d.steam_name, d.developers, d.publishers, d.release_date,
                 d.coming_soon, d.genres, d.is_free, at, d.app_id)
                for d in details
            ],
        )


def start_run(conn: psycopg.Connection, job: str, at: datetime) -> int:
    row = conn.execute(
        "INSERT INTO pipeline_runs (job, started_at) VALUES (%s, %s) RETURNING run_id", (job, at)
    ).fetchone()
    return int(row[0])


def finish_run(
    conn: psycopg.Connection,
    run_id: int,
    *,
    status: str,
    calls_ok: int,
    calls_failed: int,
    dq_warnings: int,
    dq_failures: int,
    at: datetime,
) -> None:
    conn.execute(
        """
        UPDATE pipeline_runs
        SET finished_at = %s, status = %s, calls_ok = %s, calls_failed = %s,
            dq_warnings = %s, dq_failures = %s
        WHERE run_id = %s
        """,
        (at, status, calls_ok, calls_failed, dq_warnings, dq_failures, run_id),
    )


# --- hourly snapshots ------------------------------------------------------------------


def upsert_player_counts(
    conn: psycopg.Connection, rows: Sequence[PlayerCount], hour: datetime, captured_at: datetime, run_id: int
) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO player_snapshots (app_id, snapshot_hour, captured_at, player_count, run_id)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (app_id, snapshot_hour) DO UPDATE SET
                captured_at = EXCLUDED.captured_at,
                player_count = EXCLUDED.player_count,
                run_id = EXCLUDED.run_id
            """,
            [(r.app_id, hour, captured_at, r.player_count, run_id) for r in rows],
        )


def upsert_review_summaries(
    conn: psycopg.Connection, rows: Sequence[ReviewSummary], hour: datetime, captured_at: datetime, run_id: int
) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO review_snapshots (
                app_id, snapshot_hour, captured_at, total_positive, total_negative,
                total_reviews, review_score, review_score_desc, source, run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (app_id, snapshot_hour) DO UPDATE SET
                captured_at = EXCLUDED.captured_at,
                total_positive = EXCLUDED.total_positive,
                total_negative = EXCLUDED.total_negative,
                total_reviews = EXCLUDED.total_reviews,
                review_score = EXCLUDED.review_score,
                review_score_desc = EXCLUDED.review_score_desc,
                source = EXCLUDED.source,
                run_id = EXCLUDED.run_id
            """,
            [
                (r.app_id, hour, captured_at, r.total_positive, r.total_negative, r.total_reviews,
                 r.review_score, r.review_score_desc, r.source, run_id)
                for r in rows
            ],
        )


def upsert_prices(
    conn: psycopg.Connection, rows: Sequence[Price], hour: datetime, captured_at: datetime, run_id: int
) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO price_snapshots (
                app_id, snapshot_hour, captured_at, currency, price_initial, price_final,
                discount_percent, run_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (app_id, snapshot_hour) DO UPDATE SET
                captured_at = EXCLUDED.captured_at,
                currency = EXCLUDED.currency,
                price_initial = EXCLUDED.price_initial,
                price_final = EXCLUDED.price_final,
                discount_percent = EXCLUDED.discount_percent,
                run_id = EXCLUDED.run_id
            """,
            [
                (r.app_id, hour, captured_at, r.currency, r.price_initial, r.price_final,
                 r.discount_percent, run_id)
                for r in rows
            ],
        )


# --- review history --------------------------------------------------------------------


def review_history_loaded_at(conn: psycopg.Connection) -> dict[int, datetime]:
    """When each game's lifetime review history was last refreshed."""
    rows = conn.execute(
        "SELECT app_id, MAX(loaded_at) FROM review_history WHERE kind = 'rollup' GROUP BY app_id"
    ).fetchall()
    return {int(app_id): loaded_at for app_id, loaded_at in rows}


def replace_review_history(
    conn: psycopg.Connection, app_id: int, periods: Sequence[ReviewPeriod], loaded_at: datetime
) -> None:
    """Full refresh for the lifetime rollups, incremental upsert for the recent daily rows.

    Steam returns the whole history every time, and may switch a game from weekly to
    monthly buckets as it ages, so old rollups are deleted rather than merged.
    """
    rollups = [p for p in periods if p.kind == "rollup"]
    recent = [p for p in periods if p.kind == "recent"]
    with conn.transaction(), conn.cursor() as cur:
        if rollups:
            cur.execute("DELETE FROM review_history WHERE app_id = %s AND kind = 'rollup'", (app_id,))
        cur.executemany(
            """
            INSERT INTO review_history (app_id, kind, period_start, granularity, positive, negative, loaded_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (app_id, kind, period_start) DO UPDATE SET
                granularity = EXCLUDED.granularity,
                positive = EXCLUDED.positive,
                negative = EXCLUDED.negative,
                loaded_at = EXCLUDED.loaded_at
            """,
            [
                (p.app_id, p.kind, p.period_start, p.granularity, p.positive, p.negative, loaded_at)
                for p in rollups + recent
            ],
        )
