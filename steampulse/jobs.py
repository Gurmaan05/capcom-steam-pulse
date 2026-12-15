"""Orchestration: the two jobs GitHub Actions runs (collect every hour, publish once a day)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol, TypeVar

import psycopg

from . import db, quality
from .config import EXPORT_DIR, REPORT_PATH, Game
from .publish import export_csvs, make_sheets_client, sync_google_sheets, write_report
from .quality import Issue
from .steam import SteamError
from .transform import (
    GameDetails,
    PlayerCount,
    ReviewPeriod,
    ReviewSummary,
    TransformError,
    parse_app_details,
    parse_player_count,
    parse_review_histogram,
    parse_review_summary,
)

log = logging.getLogger(__name__)
T = TypeVar("T")

# Steam returns a game's whole review history in one call, so refresh it about once a day.
HISTORY_REFRESH_AFTER = timedelta(hours=20)


class SteamSource(Protocol):
    """What the jobs need from a Steam client (the real one, or a fake in tests)."""

    def current_players(self, app_id: int) -> Any: ...
    def review_summary(self, app_id: int) -> Any: ...
    def review_summary_legacy(self, app_id: int) -> Any: ...
    def app_details(self, app_id: int) -> Any: ...
    def review_histogram(self, app_id: int) -> Any: ...


@dataclass
class RunResult:
    run_id: int
    status: str = "running"
    calls_ok: int = 0
    calls_failed: int = 0
    issues: list[Issue] = field(default_factory=list)
    exports: dict[str, int] = field(default_factory=dict)

    @property
    def warnings(self) -> int:
        return sum(i.severity == "warn" for i in self.issues)

    @property
    def failures(self) -> int:
        return sum(i.severity == "fail" for i in self.issues)

    def attempt(self, check_name: str, severity: str, app_id: int, step: Callable[..., T], *args: Any) -> T | None:
        """Run one extract+transform step; record a data quality issue instead of raising."""
        try:
            value = step(*args)
        except (SteamError, TransformError) as exc:
            self.calls_failed += 1
            self.issues.append(Issue(check_name, severity, app_id, str(exc)))
            log.warning("%s failed for app %s: %s", check_name, app_id, exc)
            return None
        self.calls_ok += 1
        return value


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def fetch_player_count(client: SteamSource, app_id: int) -> PlayerCount:
    return parse_player_count(app_id, client.current_players(app_id))


def fetch_details(client: SteamSource, app_id: int) -> GameDetails:
    return parse_app_details(app_id, client.app_details(app_id))


def fetch_review_history(client: SteamSource, app_id: int, today: date) -> list[ReviewPeriod]:
    return parse_review_histogram(app_id, client.review_histogram(app_id), today=today)


def fetch_review_summary(client: SteamSource, app_id: int) -> ReviewSummary:
    """Use Steam's current review API; fall back to the deprecated endpoint only if it fails."""
    try:
        return parse_review_summary(app_id, client.review_summary(app_id), source="GetAppReviews")
    except (SteamError, TransformError) as current_error:
        log.warning("GetAppReviews failed for app %s (%s); trying the legacy endpoint", app_id, current_error)
        try:
            legacy = client.review_summary_legacy(app_id)
            return parse_review_summary(app_id, legacy, source="appreviews_legacy")
        except (SteamError, TransformError) as legacy_error:
            raise TransformError(
                f"app {app_id}: current review API failed ({current_error}) "
                f"and the legacy endpoint failed too ({legacy_error})"
            ) from legacy_error


