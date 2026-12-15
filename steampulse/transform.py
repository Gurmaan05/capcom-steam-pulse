"""Transform: validate raw Steam JSON and turn it into typed records.

Anything unexpected raises TransformError with a message naming the app and the
field, so the data quality log says exactly what broke and where.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

STEAM_LAUNCH = date(2003, 9, 12)  # nothing on Steam can be older than this
STEAM_DATE_FORMATS = ("%b %d, %Y", "%d %b, %Y", "%B %d, %Y", "%d %B, %Y", "%d %b %Y", "%Y-%m-%d")


class TransformError(ValueError):
    """A Steam response didn't have the shape or values we expect."""


@dataclass(frozen=True)
class PlayerCount:
    app_id: int
    player_count: int


@dataclass(frozen=True)
class ReviewSummary:
    app_id: int
    total_positive: int
    total_negative: int
    total_reviews: int
    review_score: int | None
    review_score_desc: str | None
    source: str  # which endpoint answered


@dataclass(frozen=True)
class Price:
    app_id: int
    currency: str | None
    price_initial: Decimal | None  # list price, in currency units (dollars, not cents)
    price_final: Decimal | None  # price after any discount
    discount_percent: int


@dataclass(frozen=True)
class GameDetails:
    app_id: int
    steam_name: str
    developers: str | None
    publishers: str | None
    release_date: date | None
    coming_soon: bool
    genres: str | None
    is_free: bool
    price: Price


@dataclass(frozen=True)
class ReviewPeriod:
    app_id: int
    kind: str  # 'rollup' = full lifetime history, 'recent' = daily counts for the last 30 days
    granularity: str  # 'day', 'week' or 'month'
    period_start: date
    positive: int
    negative: int


# --- small helpers ---------------------------------------------------------------


def _int(value: Any, field: str, app_id: int) -> int:
    if value is None or isinstance(value, bool):
        raise TransformError(f"app {app_id}: {field} is missing or not a number ({value!r})")
    if isinstance(value, float) and not value.is_integer():
        raise TransformError(f"app {app_id}: {field}={value!r} is not a whole number")
    try:
        return int(value)
    except (TypeError, ValueError):
        raise TransformError(f"app {app_id}: {field}={value!r} is not a whole number") from None


def _count(value: Any, field: str, app_id: int) -> int:
    number = _int(value, field, app_id)
    if number < 0:
        raise TransformError(f"app {app_id}: {field}={number} is negative")
    return number


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _join(values: Any) -> str | None:
    if not isinstance(values, list):
        return _text(values)
    return ", ".join(t for t in (_text(v) for v in values) if t) or None


def _money(cents: Any, field: str, app_id: int) -> Decimal:
    return (Decimal(_count(cents, field, app_id)) / 100).quantize(Decimal("0.01"))


def parse_steam_date(text: Any) -> date | None:
    """Steam formats release dates for humans ("Mar 23, 2023"); return None for "Coming soon"."""
    if not isinstance(text, str) or not text.strip():
        return None
    for fmt in STEAM_DATE_FORMATS:
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            continue
    return None


# --- parsers, one per endpoint -------------------------------------------------------


def parse_player_count(app_id: int, payload: Any) -> PlayerCount:
    body = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        raise TransformError(f"app {app_id}: player count response has no 'response' object")
    if body.get("result") != 1 or "player_count" not in body:
        raise TransformError(
            f"app {app_id}: Steam returned result={body.get('result')!r} and no player_count "
            "(wrong app ID, or the game isn't out yet)"
        )
    return PlayerCount(app_id, _count(body["player_count"], "player_count", app_id))


def parse_review_summary(app_id: int, payload: Any, source: str) -> ReviewSummary:
    if not isinstance(payload, dict):
        raise TransformError(f"app {app_id}: review response isn't a JSON object")
    # The current Web API wraps results in {"response": ...}; the legacy endpoint doesn't.
    body = payload["response"] if isinstance(payload.get("response"), dict) else payload
    if "success" in body and body["success"] not in (1, True):
        raise TransformError(f"app {app_id}: review endpoint returned success={body['success']!r}")
    summary = body.get("query_summary")
    if not isinstance(summary, dict) or "total_reviews" not in summary:
        raise TransformError(f"app {app_id}: review response has no query_summary totals")
    score = summary.get("review_score")
    return ReviewSummary(
        app_id=app_id,
        total_positive=_count(summary.get("total_positive"), "total_positive", app_id),
        total_negative=_count(summary.get("total_negative"), "total_negative", app_id),
        total_reviews=_count(summary.get("total_reviews"), "total_reviews", app_id),
        review_score=None if score is None else _int(score, "review_score", app_id),
        review_score_desc=_text(summary.get("review_score_desc")),
        source=source,
    )


