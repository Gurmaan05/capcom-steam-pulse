"""Publish: CSV exports for Tableau, the daily markdown report, and an optional Google Sheets sync."""

from __future__ import annotations

import json
import logging
import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg

from .config import LOCAL_TZ

log = logging.getLogger(__name__)

# File name -> query. Each export is one view, so Tableau sees clean, documented metrics.
EXPORTS: dict[str, str] = {
    "game_summary.csv": "SELECT * FROM v_game_summary ORDER BY game",
    "daily_game_metrics.csv": "SELECT * FROM v_daily_game_metrics ORDER BY game, date_pt",
    "hourly_players.csv": "SELECT * FROM v_hourly_players ORDER BY game, snapshot_hour_utc",
    "review_history.csv": "SELECT * FROM v_review_history ORDER BY game, month",
}

# Google Sheets tabs. Hourly data is capped at 90 days to stay inside Sheets' size limits.
SHEET_TABS: dict[str, str] = {
    "game_summary": EXPORTS["game_summary.csv"],
    "daily_game_metrics": EXPORTS["daily_game_metrics.csv"],
    "hourly_players": (
        "SELECT * FROM v_hourly_players "
        "WHERE snapshot_hour_utc > (now() AT TIME ZONE 'UTC') - INTERVAL '90 days' "
        "ORDER BY game, snapshot_hour_utc"
    ),
    "review_history": EXPORTS["review_history.csv"],
}
SHEET_CHUNK_ROWS = 5000  # rows per Sheets API write request


# --- CSV exports ------------------------------------------------------------------------


def export_csvs(conn: psycopg.Connection, out_dir: Path) -> dict[str, int]:
    """Write each view to CSV with Postgres COPY. Files are swapped in atomically,
    so a failed export never leaves a half-written file behind."""
    out_dir.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    for filename, query in EXPORTS.items():
        tmp = out_dir / f".{filename}.tmp"
        with conn.cursor() as cur:
            with tmp.open("wb") as fh, cur.copy(f"COPY ({query}) TO STDOUT WITH (FORMAT CSV, HEADER)") as copy:
                for chunk in copy:
                    fh.write(chunk)
            counts[filename] = int(cur.execute(f"SELECT count(*) FROM ({query}) AS q").fetchone()[0])
        tmp.replace(out_dir / filename)
        log.info("Exported %s (%d rows)", filename, counts[filename])
    return counts


# --- daily report -----------------------------------------------------------------------


def _frame(conn: psycopg.Connection, query: str, params: Any = None) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(query, params)
        columns = [c.name for c in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)


def _num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _int_text(value: Any) -> str:
    number = _num(value)
    return "—" if number is None else f"{number:,.0f}"


def _change_text(value: Any) -> str:
    number = _num(value)
    if number is None:
        return "—"
    return f"+{number:.1f}%" if number > 0 else f"{number:.1f}%"


def _share_text(pct: Any, count: Any) -> str:
    pct, count = _num(pct), _num(count)
    if pct is None or not count:
        return "—"
    return f"{pct:.1f}% of {count:,.0f}"


def _str(value: Any) -> str | None:
    """pandas turns missing text into NaN; treat that the same as None."""
    return value if isinstance(value, str) and value else None


def _price_text(row: pd.Series) -> str:
    final = _num(row.get("price_final"))
    if final is None:
        return "—"
    if final == 0:
        return "Free"
    currency = _str(row.get("currency"))
    symbol = "$" if currency in (None, "USD") else f"{currency} "
    discount = _num(row.get("discount_percent")) or 0
    text = f"{symbol}{final:,.2f}"
    return f"{text} (-{discount:.0f}%)" if discount > 0 else text


def _pt(value: datetime | date, with_time: bool = True) -> str:
    if isinstance(value, datetime):
        local = value.astimezone(ZoneInfo(LOCAL_TZ)) if value.tzinfo else value
        if with_time:
            hour = local.hour % 12 or 12
            return f"{local:%b} {local.day}, {local.year}, {hour}:{local:%M} {local:%p} PT"
        return f"{local:%b} {local.day}, {local.year}"
    return f"{value:%b} {value.day}, {value.year}"


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _table(headers: list[str], rows: list[list[Any]], align: list[str]) -> list[str]:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(align) + "|"]
    lines += ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return lines


