import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from steampulse.config import load_project
from steampulse.transform import (
    TransformError,
    parse_app_details,
    parse_player_count,
    parse_review_histogram,
    parse_review_summary,
    parse_steam_date,
)

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = date(2026, 12, 14)


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


# --- player counts ------------------------------------------------------------------------


def test_player_count():
    assert parse_player_count(2246340, load("players_ok.json")).player_count == 41235


def test_player_count_unknown_app_is_rejected():
    with pytest.raises(TransformError, match="result=42"):
        parse_player_count(1, load("players_unknown_app.json"))


@pytest.mark.parametrize("payload", [None, {}, {"response": []}, {"response": {"result": 1, "player_count": -5}}])
def test_player_count_bad_shapes(payload):
    with pytest.raises(TransformError):
        parse_player_count(1, payload)


# --- review totals ------------------------------------------------------------------------


def test_review_summary_from_current_api():
    summary = parse_review_summary(2246340, load("reviews_getappreviews.json"), source="GetAppReviews")
    assert (summary.total_positive, summary.total_negative, summary.total_reviews) == (152340, 21455, 173795)
    assert summary.review_score == 8
    assert summary.review_score_desc == "Very Positive"
    assert summary.source == "GetAppReviews"


def test_review_summary_from_legacy_endpoint():
    summary = parse_review_summary(420, load("reviews_legacy.json"), source="appreviews_legacy")
    assert summary.total_reviews == 16732
    assert summary.review_score_desc == "Overwhelmingly Positive"


def test_review_summary_accepts_numeric_strings():
    payload = {"query_summary": {"total_positive": "10", "total_negative": "2", "total_reviews": "12"}}
    assert parse_review_summary(1, payload, source="x").total_reviews == 12


@pytest.mark.parametrize(
    "payload",
    [
        {"success": 2, "query_summary": {"total_positive": 1, "total_negative": 1, "total_reviews": 2}},
        {"response": {"reviews": []}},  # no query_summary (e.g. not the first page)
        {"query_summary": {"total_positive": 1.5, "total_negative": 0, "total_reviews": 1}},
        {"query_summary": {"total_positive": None, "total_negative": 0, "total_reviews": 1}},
    ],
)
def test_review_summary_bad_shapes(payload):
    with pytest.raises(TransformError):
        parse_review_summary(1, payload, source="x")


# --- app details and prices -----------------------------------------------------------------


def test_app_details_on_sale_converts_cents_to_dollars():
    details = parse_app_details(2050650, load("appdetails_on_sale.json"))
    assert details.steam_name == "Resident Evil 4"
    assert details.publishers == "CAPCOM Co., Ltd."
    assert details.release_date == date(2023, 3, 23)
    assert details.genres == "Action, Adventure"
    assert details.price.price_initial == Decimal("39.99")
    assert details.price.price_final == Decimal("15.99")
    assert details.price.discount_percent == 60
    assert details.price.currency == "USD"


def test_app_details_free_game():
    details = parse_app_details(570, load("appdetails_free.json"))
    assert details.is_free
    assert details.price.price_final == Decimal("0.00")
    assert details.release_date == date(2013, 7, 9)


def test_app_details_failed_lookup():
    with pytest.raises(TransformError, match="success=false"):
        parse_app_details(999999, load("appdetails_failed.json"))


def test_app_details_wrong_app_key():
    with pytest.raises(TransformError, match="no entry"):
        parse_app_details(1, load("appdetails_on_sale.json"))


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Mar 23, 2023", date(2023, 3, 23)),
        ("23 Mar, 2023", date(2023, 3, 23)),
        ("September 3, 2026", date(2026, 9, 3)),
        ("Coming soon", None),
        ("Q2 2027", None),
        ("", None),
        (None, None),
    ],
)
def test_steam_dates(text, expected):
    assert parse_steam_date(text) == expected


# --- review histogram -------------------------------------------------------------------------


def test_histogram_rollups_and_recent_days():
    periods = parse_review_histogram(582010, load("histogram_monthly.json"), today=TODAY)
    rollups = [p for p in periods if p.kind == "rollup"]
    recent = [p for p in periods if p.kind == "recent"]
    assert [p.period_start for p in rollups] == [date(2023, 3, 1), date(2023, 4, 1), date(2023, 5, 1)]
    assert {p.granularity for p in rollups} == {"month"}
    assert rollups[0].positive == 51234 and rollups[0].negative == 2311
    assert [p.period_start for p in recent] == [date(2026, 12, 10), date(2026, 12, 11)]
    assert {p.granularity for p in recent} == {"day"}


def test_histogram_duplicate_dates_are_collapsed():
    payload = load("histogram_monthly.json")
    payload["results"]["rollups"].append(dict(payload["results"]["rollups"][0], recommendations_up=1))
    rollups = [p for p in parse_review_histogram(1, payload, today=TODAY) if p.kind == "rollup"]
    assert len(rollups) == 3
    assert rollups[0].positive == 1  # the later duplicate wins


def test_histogram_rejects_future_dates():
    payload = load("histogram_monthly.json")
    payload["results"]["rollups"][0]["date"] = 1924992000  # 2031
    with pytest.raises(TransformError, match="out of range"):
        parse_review_histogram(1, payload, today=TODAY)


@pytest.mark.parametrize(
    "payload",
    [
        {"success": 2},
        {"success": 1},
        {"success": 1, "results": {"rollup_type": "year", "rollups": []}},
        {"success": 1, "results": {"rollup_type": "month", "rollups": []}},
    ],
)
def test_histogram_bad_shapes(payload):
    with pytest.raises(TransformError):
        parse_review_histogram(1, payload, today=TODAY)


# --- config ---------------------------------------------------------------------------------------


def test_project_config_is_valid():
    project = load_project()
    ids = [g.app_id for g in project.games]
    assert len(ids) == len(set(ids)) == 14
    assert all(g.name and g.franchise for g in project.games)


def test_duplicate_app_ids_are_rejected(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text(
        '[[games]]\napp_id = 1\nname = "A"\nfranchise = "F"\n'
        '[[games]]\napp_id = 1\nname = "B"\nfranchise = "F"\n'
    )
    with pytest.raises(ValueError, match="Duplicate"):
        load_project(path)


def test_missing_fields_are_rejected(tmp_path):
    path = tmp_path / "project.toml"
    path.write_text('[[games]]\napp_id = 1\nname = "A"\n')
    with pytest.raises(ValueError, match="Bad"):
        load_project(path)