def collect(
    conn: psycopg.Connection, client: SteamSource, games: Sequence[Game], now: datetime | None = None
) -> RunResult:
    """Hourly job: snapshot players, reviews and prices for every game, then run checks."""
    now = now or _utcnow()
    hour = now.replace(minute=0, second=0, microsecond=0)
    db.sync_games(conn, games)
    with _tracked_run(conn, "collect", now) as result:
        # Extract + transform. Each call can fail on its own without affecting the others.
        players: list[PlayerCount] = []
        reviews: list[ReviewSummary] = []
        details: list[GameDetails] = []
        for game in games:
            app_id = game.app_id
            count = result.attempt("extract_players", "fail", app_id, fetch_player_count, client, app_id)
            summary = result.attempt("extract_reviews", "fail", app_id, fetch_review_summary, client, app_id)
            info = result.attempt("extract_details", "fail", app_id, fetch_details, client, app_id)
            if count is not None:
                players.append(count)
            if summary is not None:
                reviews.append(summary)
            if info is not None:
                details.append(info)

        # Load everything from this hour in one transaction: all of it lands, or none of it.
        with conn.transaction():
            db.upsert_player_counts(conn, players, hour, now, result.run_id)
            db.upsert_review_summaries(conn, reviews, hour, now, result.run_id)
            db.upsert_prices(conn, [d.price for d in details], hour, now, result.run_id)
            db.update_game_details(conn, details, now)

        # Lifetime review history: refreshed about once a day per game, and retried
        # every hour until it succeeds. The first run backfills it automatically.
        loaded = db.review_history_loaded_at(conn)
        for game in games:
            app_id = game.app_id
            last = loaded.get(app_id)
            if last is not None and now - last < HISTORY_REFRESH_AFTER:
                continue
            periods = result.attempt(
                "extract_review_history", "warn", app_id, fetch_review_history, client, app_id, now.date()
            )
            if periods:
                db.replace_review_history(conn, app_id, periods, now)

        result.issues += quality.collect_checks(conn, hour)
        quality.record_issues(conn, result.run_id, now, result.issues)
        if result.calls_failed == 0:
            result.status = "success"
        else:
            result.status = "failed" if result.calls_ok == 0 else "partial"
    return result


def publish(
    conn: psycopg.Connection,
    *,
    now: datetime | None = None,
    export_dir: Path = EXPORT_DIR,
    report_path: Path = REPORT_PATH,
    dashboard_url: str | None = None,
    sheet_id: str | None = None,
    sheets_credentials: str | None = None,
    sheets_client: Any = None,
) -> RunResult:
    """Daily job: dataset-level checks, CSV exports, the markdown report and the optional Sheets sync."""
    now = now or _utcnow()
    with _tracked_run(conn, "publish", now) as result:
        result.issues += quality.publish_checks(conn, now)

        if sheet_id and (sheets_client is not None or sheets_credentials):
            try:
                client = sheets_client if sheets_client is not None else make_sheets_client(sheets_credentials)
                sync_google_sheets(conn, client, sheet_id)
                result.calls_ok += 1
            except Exception as exc:  # any Google auth/API error; the CSV exports still go out
                result.calls_failed += 1
                result.issues.append(
                    Issue("google_sheets_sync", "warn", None, f"Google Sheets sync failed: {exc}")
                )
                log.exception("Google Sheets sync failed")

        quality.record_issues(conn, result.run_id, now, result.issues)
        result.exports = export_csvs(conn, export_dir)
        write_report(conn, report_path, now, dashboard_url)
        result.status = "success" if result.calls_failed == 0 else "partial"
    return result


@contextmanager
def _tracked_run(conn: psycopg.Connection, job: str, now: datetime) -> Iterator[RunResult]:
    """Record a run in pipeline_runs, marking it failed if the job crashes partway through."""
    result = RunResult(run_id=db.start_run(conn, job, now))
    try:
        yield result
    except Exception:
        result.status = "failed"
        try:
            _finish(conn, result)
        except Exception:  # the database itself may be what broke
            log.exception("Couldn't record the failed run")
        raise
    _finish(conn, result)


def _finish(conn: psycopg.Connection, result: RunResult) -> None:
    db.finish_run(
        conn,
        result.run_id,
        status=result.status,
        calls_ok=result.calls_ok,
        calls_failed=result.calls_failed,
        dq_warnings=result.warnings,
        dq_failures=result.failures,
        at=_utcnow(),
    )