def build_report(conn: psycopg.Connection, now: datetime, dashboard_url: str | None = None) -> str:
    summary = _frame(conn, "SELECT * FROM v_game_summary")
    for column in ("players_now", "peak_24h", "avg_7d", "avg_7d_change_pct", "pct_positive_last_30d",
                   "reviews_last_30d", "discount_percent"):
        summary[column] = pd.to_numeric(summary[column], errors="coerce")
    summary = summary.sort_values(["players_now", "game"], ascending=[False, True], na_position="last")

    issues = _frame(
        conn,
        """
        SELECT d.checked_at, d.check_name, d.severity, g.name AS game, d.detail
        FROM dq_issues d LEFT JOIN games g ON g.app_id = d.app_id
        WHERE d.checked_at > %s
        ORDER BY d.checked_at DESC, d.issue_id DESC
        """,
        (now - timedelta(hours=24),),
    )

    tracking_since = summary["tracking_since_pt"].dropna()
    meta = [f"Updated {_pt(now)}", f"{len(summary)} games tracked"]
    if not tracking_since.empty:
        meta.append(f"hourly data since {_pt(tracking_since.min(), with_time=False)}")
    if dashboard_url:
        meta.append(f"[Tableau dashboard]({dashboard_url})")

    lines = ["# Capcom on Steam: daily pulse", "", "_" + " · ".join(meta) + "_", "", "## Right now", ""]
    rows = [
        [
            r["game"],
            _int_text(r["players_now"]),
            _int_text(r["peak_24h"]),
            _int_text(r["avg_7d"]),
            _change_text(r["avg_7d_change_pct"]),
            _share_text(r["pct_positive_all_time"], r["total_reviews"]),
            _share_text(r["pct_positive_last_30d"], r["reviews_last_30d"]),
            _price_text(r),
        ]
        for _, r in summary.iterrows()
    ]
    lines += _table(
        ["Game", "Players now", "24h peak", "7-day avg", "vs prior 7 days",
         "Positive reviews (all time)", "Positive reviews (30 days)", "Price"],
        rows,
        ["---", "---:", "---:", "---:", "---:", "---", "---", "---"],
    )

    lines += ["", "## Highlights", ""] + _highlights(summary) + ["", "## Data quality (last 24 hours)", ""]
    if issues.empty:
        lines.append("All checks passed.")
    else:
        fails = int((issues["severity"] == "fail").sum())
        warns = int((issues["severity"] == "warn").sum())
        lines.append(f"{fails} failure(s) and {warns} warning(s). Most recent first:")
        lines.append("")
        shown = issues.head(20)
        lines += _table(
            ["When", "Check", "Game", "Severity", "Detail"],
            [[_pt(r["checked_at"]), r["check_name"], _str(r["game"]) or "—", r["severity"], r["detail"]]
             for _, r in shown.iterrows()],
            ["---", "---", "---", "---", "---"],
        )
        if len(issues) > len(shown):
            lines.append(f"\n…and {len(issues) - len(shown)} more in the dq_issues table.")

    lines += [
        "",
        "---",
        "_Generated automatically by the daily Publish workflow. Player counts are concurrent players at "
        "the time of each hourly snapshot, not daily active users or sales. Data comes from the Steam Web "
        "API and public Steam store endpoints. Independent project, not affiliated with Capcom or Valve._",
        "",
    ]
    return "\n".join(lines)


def _highlights(summary: pd.DataFrame) -> list[str]:
    points: list[str] = []
    playing = summary.dropna(subset=["players_now"])
    if not playing.empty:
        top = playing.loc[playing["players_now"].idxmax()]
        points.append(f"- **Most played right now:** {top['game']} ({_int_text(top['players_now'])} players)")

    trend = summary.dropna(subset=["avg_7d_change_pct"])
    if len(trend) >= 2:
        up = trend.loc[trend["avg_7d_change_pct"].idxmax()]
        down = trend.loc[trend["avg_7d_change_pct"].idxmin()]
        points.append(f"- **Biggest weekly gain:** {up['game']} ({_change_text(up['avg_7d_change_pct'])} "
                      "7-day average vs the week before)")
        points.append(f"- **Biggest weekly drop:** {down['game']} ({_change_text(down['avg_7d_change_pct'])})")
    else:
        points.append("- Week-over-week trends appear once there are 14 days of hourly data.")

    on_sale = summary[summary["discount_percent"].fillna(0) > 0]
    if not on_sale.empty:
        deals = ", ".join(f"{r['game']} (-{r['discount_percent']:.0f}%)" for _, r in on_sale.iterrows())
        points.append(f"- **On sale:** {deals}")

    recent = summary[summary["reviews_last_30d"].fillna(0) >= 50].dropna(subset=["pct_positive_last_30d"])
    if not recent.empty:
        best = recent.loc[recent["pct_positive_last_30d"].idxmax()]
        points.append(f"- **Best recent reception:** {best['game']} "
                      f"({best['pct_positive_last_30d']:.1f}% positive over the last 30 days)")
    return points


def write_report(conn: psycopg.Connection, path: Path, now: datetime, dashboard_url: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(build_report(conn, now, dashboard_url), encoding="utf-8")
    tmp.replace(path)


# --- optional: Google Sheets sync for an auto-refreshing Tableau Public dashboard ------------


def _sheet_value(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return value


def make_sheets_client(credentials_json: str) -> Any:
    import gspread  # imported here so the core pipeline doesn't need Google credentials

    return gspread.service_account_from_dict(json.loads(credentials_json))


def sync_google_sheets(conn: psycopg.Connection, client: Any, sheet_id: str) -> dict[str, int]:
    """Overwrite one tab per view in the given spreadsheet."""
    book = client.open_by_key(sheet_id)
    existing = {ws.title: ws for ws in book.worksheets()}
    counts: dict[str, int] = {}
    for tab, query in SHEET_TABS.items():
        with conn.cursor() as cur:
            cur.execute(query)
            header = [c.name for c in cur.description]
            values = [header] + [[_sheet_value(v) for v in row] for row in cur.fetchall()]
        sheet = existing.get(tab) or book.add_worksheet(title=tab, rows=len(values), cols=len(header))
        sheet.clear()
        sheet.resize(rows=max(len(values), 2), cols=len(header))
        for start in range(0, len(values), SHEET_CHUNK_ROWS):
            # raw=False lets Sheets type dates and numbers, so Tableau reads them correctly
            sheet.update(values=values[start:start + SHEET_CHUNK_ROWS], range_name=f"A{start + 1}", raw=False)
        counts[tab] = len(values) - 1
        log.info("Synced Google Sheets tab %s (%d rows)", tab, counts[tab])
    return counts
