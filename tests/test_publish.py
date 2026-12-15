"""Views, CSV exports, the daily report and the Google Sheets sync, on seeded data."""

import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from steampulse import db, jobs, publish
from steampulse.config import Game
from steampulse.transform import ReviewPeriod
from tests.fakes import FakeSheetsClient

GAMES = [Game(1001, "Alpha", "Franchise A"), Game(1002, "Beta", "Franchise B")]
HOURS_SEEDED = 15 * 24 + 1


def seed(conn) -> datetime:
    """15 days of hourly data. Alpha averages 1,000 players in the prior week and 1,500 in the
    last week (+50%), Beta 500 -> 400 (-20%). Alpha is 50% off for the last 3 days."""
    now = datetime.now(timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    db.sync_games(conn, GAMES)
    conn.execute("UPDATE games SET release_date = DATE '2023-03-24', publishers = 'CAPCOM Co., Ltd.'")
    conn.execute(
        """
        INSERT INTO player_snapshots (app_id, snapshot_hour, captured_at, player_count)
        SELECT g.app_id, h, h,
               CASE WHEN h > %(hour)s - INTERVAL '7 days' THEN g.recent ELSE g.prior END
               + round(100 * sin(2 * pi() * EXTRACT(HOUR FROM h) / 24))::int
        FROM (VALUES (1001, 1500, 1000), (1002, 400, 500)) AS g (app_id, recent, prior),
             generate_series(%(hour)s - INTERVAL '15 days', %(hour)s, INTERVAL '1 hour') AS h
        """,
        {"hour": hour},
    )
    conn.execute(
        """
        INSERT INTO price_snapshots (app_id, snapshot_hour, captured_at, currency, price_initial,
                                     price_final, discount_percent)
        SELECT app_id, snapshot_hour, snapshot_hour, 'USD', 59.99,
               CASE WHEN on_sale THEN 29.99 ELSE 59.99 END, CASE WHEN on_sale THEN 50 ELSE 0 END
        FROM (SELECT app_id, snapshot_hour,
                     app_id = 1001 AND snapshot_hour > %(hour)s - INTERVAL '3 days' AS on_sale
              FROM player_snapshots) AS s
        """,
        {"hour": hour},
    )
    conn.execute(
        """
        INSERT INTO review_snapshots (app_id, snapshot_hour, captured_at, total_positive, total_negative,
                                      total_reviews, review_score, review_score_desc, source)
        SELECT app_id, snapshot_hour, snapshot_hour, 9000 + 90 * d, 1000 + 10 * d, 10000 + 100 * d,
               8, 'Very Positive', 'GetAppReviews'
        FROM (SELECT app_id, snapshot_hour,
                     floor(EXTRACT(EPOCH FROM snapshot_hour - (%(hour)s - INTERVAL '15 days')) / 86400)::int AS d
              FROM player_snapshots) AS s
        """,
        {"hour": hour},
    )
    today = now.date()
    periods = [
        ReviewPeriod(1001, "rollup", "month", date(2023, 3, 1), 900, 100),
        ReviewPeriod(1001, "rollup", "month", date(2023, 4, 1), 800, 100),
        ReviewPeriod(1001, "rollup", "month", date(2023, 5, 1), 700, 100),
    ] + [ReviewPeriod(1001, "recent", "day", today - timedelta(days=i), 50, 5) for i in range(1, 11)]
    db.replace_review_history(conn, 1001, periods, now)
    return now


def read_csv(path):
    with path.open(newline="") as fh:
        return list(csv.DictReader(fh))


def run_publish(conn, tmp_path, **kwargs):
    return jobs.publish(conn, export_dir=tmp_path / "exports", report_path=tmp_path / "latest.md", **kwargs)


def test_exports_have_the_documented_columns_and_metrics(conn, tmp_path):
    seed(conn)
    result = run_publish(conn, tmp_path)
    assert result.status == "success"
    assert result.issues == []
    out = tmp_path / "exports"

    summary = {r["game"]: r for r in read_csv(out / "game_summary.csv")}
    assert list(summary["Alpha"])[:6] == ["app_id", "game", "franchise", "release_date", "players_now",
                                          "players_as_of_pt"]
    assert summary["Alpha"]["avg_7d"] == "1500"
    assert summary["Alpha"]["avg_prior_7d"] == "1000"
    assert summary["Alpha"]["avg_7d_change_pct"] == "50.0"
    assert summary["Beta"]["avg_7d_change_pct"] == "-20.0"
    assert summary["Alpha"]["discount_percent"] == "50"
    assert summary["Alpha"]["price_final"] == "29.99"
    assert summary["Alpha"]["reviews_last_30d"] == "550"
    assert summary["Alpha"]["pct_positive_last_30d"] == "90.9"
    assert summary["Alpha"]["pct_positive_all_time"] == "90.0"
    assert summary["Beta"]["reviews_last_30d"] == ""

    hourly = read_csv(out / "hourly_players.csv")
    assert len(hourly) == 2 * HOURS_SEEDED == result.exports["hourly_players.csv"]
    first = hourly[0]
    assert {"snapshot_hour_utc", "snapshot_hour_pt", "hour_pt", "weekday_pt", "weekday_num_pt",
            "player_count", "discount_percent"} <= set(first)
    assert "+" not in first["snapshot_hour_utc"]  # plain timestamps, no UTC offset for Tableau to trip on
    assert 0 <= int(first["hour_pt"]) <= 23
    assert first["weekday_pt"] in {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}

    daily = [r for r in read_csv(out / "daily_game_metrics.csv") if r["game"] == "Alpha"]
    middle = daily[1:-1]  # the first and last Pacific-time days are partial
    assert {r["new_reviews"] for r in middle} == {"100"}
    assert {r["pct_positive_new_reviews"] for r in middle} == {"90.0"}
    assert all(r["avg_players_7d_rolling"] for r in daily)
    assert daily[-1]["on_sale_flag"] == "1"
    assert daily[0]["on_sale_flag"] == "0"

    history = read_csv(out / "review_history.csv")
    assert [r["month"] for r in history] == ["2023-03-01", "2023-04-01", "2023-05-01"]
    assert [r["months_since_release"] for r in history] == ["0", "1", "2"]
    assert [r["cumulative_reviews"] for r in history] == ["1000", "1900", "2700"]
    assert history[0]["pct_positive"] == "90.0"


def test_report_summarises_the_day(conn, tmp_path):
    seed(conn)
    run_publish(conn, tmp_path, dashboard_url="https://public.tableau.com/views/example")
    report = (tmp_path / "latest.md").read_text()

    assert report.startswith("# Capcom on Steam: daily pulse")
    assert "[Tableau dashboard](https://public.tableau.com/views/example)" in report
    assert "| Alpha |" in report and "| Beta |" in report
    assert "**Biggest weekly gain:** Alpha (+50.0%" in report
    assert "**Biggest weekly drop:** Beta (-20.0%)" in report
    assert "**On sale:** Alpha (-50%)" in report
    assert "$29.99 (-50%)" in report
    assert "**Best recent reception:** Alpha (90.9% positive" in report
    assert "All checks passed." in report


def test_publish_flags_stale_data_and_gaps(conn, tmp_path):
    db.sync_games(conn, GAMES + [Game(1003, "Gamma", "Franchise B")])
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    now = hour + timedelta(minutes=10)  # fixed clock so "N hours old" is deterministic
    # every other hour from 29 to 5 hours ago: data stopped 5 hours ago, with gaps before that
    conn.execute(
        """
        INSERT INTO player_snapshots (app_id, snapshot_hour, captured_at, player_count)
        SELECT app_id, h, h, 100
        FROM unnest(ARRAY[1001, 1002]) AS app_id,
             generate_series(%(hour)s - INTERVAL '29 hours', %(hour)s - INTERVAL '5 hours', INTERVAL '2 hours') AS h
        """,
        {"hour": hour},
    )
    result = run_publish(conn, tmp_path, now=now)

    stale = {i.app_id: i.detail for i in result.issues if i.check_name == "stale_data"}
    assert set(stale) == {1001, 1002, 1003}
    assert "5 hours old" in stale[1001]
    assert stale[1003].startswith("No player data")
    gaps = {i.app_id for i in result.issues if i.check_name == "hourly_coverage"}
    assert gaps == {1001, 1002}
    report = (tmp_path / "latest.md").read_text()
    assert "failure(s)" in report and "stale_data" in report


def test_google_sheets_sync_writes_each_view_in_chunks(conn, tmp_path, monkeypatch):
    seed(conn)
    monkeypatch.setattr(publish, "SHEET_CHUNK_ROWS", 100)
    client = FakeSheetsClient()
    result = run_publish(conn, tmp_path, sheet_id="sheet-123", sheets_client=client)

    assert result.status == "success"
    assert client.opened == ["sheet-123"]
    tabs = client.book.tabs
    assert {"game_summary", "daily_game_metrics", "hourly_players", "review_history"} <= set(tabs)

    hourly = tabs["hourly_players"]
    assert hourly.cleared == 1
    assert hourly.rows == 2 * HOURS_SEEDED + 1
    ranges = [r for r, _, _ in hourly.updates]
    assert ranges[:3] == ["A1", "A101", "A201"] and len(ranges) == 8
    header = hourly.updates[0][1][0]
    assert header[:4] == ["app_id", "game", "franchise", "snapshot_hour_utc"]
    assert all(raw is False for _, _, raw in hourly.updates)

    summary_rows = tabs["game_summary"].updates[0][1]
    alpha = dict(zip(summary_rows[0], next(r for r in summary_rows[1:] if r[1] == "Alpha"), strict=True))
    assert alpha["price_final"] == 29.99 and isinstance(alpha["price_final"], float)
    assert alpha["release_date"] == "2023-03-24"
    beta = dict(zip(summary_rows[0], next(r for r in summary_rows[1:] if r[1] == "Beta"), strict=True))
    assert beta["reviews_last_30d"] == ""


def test_sheets_failure_is_logged_but_csvs_still_publish(conn, tmp_path):
    seed(conn)
    result = run_publish(conn, tmp_path, sheet_id="sheet-123", sheets_client=FakeSheetsClient(fail=True))

    assert result.status == "partial"
    assert [(i.check_name, i.severity) for i in result.issues] == [("google_sheets_sync", "warn")]
    assert (tmp_path / "exports" / "game_summary.csv").exists()
    assert "google_sheets_sync" in (tmp_path / "latest.md").read_text()


def test_sheet_values_are_converted_for_the_api():
    stamp = datetime(2026, 12, 14, 18, 0)
    assert publish._sheet_value(None) == ""
    assert publish._sheet_value(Decimal("29.99")) == 29.99
    assert publish._sheet_value(stamp) == "2026-12-14 18:00:00"
    assert publish._sheet_value(date(2026, 12, 14)) == "2026-12-14"
    assert publish._sheet_value(True) == "TRUE"
    assert publish._sheet_value("Alpha") == "Alpha"


def test_publish_works_on_an_empty_database(conn, tmp_path):
    db.sync_games(conn, GAMES)
    result = run_publish(conn, tmp_path)

    assert result.exports["hourly_players.csv"] == 0
    assert read_csv(tmp_path / "exports" / "game_summary.csv")[0]["players_now"] == ""
    assert {i.check_name for i in result.issues} == {"stale_data"}
    report = (tmp_path / "latest.md").read_text()
    assert "Week-over-week trends appear once there are 14 days of hourly data." in report
