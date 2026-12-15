# Exports

The daily Publish workflow writes these files from the SQL views in `sql/002_views.sql`
and commits them here. They're the data source for the Tableau Public dashboard.

| File | One row per | Use it for |
|---|---|---|
| `game_summary.csv` | game | scorecard: players now, 7-day trend, review sentiment, current price |
| `daily_game_metrics.csv` | game per Pacific-time day | daily trends, new reviews, sale days vs player counts |
| `hourly_players.csv` | game per hour | player trend lines and the hour-of-day heatmap |
| `review_history.csv` | game per month | review sentiment over each game's lifetime and launch curves |

Times ending in `_pt` are Pacific time, and `_utc` columns are UTC. Prices are from the US Steam store.
