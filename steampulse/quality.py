"""Data quality checks.

Problems go into the dq_issues table instead of stopping the pipeline, so one bad
response never costs a whole hour of data. The daily report lists anything from
the last 24 hours. A run where every call fails exits with an error instead, so
GitHub emails you.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import psycopg

# Thresholds. Loosen them if a check turns out to be noisy for the games you track.
ANOMALY_MIN_MEDIAN = 50  # skip games that usually have fewer players than this
ANOMALY_MIN_HISTORY = 24  # hourly snapshots needed before judging a value
SPIKE_FACTOR = 5.0  # flag a count above 5x the trailing 7-day median...
DROP_FACTOR = 0.2  # ...or below 0.2x of it
REVIEW_DROP_FACTOR = 0.95  # lifetime review total fell more than 5% between snapshots
STALE_AFTER = timedelta(hours=3)
MIN_HOURS_PER_DAY = 20  # fewer hourly snapshots than this in 24 hours is a coverage gap


@dataclass(frozen=True)
class Issue:
    check_name: str
    severity: str  # 'warn' or 'fail'
    app_id: int | None
    detail: str


def collect_checks(conn: psycopg.Connection, hour: datetime) -> list[Issue]:
    """Checks on the snapshot that was just loaded."""
    return (
        _publisher_is_capcom(conn)
        + _price_sanity(conn, hour)
        + _review_totals(conn, hour)
        + _review_source(conn, hour)
        + _player_anomalies(conn, hour)
    )


def publish_checks(conn: psycopg.Connection, now: datetime) -> list[Issue]:
    """Daily checks on the dataset as a whole."""
    return _stale_data(conn, now) + _coverage(conn, now)


def record_issues(conn: psycopg.Connection, run_id: int, checked_at: datetime, issues: Sequence[Issue]) -> None:
    if not issues:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO dq_issues (run_id, checked_at, check_name, severity, app_id, detail)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [(run_id, checked_at, i.check_name, i.severity, i.app_id, i.detail) for i in issues],
        )


# --- collect checks ---------------------------------------------------------------------


def _publisher_is_capcom(conn: psycopg.Connection) -> list[Issue]:
    rows = conn.execute(
        """
        SELECT app_id, name, publishers FROM games
        WHERE is_tracked AND publishers IS NOT NULL
          AND strpos(lower(publishers), 'capcom') = 0
        """
    ).fetchall()
    return [
        Issue("publisher_is_capcom", "fail", app_id,
              f"Steam lists the publisher of app {app_id} as '{publishers}', not Capcom. "
              f"Check the app_id for {name} in config/project.toml.")
        for app_id, name, publishers in rows
    ]


def _price_sanity(conn: psycopg.Connection, hour: datetime) -> list[Issue]:
    rows = conn.execute(
        """
        SELECT app_id, price_initial, price_final, discount_percent FROM price_snapshots
        WHERE snapshot_hour = %s
          AND (discount_percent < 0 OR discount_percent > 100 OR price_final > price_initial)
        """,
        (hour,),
    ).fetchall()
    return [
        Issue("price_sanity", "fail", app_id,
              f"Impossible price: list {initial}, final {final}, discount {discount}%.")
        for app_id, initial, final, discount in rows
    ]


def _review_totals(conn: psycopg.Connection, hour: datetime) -> list[Issue]:
    issues: list[Issue] = []
    rows = conn.execute(
        """
        SELECT app_id, total_positive, total_negative, total_reviews FROM review_snapshots
        WHERE snapshot_hour = %s AND total_positive + total_negative <> total_reviews
        """,
        (hour,),
    ).fetchall()
    issues += [
        Issue("review_totals_add_up", "warn", app_id,
              f"{pos:,} positive + {neg:,} negative doesn't equal the {total:,} total Steam reported.")
        for app_id, pos, neg, total in rows
    ]
    rows = conn.execute(
        """
        WITH ranked AS (
            SELECT app_id, snapshot_hour, total_reviews,
                   LAG(total_reviews) OVER (PARTITION BY app_id ORDER BY snapshot_hour) AS previous
            FROM review_snapshots
            WHERE snapshot_hour > %(hour)s - INTERVAL '3 days' AND snapshot_hour <= %(hour)s
        )
        SELECT app_id, total_reviews, previous FROM ranked
        WHERE snapshot_hour = %(hour)s AND previous > 0 AND total_reviews < previous * %(factor)s
        """,
        {"hour": hour, "factor": REVIEW_DROP_FACTOR},
    ).fetchall()
    issues += [
        Issue("review_totals_dropped", "warn", app_id,
              f"Lifetime reviews fell from {previous:,} to {total:,} since the last snapshot. "
              "Reviews rarely disappear in bulk, so this usually means a filter or API change.")
        for app_id, total, previous in rows
    ]
    return issues


def _review_source(conn: psycopg.Connection, hour: datetime) -> list[Issue]:
    rows = conn.execute(
        "SELECT app_id FROM review_snapshots WHERE snapshot_hour = %s AND source = 'appreviews_legacy'",
        (hour,),
    ).fetchall()
    return [
        Issue("review_endpoint_fallback", "warn", app_id,
              "Steam's current review API (IUserReviewsService/GetAppReviews) failed, so totals came "
              "from the deprecated /appreviews endpoint. Check the collect log for the error.")
        for (app_id,) in rows
    ]


def _player_anomalies(conn: psycopg.Connection, hour: datetime) -> list[Issue]:
    rows = conn.execute(
        """
        WITH baseline AS (
            SELECT app_id,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY player_count) AS median,
                   COUNT(*) AS n
            FROM player_snapshots
            WHERE snapshot_hour >= %(hour)s - INTERVAL '7 days' AND snapshot_hour < %(hour)s
            GROUP BY app_id
        )
        SELECT p.app_id, p.player_count, b.median
        FROM player_snapshots p
        JOIN baseline b USING (app_id)
        JOIN games g USING (app_id)
        WHERE p.snapshot_hour = %(hour)s
          AND NOT COALESCE(g.coming_soon, FALSE)
          AND b.n >= %(min_n)s AND b.median >= %(min_median)s
          AND (p.player_count > %(spike)s * b.median OR p.player_count < %(drop)s * b.median)
        """,
        {"hour": hour, "min_n": ANOMALY_MIN_HISTORY, "min_median": ANOMALY_MIN_MEDIAN,
         "spike": SPIKE_FACTOR, "drop": DROP_FACTOR},
    ).fetchall()
    issues = []
    for app_id, count, median in rows:
        ratio = count / median
        if count == 0:
            detail = f"0 players against a 7-day median of {median:,.0f}. Probably an API glitch."
        elif ratio > 1:
            detail = (f"{count:,} players is {ratio:.1f}x the 7-day median of {median:,.0f}. "
                      "Could be a launch, sale or update. Worth a look.")
        else:
            detail = (f"{count:,} players is only {ratio:.0%} of the 7-day median of {median:,.0f}. "
                      "Could be an outage or an API problem.")
        issues.append(Issue("player_count_anomaly", "warn", app_id, detail))
    return issues


# --- publish checks ---------------------------------------------------------------------


def _stale_data(conn: psycopg.Connection, now: datetime) -> list[Issue]:
    rows = conn.execute(
        """
        SELECT g.app_id, g.name, MAX(p.snapshot_hour) AS latest
        FROM games g
        LEFT JOIN player_snapshots p USING (app_id)
        WHERE g.is_tracked
        GROUP BY g.app_id, g.name
        HAVING MAX(p.snapshot_hour) IS NULL OR MAX(p.snapshot_hour) < %s
        """,
        (now - STALE_AFTER,),
    ).fetchall()
    issues = []
    for app_id, name, latest in rows:
        if latest is None:
            detail = f"No player data collected for {name} yet."
        else:
            hours = (now - latest).total_seconds() / 3600
            detail = (f"Latest player snapshot for {name} is {hours:.0f} hours old. "
                      "Is the Collect workflow running?")
        issues.append(Issue("stale_data", "fail", app_id, detail))
    return issues


def _coverage(conn: psycopg.Connection, now: datetime) -> list[Issue]:
    rows = conn.execute(
        """
        SELECT app_id,
               COUNT(*) FILTER (WHERE snapshot_hour > %(now)s - INTERVAL '24 hours') AS captured
        FROM player_snapshots
        GROUP BY app_id
        HAVING MIN(snapshot_hour) <= %(now)s - INTERVAL '24 hours'
           AND COUNT(*) FILTER (WHERE snapshot_hour > %(now)s - INTERVAL '24 hours') < %(min_hours)s
        """,
        {"now": now, "min_hours": MIN_HOURS_PER_DAY},
    ).fetchall()
    return [
        Issue("hourly_coverage", "warn", app_id,
              f"Only {captured} of the last 24 hourly snapshots were captured. GitHub sometimes "
              "delays or skips scheduled runs; a few gaps a day are normal.")
        for app_id, captured in rows
    ]
