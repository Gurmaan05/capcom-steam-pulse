# Capcom Steam Pulse

An automated data pipeline that tracks 14 Capcom games on Steam. Every hour it pulls player counts,
review totals and prices from Steam's APIs. It checks the data for problems, loads it into PostgreSQL
and models it with SQL views for a Tableau Public dashboard and an auto-generated daily report.

**Live dashboard:** [Capcom on Steam on Tableau Public](https://public.tableau.com/app/profile/gurmaan.singh/viz/CapcomonSteamPlayerReviewPulse/CapcomonSteam) · **Latest report:** [reports/latest.md](reports/latest.md)

![Dashboard](docs/dashboard.png)

## Questions it answers

- **Who's playing right now?** Concurrent players for each title, 24-hour peaks and week-over-week trends.
- **When do people play?** An hour-of-day × weekday heatmap in Pacific time.
- **Do sales move the needle?** Daily discounts lined up against player counts.
- **How is sentiment trending?** Positive vs negative reviews over each game's lifetime, plus the last 30 days.
- **How do launches compare?** Review volume by months since release, across franchises.

## How it works

```mermaid
flowchart LR
    A["Steam Web API<br/>players, review totals"] --> C
    B["Steam store endpoints<br/>prices, review history"] --> C
    C["Python ETL<br/>GitHub Actions, hourly"] -->|"validated, idempotent upserts"| D[("PostgreSQL<br/>Neon")]
    D --> E["SQL views<br/>one place for metric logic"]
    E -->|daily| F["CSV exports + report<br/>committed to this repo"]
    E -.->|"optional, daily"| G["Google Sheets"]
    F --> H["Tableau Public dashboard"]
    G -.-> H
```

1. **Extract** (`steampulse/steam.py`): an HTTP client with retries, backoff and a pause between calls.
2. **Transform** (`steampulse/transform.py`): validates every response and converts it into typed records.
   A bad response raises an error that names the game and the field.
3. **Load** (`steampulse/db.py`): upserts keyed on `(app_id, snapshot_hour)`, so re-runs never create duplicates.
4. **Data quality** (`steampulse/quality.py`): checks run after every load and record problems in `dq_issues`.
5. **Model** (`sql/002_views.sql`): views define every metric (daily rollups, 7-day rolling averages,
   week-over-week change, review deltas and launch alignment) for the exports, report and dashboard.
6. **Publish** (`steampulse/publish.py`): a daily job writes CSV exports with Postgres `COPY`, generates
   [the report](reports/latest.md) and can sync to Google Sheets.

### Data sources

| Data | Endpoint | Type | Frequency |
|---|---|---|---|
| Concurrent players | `ISteamUserStats/GetNumberOfCurrentPlayers` | Official Steam Web API | Hourly |
| Lifetime review totals | `IUserReviewsService/GetAppReviews` (falls back to the deprecated `/appreviews`) | Official Steam Web API | Hourly |
| Price, discount, release date, publisher | Store `api/appdetails` (US store) | Public store endpoint | Hourly |
| Review history (monthly/weekly, plus daily for 30 days) | Store `appreviewhistogram` | Public store endpoint | Daily |

**Metric definitions**
- *Players* means concurrent players at the moment of each hourly snapshot. It is not unique players, daily active users or sales.
- *Review totals* count Steam purchasers in all languages and exclude off-topic "review bomb" activity, the basis
  Steam uses for the score on store pages.
- *Prices* come from the US store, in USD. Snapshots are stored in UTC, and hour-of-day analysis uses Pacific time.

### Data model

| Object | Grain | Notes |
|---|---|---|
| `games` | game | Name and franchise from `config/project.toml`, metadata from Steam |
| `player_snapshots`, `review_snapshots`, `price_snapshots` | game × hour | One table per source, so one failing API never blocks the others |
| `review_history` | game × period | Lifetime rollups are replaced on each refresh. Recent daily rows accumulate |
| `pipeline_runs`, `dq_issues` | run, issue | Run status, call counts and every data quality problem |
| `v_hourly_players`, `v_daily_game_metrics`, `v_game_summary`, `v_review_history` | see `data/exports/README.md` | The analytics layer that everything downstream reads |

### Data quality checks

| Check | Severity | Catches |
|---|---|---|
| `extract_players` / `_reviews` / `_details` / `_review_history` | fail / warn | A Steam call failed or returned an unexpected shape |
| `publisher_is_capcom` | fail | A wrong app ID in the config |
| `price_sanity` | fail | A final price above the list price, or a discount outside 0–100% |
| `review_totals_add_up` | warn | Positive + negative ≠ total |
| `review_totals_dropped` | warn | Lifetime reviews fell more than 5% between snapshots |
| `review_endpoint_fallback` | warn | The current review API failed, so the deprecated endpoint was used |
| `player_count_anomaly` | warn | A count above 5× or below 0.2× the trailing 7-day median |
| `stale_data` | fail | No snapshot for 3+ hours |
| `hourly_coverage` | warn | Fewer than 20 of the last 24 hourly snapshots |

Problems are recorded instead of stopping the run, so one bad response never costs a whole hour of data.
A run where every call fails exits with an error, so GitHub sends a failure email.

## Setup (about 20 minutes)

1. **Create the GitHub repo.** Make a new **public** repository and push this folder:
   ```bash
   git init && git add . && git commit -m "Initial commit"
   git branch -M main
   git remote add origin https://github.com/<your-username>/capcom-steam-pulse.git
   git push -u origin main
   ```
   Standard GitHub Actions runners are free for public repositories. Private repositories use your
   plan's included minutes.
2. **Create a free Postgres database** at [neon.com](https://neon.com). Create a project, open **Connect**
   and copy the connection string (`postgresql://...neon.tech/neondb?sslmode=require`).
3. **Add it as a secret.** In the repo, go to **Settings → Secrets and variables → Actions → New repository secret**.
   Use the name `DATABASE_URL` and paste the connection string as the value.
4. **Take the first snapshot.** Open **Actions → Collect (hourly) → Run workflow**. The first run creates the
   tables, backfills each game's review history and records the first hourly snapshot. The run page shows a
   summary. After that it runs every hour on its own.
5. **Publish.** Run **Actions → Publish (daily)** once by hand. It commits the CSVs to `data/exports/` and the
   report to `reports/latest.md`, then runs every night.
6. **Build the dashboard** with [docs/tableau_guide.md](docs/tableau_guide.md). Then paste its link into
   `config/project.toml` (`dashboard_url`) and at the top of this README.

**If the schedule stops:** GitHub pauses scheduled workflows in public repos after 60 days without
repository activity. Re-enable them from the Actions tab if that happens.

## Local development

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
docker compose up -d          # local Postgres, plus a steampulse_test database for the tests
cp .env.example .env
python -m steampulse init-db  # create tables and views
python -m steampulse collect  # one real snapshot (about a minute)
python -m steampulse publish  # exports + report
pytest                        # unit tests plus end-to-end tests against Postgres
```

To track different games, edit `config/project.toml`. The app ID is the number in a game's Steam store URL.

## Design decisions

- **Idempotent loads.** Each fact table is keyed on game × hour, so a retried or duplicated run updates rows
  instead of duplicating them.
- **Independent sources.** Each Steam call can fail without affecting the others. Failures go to `dq_issues`,
  and the rest of the hour still loads in a single transaction.
- **Full refresh where it fits.** Steam returns a game's whole review history each time and may re-bucket it
  from weekly to monthly, so those rollups are replaced, while hourly snapshots and recent daily counts accumulate.
- **Metrics live in SQL views.** The report, CSV exports and dashboard all read the same definitions.
- **Built for API changes.** Steam deprecated `/appreviews` in favor of `IUserReviewsService/GetAppReviews`.
  The pipeline uses the new API, falls back automatically and flags the fallback in the data quality log.
- **Tested end to end.** Transform tests use recorded response shapes. Integration tests run the real jobs
  against Postgres with a fake Steam client, covering idempotency, fallbacks, partial outages, history
  refreshes and every data quality check. CI runs them against a Postgres service container.

## Limitations

- Steam only: no console data. Concurrent players aren't sales or unique players.
- Steam has no official historical player-count API, so player history starts on your first run.
  Review history goes back to each game's launch.
- `appdetails` and `appreviewhistogram` are public but undocumented, so Steam could change them. The
  transform layer validates every response, and the data quality log shows any breakage.
- GitHub can delay or skip scheduled runs, so a few missing hours a day are normal. `hourly_coverage` tracks this.

## Project layout

```
config/project.toml       games to track (+ dashboard link)
steampulse/               the pipeline: steam.py → transform.py → db.py → quality.py → publish.py
  jobs.py                 the hourly collect and daily publish jobs
  __main__.py             CLI: python -m steampulse init-db | collect | publish
sql/                      001_schema.sql (tables), 002_views.sql (analytics layer)
tests/                    unit + end-to-end tests, fake Steam client, sample responses
.github/workflows/        collect (hourly), publish (daily), tests (on push)
data/exports/             CSVs for Tableau (written by the publish job)
reports/latest.md         daily report (written by the publish job)
docs/tableau_guide.md     how to build the dashboard
```

---

Independent portfolio project, not affiliated with or endorsed by Capcom or Valve. Game titles are
trademarks of their respective owners. Data comes from public Steam APIs.
