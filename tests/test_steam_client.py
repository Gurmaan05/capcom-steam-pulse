"""SteamClient behaviour without touching the network."""

import inspect
import json

import pytest
import requests

from steampulse import steam
from steampulse.steam import SteamClient, SteamError


class FakeResponse:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self._body = body
        self._text = text

    def json(self):
        if self._text is not None:
            raise ValueError("not JSON")
        return self._body


class FakeSession:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error
        self.requests = []

    def get(self, url, params=None, timeout=None):
        self.requests.append((url, params))
        if self.error:
            raise self.error
        return self.response


def client_with(session):
    client = SteamClient(pause_seconds=0)
    client.session = session
    return client


def test_review_summary_sends_documented_enum_values():
    session = FakeSession(FakeResponse(body={"response": {}}))
    client_with(session).review_summary(2246340)
    url, params = session.requests[0]
    assert url == steam.REVIEWS_URL
    query = json.loads(params["input_json"])
    assert query == {
        "appid": 2246340,
        "filter": 0,
        "day_range": 0,
        "review_type": 0,
        "purchase_type": 0,
        "languages": ["all"],
        "num_per_page": 1,
    }


def test_endpoints_and_params():
    session = FakeSession(FakeResponse(body={}))
    client = client_with(session)
    client.current_players(1)
    client.app_details(2)
    client.review_histogram(3)
    client.review_summary_legacy(4)
    assert session.requests == [
        (steam.PLAYERS_URL, {"appid": 1}),
        (steam.APPDETAILS_URL, {"appids": 2, "cc": "us", "l": "english"}),
        ("https://store.steampowered.com/appreviewhistogram/3", {"l": "english"}),
        ("https://store.steampowered.com/appreviews/4",
         {"json": 1, "language": "all", "purchase_type": "steam", "review_type": "all", "num_per_page": 0}),
    ]


@pytest.mark.parametrize(
    "session, message",
    [
        (FakeSession(FakeResponse(status=500)), "HTTP 500"),
        (FakeSession(FakeResponse(text="<html>")), "isn't JSON"),
        (FakeSession(error=requests.ConnectionError("boom")), "failed"),
    ],
)
def test_failures_become_steam_errors(session, message):
    with pytest.raises(SteamError, match=message):
        client_with(session).current_players(1)


def test_real_client_builds_with_retries():
    client = SteamClient()
    adapter = client.session.get_adapter("https://api.steampowered.com")
    assert adapter.max_retries.total == 3
    assert 429 in adapter.max_retries.status_forcelist


def test_gspread_has_the_methods_we_call():
    """Contract check against the installed gspread, so an API change fails here, not in production."""
    gspread = pytest.importorskip("gspread")
    update = inspect.signature(gspread.worksheet.Worksheet.update).parameters
    assert {"values", "range_name", "raw"} <= set(update)
    assert {"rows", "cols"} <= set(inspect.signature(gspread.worksheet.Worksheet.resize).parameters)
    assert {"title", "rows", "cols"} <= set(inspect.signature(gspread.Spreadsheet.add_worksheet).parameters)
    assert hasattr(gspread.Spreadsheet, "worksheets")
    assert hasattr(gspread.Worksheet, "clear")
    assert hasattr(gspread.Client, "open_by_key")
    assert callable(gspread.service_account_from_dict)
