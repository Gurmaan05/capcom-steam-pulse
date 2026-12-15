"""Extract: a thin HTTP client for the Steam endpoints this project reads.

Each method returns Steam's JSON exactly as received. Checking its shape is
transform.py's job, so if Steam changes a response the failure names the app
and the field instead of crashing somewhere in the loader.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger(__name__)

# Official Steam Web API (documented; these calls need no API key)
PLAYERS_URL = "https://api.steampowered.com/ISteamUserStats/GetNumberOfCurrentPlayers/v1/"
REVIEWS_URL = "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/"

# Public Steam store endpoints (the ones the store pages themselves call)
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
HISTOGRAM_URL = "https://store.steampowered.com/appreviewhistogram/{app_id}"
LEGACY_REVIEWS_URL = "https://store.steampowered.com/appreviews/{app_id}"  # deprecated; fallback only

# Enum values for GetAppReviews (Steamworks docs, IUserReviewsService)
FILTER_HELPFUL = 0
REVIEW_TYPE_ALL = 0  # Steam only returns the score fields when review_type is All
PURCHASE_TYPE_STEAM = 0  # Steam purchasers, the same basis as the score on store pages

USER_AGENT = "capcom-steam-pulse/1.0 (independent analytics project)"


class SteamError(RuntimeError):
    """A request to Steam failed: network error, HTTP error or a non-JSON body."""


class SteamClient:
    def __init__(self, pause_seconds: float = 1.0, timeout: float = 20.0) -> None:
        self.pause_seconds = pause_seconds
        self.timeout = timeout
        retry = Retry(
            total=3,
            backoff_factor=1.5,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
        self.session.mount("https://", HTTPAdapter(max_retries=retry))

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
        except requests.RequestException as exc:
            raise SteamError(f"GET {url} failed: {exc}") from exc
        finally:
            time.sleep(self.pause_seconds)  # stay far below Steam's rate limits
        if resp.status_code != 200:
            raise SteamError(f"GET {url} returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError as exc:
            raise SteamError(f"GET {url} returned a body that isn't JSON") from exc

    def current_players(self, app_id: int) -> Any:
        """Concurrent players right now."""
        return self._get_json(PLAYERS_URL, {"appid": app_id})

    def review_summary(self, app_id: int) -> Any:
        """Lifetime review totals from the current IUserReviewsService API."""
        query = {
            "appid": app_id,
            "filter": FILTER_HELPFUL,
            "day_range": 0,  # 0 = no date window
            "review_type": REVIEW_TYPE_ALL,
            "purchase_type": PURCHASE_TYPE_STEAM,
            "languages": ["all"],
            "num_per_page": 1,  # only query_summary is needed
        }
        return self._get_json(REVIEWS_URL, {"input_json": json.dumps(query)})

    def review_summary_legacy(self, app_id: int) -> Any:
        """Same totals from the deprecated /appreviews endpoint. Used only if the API above fails."""
        params = {
            "json": 1,
            "language": "all",
            "purchase_type": "steam",
            "review_type": "all",
            "num_per_page": 0,
        }
        return self._get_json(LEGACY_REVIEWS_URL.format(app_id=app_id), params)

    def app_details(self, app_id: int) -> Any:
        """Store metadata and the current US price."""
        return self._get_json(APPDETAILS_URL, {"appids": app_id, "cc": "us", "l": "english"})

    def review_histogram(self, app_id: int) -> Any:
        """Positive/negative reviews over the game's lifetime (the chart on its store page)."""
        return self._get_json(HISTOGRAM_URL.format(app_id=app_id), {"l": "english"})