def parse_app_details(app_id: int, payload: Any) -> GameDetails:
    entry = payload.get(str(app_id)) if isinstance(payload, dict) else None
    if not isinstance(entry, dict):
        raise TransformError(f"app {app_id}: appdetails response has no entry for this app")
    if entry.get("success") is not True:
        raise TransformError(
            f"app {app_id}: appdetails returned success=false (delisted, region-locked or wrong app ID)"
        )
    data = entry.get("data")
    if not isinstance(data, dict) or not _text(data.get("name")):
        raise TransformError(f"app {app_id}: appdetails has no data or name")

    is_free = bool(data.get("is_free", False))
    overview = data.get("price_overview")
    if isinstance(overview, dict):
        price = Price(
            app_id=app_id,
            currency=_text(overview.get("currency")),
            price_initial=_money(overview.get("initial"), "price_overview.initial", app_id),
            price_final=_money(overview.get("final"), "price_overview.final", app_id),
            discount_percent=_count(overview.get("discount_percent", 0), "discount_percent", app_id),
        )
    elif is_free:
        price = Price(app_id, None, Decimal("0.00"), Decimal("0.00"), 0)
    else:  # not for sale in the US store right now
        price = Price(app_id, None, None, None, 0)

    release = data.get("release_date") if isinstance(data.get("release_date"), dict) else {}
    genres = [g.get("description") for g in data.get("genres") or [] if isinstance(g, dict)]
    return GameDetails(
        app_id=app_id,
        steam_name=_text(data["name"]),
        developers=_join(data.get("developers")),
        publishers=_join(data.get("publishers")),
        release_date=parse_steam_date(release.get("date")),
        coming_soon=bool(release.get("coming_soon", False)),
        genres=_join(genres),
        is_free=is_free,
        price=price,
    )


def parse_review_histogram(app_id: int, payload: Any, today: date) -> list[ReviewPeriod]:
    """Lifetime review history. Steam doesn't document this endpoint, so check everything."""
    if not isinstance(payload, dict) or payload.get("success") not in (1, True):
        raise TransformError(f"app {app_id}: review histogram returned no success flag")
    results = payload.get("results")
    if not isinstance(results, dict):
        raise TransformError(f"app {app_id}: review histogram has no results object")
    rollup_type = results.get("rollup_type") or "month"
    if rollup_type not in ("day", "week", "month"):
        raise TransformError(f"app {app_id}: unexpected histogram rollup_type={rollup_type!r}")

    periods: dict[tuple[str, date], ReviewPeriod] = {}  # keyed to drop duplicate dates
    for kind, granularity, rows in (
        ("rollup", rollup_type, results.get("rollups") or []),
        ("recent", "day", results.get("recent") or []),
    ):
        for row in rows:
            period = _period(app_id, row, kind, granularity, today)
            periods[(kind, period.period_start)] = period
    if not any(p.kind == "rollup" for p in periods.values()):
        raise TransformError(f"app {app_id}: review histogram contains no rollups")
    return sorted(periods.values(), key=lambda p: (p.kind, p.period_start))


def _period(app_id: int, row: Any, kind: str, granularity: str, today: date) -> ReviewPeriod:
    if not isinstance(row, dict):
        raise TransformError(f"app {app_id}: histogram row isn't an object: {row!r}")
    stamp = _int(row.get("date"), "histogram date", app_id)
    day = datetime.fromtimestamp(stamp, tz=timezone.utc).date()
    if not STEAM_LAUNCH <= day <= today + timedelta(days=1):
        raise TransformError(f"app {app_id}: histogram date {day} is out of range")
    return ReviewPeriod(
        app_id=app_id,
        kind=kind,
        granularity=granularity,
        period_start=day,
        positive=_count(row.get("recommendations_up"), "recommendations_up", app_id),
        negative=_count(row.get("recommendations_down"), "recommendations_down", app_id),
    )
