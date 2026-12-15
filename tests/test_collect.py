"""End-to-end tests of the hourly collect job against a real Postgres database."""

from datetime import datetime, timedelta, timezone

import pytest

from steampulse import __main__ as cli
from steampulse import config, db, jobs
from steampulse.config import Game
from tests.conftest import TEST_DATABASE_URL
from tests.fakes import FakeSteamClient

GAMES = [
    Game(1001, "Alpha", "Franchise A"),
    Game(1002, "Beta", "Franchise A"),
    Game(1003, "Gamma", "Franchise B"),
]


def hours_ago(n: int) -> datetime:
    """A timestamp n hours in the past, 5 minutes after the hour (like a real scheduled run)."""
    top = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return top - timedelta(hours=n) + timedelta(minutes=5)


def scalar(conn, query, params=None):
    return conn.execute(query, params).fetchone()[0]


def issues(conn, check_name=None):
    rows = conn.execute("SELECT check_name, severity, app_id, detail FROM dq_issues ORDER BY issue_id").fetchall()
    return [r for r in rows if check_name is None or r[0] == check_name]


def test_collect_loads_every_source(conn):
    client = FakeSteamClient()
    result = jobs.collect(conn, client, GAMES, now=hours_ago(1))

    assert result.status == "success"
    assert result.calls_ok == 3 * 3 + 3  # players, reviews, details per game + history backfill
    assert scalar(conn, "SELECT count(*) FROM player_snapshots") == 3
    assert scalar(conn, "SELECT count(*) FROM review_snapshots WHERE source = 'GetAppReviews'") == 3
    assert scalar(conn, "SELECT count(*) FROM price_snapshots") == 3
    assert scalar(conn, "SELECT count(*) FROM review_history WHERE kind = 'rollup'") == 9
    assert scalar(conn, "SELECT count(*) FROM review_history WHERE kind = 'recent'") == 6
    assert scalar(conn, "SELECT steam_name FROM games WHERE app_id = 1001") == "Game 1001"
    assert scalar(conn, "SELECT status FROM pipeline_runs WHERE run_id = %s", (result.run_id,)) == "success"
    assert issues(conn) == []


def test_rerun_in_the_same_hour_updates_instead_of_duplicating(conn):
    client = FakeSteamClient()
    first = hours_ago(2)
    jobs.collect(conn, client, GAMES, now=first)
    client.players = {1001: 2000, 1002: 2000, 1003: 2000}
    jobs.collect(conn, client, GAMES, now=first + timedelta(minutes=30))

    assert scalar(conn, "SELECT count(*) FROM player_snapshots") == 3
    assert scalar(conn, "SELECT min(player_count) FROM player_snapshots") == 2000
    assert client.count_calls("histogram") == 3  # history isn't re-fetched within 20 hours


def test_review_api_falls_back_to_the_legacy_endpoint(conn):
    client = FakeSteamClient()
    client.failures.add(("reviews", 1001))
    result = jobs.collect(conn, client, GAMES, now=hours_ago(1))

    assert result.status == "success"
    assert scalar(conn, "SELECT source FROM review_snapshots WHERE app_id = 1001") == "appreviews_legacy"
    assert [(r[1], r[2]) for r in issues(conn, "review_endpoint_fallback")] == [("warn", 1001)]


def test_one_failing_call_doesnt_block_the_rest(conn):
    client = FakeSteamClient()
    client.failures.add(("players", 1002))
    result = jobs.collect(conn, client, GAMES, now=hours_ago(1))

    assert result.status == "partial"
    assert scalar(conn, "SELECT count(*) FROM player_snapshots") == 2
    assert scalar(conn, "SELECT count(*) FROM review_snapshots") == 3
    assert [(r[1], r[2]) for r in issues(conn, "extract_players")] == [("fail", 1002)]


def test_total_outage_marks_the_run_failed(conn):
    client = FakeSteamClient()
    for method in ("players", "reviews", "reviews_legacy", "details", "histogram"):
        client.failures.add((method, None))
    result = jobs.collect(conn, client, GAMES, now=hours_ago(1))

    assert result.status == "failed"
    assert result.calls_ok == 0
    assert scalar(conn, "SELECT count(*) FROM player_snapshots") == 0
    assert scalar(conn, "SELECT status FROM pipeline_runs") == "failed"


