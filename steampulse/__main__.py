"""Command line entry point: python -m steampulse <command>."""

from __future__ import annotations

import argparse
import logging
import os
import sys

from . import config, jobs
from .db import connect, migrate
from .steam import SteamClient


def _step_summary(title: str, result: jobs.RunResult) -> None:
    """Show a short summary on the GitHub Actions run page."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        f"### {title}: {result.status}",
        "",
        f"- Calls OK: {result.calls_ok}, failed: {result.calls_failed}",
        f"- Data quality: {result.failures} failure(s), {result.warnings} warning(s)",
    ]
    lines += [f"- Exported `{name}`: {rows:,} rows" for name, rows in result.exports.items()]
    for issue in result.issues[:15]:
        game = f" (app {issue.app_id})" if issue.app_id else ""
        lines.append(f"- **{issue.severity}** `{issue.check_name}`{game}: {issue.detail}")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m steampulse", description="Capcom Steam Pulse pipeline")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init-db", help="create or update the tables and views")
    sub.add_parser("collect", help="take one hourly snapshot (GitHub Actions runs this every hour)")
    sub.add_parser("publish", help="run daily checks, export CSVs and write the report")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    config.load_dotenv()
    project = config.load_project()

    with connect(config.database_url()) as conn:
        migrate(conn)
        if args.command == "init-db":
            print("Database is up to date.")
            return 0

        if args.command == "collect":
            result = jobs.collect(conn, SteamClient(), project.games)
            title = "Hourly collect"
        else:
            result = jobs.publish(
                conn,
                export_dir=config.EXPORT_DIR,
                report_path=config.REPORT_PATH,
                dashboard_url=project.dashboard_url,
                sheet_id=config.env("GOOGLE_SHEET_ID"),
                sheets_credentials=config.env("GOOGLE_SERVICE_ACCOUNT_JSON"),
            )
            title = "Daily publish"

    print(
        f"{args.command}: {result.status} (run {result.run_id}) - {result.calls_ok} calls OK, "
        f"{result.calls_failed} failed, {result.failures} DQ failure(s), {result.warnings} warning(s)"
    )
    _step_summary(title, result)
    # Exit non-zero only when nothing worked, so GitHub flags the run and emails you.
    return 1 if result.status == "failed" else 0


if __name__ == "__main__":
    sys.exit(main())
