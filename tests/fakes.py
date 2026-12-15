"""Test doubles. Response shapes mirror Steam's real responses; every number is made up."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from steampulse.steam import SteamError


def _stamp(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp())


class FakeSteamClient:
    def __init__(self) -> None:
        self.players: dict[int, int] = {}  # app_id -> concurrent players (default 1,000)
        self.reviews: dict[int, tuple[int, int]] = {}  # app_id -> (positive, negative)
        self.prices: dict[int, tuple[int, int, int]] = {}  # app_id -> (initial cents, final cents, discount %)
        self.publishers: dict[int, str] = {}
        self.rollup_type = "month"
        today = datetime.now(timezone.utc).date()
        self.recent_days = [today - timedelta(days=2), today - timedelta(days=1)]
        self.failures: set[tuple[str, int | None]] = set()  # (method, app_id); app_id None = every app
        self.calls: list[tuple[str, int]] = []

    def _call(self, method: str, app_id: int) -> None:
        self.calls.append((method, app_id))
        if (method, app_id) in self.failures or (method, None) in self.failures:
            raise SteamError(f"simulated {method} outage")

    def count_calls(self, method: str) -> int:
        return sum(1 for m, _ in self.calls if m == method)

    def current_players(self, app_id: int) -> dict:
        self._call("players", app_id)
        return {"response": {"player_count": self.players.get(app_id, 1000), "result": 1}}

    def _summary(self, app_id: int) -> dict:
        positive, negative = self.reviews.get(app_id, (9000, 1000))
        return {
            "review_score": 8,
            "review_score_desc": "Very Positive",
            "total_positive": positive,
            "total_negative": negative,
            "total_reviews": positive + negative,
        }

    def review_summary(self, app_id: int) -> dict:
        self._call("reviews", app_id)
        summary = {"num_reviews": 1, **self._summary(app_id)}
        return {"response": {"query_summary": summary, "reviews": [], "cursor": "AoJ4",
                             "total_matching": summary["total_reviews"]}}

    def review_summary_legacy(self, app_id: int) -> dict:
        self._call("reviews_legacy", app_id)
        return {"success": 1, "query_summary": {"num_reviews": 0, **self._summary(app_id)},
                "reviews": [], "cursor": "*"}

    def app_details(self, app_id: int) -> dict:
        self._call("details", app_id)
        initial, final, discount = self.prices.get(app_id, (5999, 5999, 0))
        return {
            str(app_id): {
                "success": True,
                "data": {
                    "type": "game",
                    "name": f"Game {app_id}",
                    "steam_appid": app_id,
                    "is_free": False,
                    "developers": ["CAPCOM Co., Ltd."],
                    "publishers": [self.publishers.get(app_id, "CAPCOM Co., Ltd.")],
                    "price_overview": {"currency": "USD", "initial": initial, "final": final,
                                       "discount_percent": discount},
                    "release_date": {"coming_soon": False, "date": "Mar 24, 2023"},
                    "genres": [{"id": "1", "description": "Action"}],
                },
            }
        }

    def review_histogram(self, app_id: int) -> dict:
        self._call("histogram", app_id)
        if self.rollup_type == "week":
            starts = [date(2023, 3, 20), date(2023, 3, 27), date(2023, 4, 3)]
        else:
            starts = [date(2023, 3, 1), date(2023, 4, 1), date(2023, 5, 1)]
        rollups = [{"date": _stamp(d), "recommendations_up": 900 - 100 * i, "recommendations_down": 100}
                   for i, d in enumerate(starts)]
        recent = [{"date": _stamp(d), "recommendations_up": 50, "recommendations_down": 5}
                  for d in self.recent_days]
        return {"success": 1, "results": {"rollup_type": self.rollup_type, "rollups": rollups,
                                          "recent": recent, "weeks": []}}


class FakeWorksheet:
    def __init__(self, title: str, rows: int, cols: int) -> None:
        self.title, self.rows, self.cols = title, rows, cols
        self.cleared = 0
        self.updates: list[tuple[str, list, bool]] = []

    def clear(self) -> None:
        self.cleared += 1

    def resize(self, rows: int, cols: int) -> None:
        self.rows, self.cols = rows, cols

    def update(self, values: list, range_name: str, raw: bool) -> None:
        self.updates.append((range_name, values, raw))


class FakeSpreadsheet:
    def __init__(self) -> None:
        self.tabs = {"Sheet1": FakeWorksheet("Sheet1", 1000, 26)}

    def worksheets(self) -> list[FakeWorksheet]:
        return list(self.tabs.values())

    def add_worksheet(self, title: str, rows: int, cols: int) -> FakeWorksheet:
        self.tabs[title] = FakeWorksheet(title, rows, cols)
        return self.tabs[title]


class FakeSheetsClient:
    def __init__(self, fail: bool = False) -> None:
        self.book = FakeSpreadsheet()
        self.fail = fail
        self.opened: list[str] = []

    def open_by_key(self, key: str) -> FakeSpreadsheet:
        self.opened.append(key)
        if self.fail:
            raise PermissionError("The caller does not have permission")
        return self.book