def test_review_history_refreshes_daily_and_replaces_old_rollups(conn):
    client = FakeSteamClient()
    client.rollup_type = "week"
    start = hours_ago(30)
    jobs.collect(conn, client, GAMES, now=start)
    assert scalar(conn, "SELECT DISTINCT granularity FROM review_history WHERE kind = 'rollup'") == "week"

    jobs.collect(conn, client, GAMES, now=start + timedelta(hours=2))
    assert client.count_calls("histogram") == 3  # not due yet

    # A day later Steam switches the game to monthly buckets and the recent window moves on.
    client.rollup_type = "month"
    first_recent = client.recent_days[0]
    client.recent_days = [d + timedelta(days=1) for d in client.recent_days]
    jobs.collect(conn, client, GAMES, now=start + timedelta(hours=21))

    assert client.count_calls("histogram") == 6
    granularities = conn.execute(
        "SELECT DISTINCT granularity FROM review_history WHERE kind = 'rollup'"
    ).fetchall()
    assert granularities == [("month",)]  # no leftover weekly rows to double count
    recent_days = scalar(conn, "SELECT count(DISTINCT period_start) FROM review_history WHERE kind = 'recent'")
    assert recent_days == 3  # recent daily rows accumulate
    assert scalar(conn, "SELECT min(period_start) FROM review_history WHERE kind = 'recent'") == first_recent


def test_quality_checks_catch_wrong_publisher_and_impossible_price(conn):
    client = FakeSteamClient()
    client.publishers[1003] = "Some Other Publisher"
    client.prices[1002] = (1999, 2999, 0)  # final price above list price
    jobs.collect(conn, client, GAMES, now=hours_ago(1))

    assert [(r[1], r[2]) for r in issues(conn, "publisher_is_capcom")] == [("fail", 1003)]
    assert [(r[1], r[2]) for r in issues(conn, "price_sanity")] == [("fail", 1002)]


def test_player_spikes_and_zeros_are_flagged(conn):
    db.sync_games(conn, GAMES)
    now = hours_ago(1)
    conn.execute(
        """
        INSERT INTO player_snapshots (app_id, snapshot_hour, captured_at, player_count)
        SELECT app_id, h, h, 1000
        FROM unnest(ARRAY[1001, 1002, 1003]) AS app_id,
             generate_series(%(hour)s - INTERVAL '48 hours', %(hour)s - INTERVAL '1 hour', INTERVAL '1 hour') AS h
        """,
        {"hour": now.replace(minute=0)},
    )
    client = FakeSteamClient()
    client.players = {1001: 9000, 1002: 0, 1003: 1100}
    jobs.collect(conn, client, GAMES, now=now)

    flagged = {r[2]: r[3] for r in issues(conn, "player_count_anomaly")}
    assert set(flagged) == {1001, 1002}
    assert "9.0x" in flagged[1001]
    assert flagged[1002].startswith("0 players")


def test_cli_collect_and_publish(conn, monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setattr(config, "EXPORT_DIR", tmp_path / "exports")
    monkeypatch.setattr(config, "REPORT_PATH", tmp_path / "reports" / "latest.md")
    monkeypatch.setattr(cli, "SteamClient", FakeSteamClient)
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    assert cli.main(["collect"]) == 0
    assert scalar(conn, "SELECT count(*) FROM player_snapshots") == len(config.load_project().games)
    assert cli.main(["publish"]) == 0
    assert (tmp_path / "exports" / "game_summary.csv").exists()
    assert (tmp_path / "reports" / "latest.md").read_text().startswith("# Capcom on Steam")
    assert "Hourly collect: success" in summary_file.read_text()


def test_cli_exits_non_zero_when_nothing_works(conn, monkeypatch):
    class DownClient(FakeSteamClient):
        def __init__(self):
            super().__init__()
            for method in ("players", "reviews", "reviews_legacy", "details", "histogram"):
                self.failures.add((method, None))

    monkeypatch.setenv("DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setattr(cli, "SteamClient", DownClient)
    assert cli.main(["collect"]) == 1


def test_a_crash_is_recorded_as_a_failed_run(conn, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("checks crashed")

    monkeypatch.setattr(jobs.quality, "collect_checks", boom)
    with pytest.raises(RuntimeError, match="checks crashed"):
        jobs.collect(conn, FakeSteamClient(), GAMES, now=hours_ago(1))
    assert scalar(conn, "SELECT status FROM pipeline_runs") == "failed"
    assert scalar(conn, "SELECT count(*) FROM player_snapshots") == 3  # committed before the crash
