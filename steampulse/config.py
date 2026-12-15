"""Paths, settings and the list of tracked games."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config" / "project.toml"
SQL_DIR = ROOT / "sql"
EXPORT_DIR = ROOT / "data" / "exports"
REPORT_PATH = ROOT / "reports" / "latest.md"

# Capcom USA is in San Francisco, so hour-of-day analysis uses Pacific time.
LOCAL_TZ = "America/Los_Angeles"


@dataclass(frozen=True)
class Game:
    app_id: int
    name: str
    franchise: str


@dataclass(frozen=True)
class Project:
    games: list[Game]
    dashboard_url: str | None = None


def load_project(path: Path = CONFIG_FILE) -> Project:
    """Read config/project.toml and validate the games list."""
    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    games: list[Game] = []
    for entry in raw.get("games", []):
        try:
            game = Game(
                app_id=int(entry["app_id"]),
                name=str(entry["name"]).strip(),
                franchise=str(entry["franchise"]).strip(),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Bad [[games]] entry in {path.name}: {entry!r}") from exc
        if game.app_id <= 0 or not game.name or not game.franchise:
            raise ValueError(f"Bad [[games]] entry in {path.name}: {entry!r}")
        games.append(game)

    if not games:
        raise ValueError(f"No [[games]] listed in {path.name}")
    ids = [g.app_id for g in games]
    dupes = sorted({i for i in ids if ids.count(i) > 1})
    if dupes:
        raise ValueError(f"Duplicate app_id in {path.name}: {dupes}")

    settings = raw.get("project", {})
    url = str(settings.get("dashboard_url", "")).strip() or None
    return Project(games=games, dashboard_url=url)


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Tiny .env reader for local runs. Never overrides variables that are already set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value and key not in os.environ:
            os.environ[key] = value


def env(name: str) -> str | None:
    """Return an environment variable, treating blank values as unset."""
    value = os.environ.get(name, "").strip()
    return value or None


def database_url() -> str:
    url = env("DATABASE_URL")
    if not url:
        raise SystemExit(
            "DATABASE_URL is not set. For local runs, copy .env.example to .env; "
            "for GitHub Actions, add it as a repository secret (see README)."
        )
    return url
