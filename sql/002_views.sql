-- Analytics layer. The CSV exports, Tableau and the daily report read these views,
-- never the raw tables, so metric definitions live in one place.
--
-- Every timestamp a view returns is converted explicitly (AT TIME ZONE), so the
-- output doesn't depend on the database session's time zone setting.
-- This file is re-applied whenever it changes (see steampulse/db.py).

DROP VIEW IF EXISTS v_game_summary CASCADE;
DROP VIEW IF EXISTS v_daily_game_metrics CASCADE;
DROP VIEW IF EXISTS v_hourly_players CASCADE;
DROP VIEW IF EXISTS v_review_history CASCADE;


-- One row per game per hour, with Pacific-time fields for "when do people play"
-- analysis and the price in effect during that hour (NULL if the price fetch failed).
CREATE VIEW v_hourly_players AS
SELECT
    g.app_id,
    g.name                                                     AS game,
    g.franchise,
    p.snapshot_hour AT TIME ZONE 'UTC'                         AS snapshot_hour_utc,
    p.snapshot_hour AT TIME ZONE 'America/Los_Angeles'         AS snapshot_hour_pt,
    (p.snapshot_hour AT TIME ZONE 'America/Los_Angeles')::date AS date_pt,
    EXTRACT(HOUR FROM p.snapshot_hour AT TIME ZONE 'America/Los_Angeles')::int   AS hour_pt,
    TO_CHAR(p.snapshot_hour AT TIME ZONE 'America/Los_Angeles', 'Dy')           AS weekday_pt,
    EXTRACT(ISODOW FROM p.snapshot_hour AT TIME ZONE 'America/Los_Angeles')::int AS weekday_num_pt,
    p.player_count,
    pr.price_final,
    pr.discount_percent
FROM player_snapshots p
JOIN games g
    ON g.app_id = p.app_id AND g.is_tracked
LEFT JOIN price_snapshots pr
    ON pr.app_id = p.app_id AND pr.snapshot_hour = p.snapshot_hour;


-- One row per game per Pacific-time day: player activity, new reviews and pricing.
CREATE VIEW v_daily_game_metrics AS
WITH players AS (
    SELECT
        app_id,
        (snapshot_hour AT TIME ZONE 'America/Los_Angeles')::date AS date_pt,
        ROUND(AVG(player_count))::int AS avg_players,
        MAX(player_count)             AS peak_players,
        MIN(player_count)             AS low_players,
        COUNT(*)::int                 AS hours_captured
    FROM player_snapshots
    GROUP BY 1, 2
),
end_of_day_reviews AS (
    -- the last review snapshot taken on each day
    SELECT DISTINCT ON (app_id, date_pt)
        app_id, date_pt, total_positive, total_negative, total_reviews
    FROM (
        SELECT r.*, (r.snapshot_hour AT TIME ZONE 'America/Los_Angeles')::date AS date_pt
        FROM review_snapshots r
    ) AS r
    ORDER BY app_id, date_pt, snapshot_hour DESC
),
reviews AS (
    -- day-over-day change in the lifetime totals = reviews posted that day
    SELECT
        app_id,
        date_pt,
        total_reviews,
        ROUND(100.0 * total_positive / NULLIF(total_reviews, 0), 1) AS pct_positive_all_time,
        total_reviews  - LAG(total_reviews)  OVER w AS new_reviews,
        total_positive - LAG(total_positive) OVER w AS new_positive,
        total_negative - LAG(total_negative) OVER w AS new_negative
    FROM end_of_day_reviews
    WINDOW w AS (PARTITION BY app_id ORDER BY date_pt)
),
prices AS (
    SELECT
        app_id,
        (snapshot_hour AT TIME ZONE 'America/Los_Angeles')::date AS date_pt,
        MAX(discount_percent) AS max_discount_percent,
        MIN(price_final)      AS lowest_price
    FROM price_snapshots
    GROUP BY 1, 2
)
SELECT
    g.app_id,
    g.name AS game,
    g.franchise,
    p.date_pt,
    p.avg_players,
    p.peak_players,
    p.low_players,
    p.hours_captured,
    ROUND(AVG(p.avg_players) OVER (
        PARTITION BY p.app_id
        ORDER BY p.date_pt
        RANGE BETWEEN INTERVAL '6 days' PRECEDING AND CURRENT ROW
    ))::int AS avg_players_7d_rolling,
    r.total_reviews,
    r.pct_positive_all_time,
    r.new_reviews,
    r.new_positive,
    r.new_negative,
    CASE
        WHEN r.new_positive >= 0 AND r.new_negative >= 0 AND r.new_positive + r.new_negative > 0
        THEN ROUND(100.0 * r.new_positive / (r.new_positive + r.new_negative), 1)
    END AS pct_positive_new_reviews,
    pr.max_discount_percent,
    pr.lowest_price,
    (COALESCE(pr.max_discount_percent, 0) > 0)::int AS on_sale_flag
FROM players p
JOIN games g
    ON g.app_id = p.app_id AND g.is_tracked
LEFT JOIN reviews r
    ON r.app_id = p.app_id AND r.date_pt = p.date_pt
LEFT JOIN prices pr
    ON pr.app_id = p.app_id AND pr.date_pt = p.date_pt;


-- One row per game: where it stands right now.
CREATE VIEW v_game_summary AS
WITH latest_players AS (
    SELECT DISTINCT ON (app_id) app_id, snapshot_hour, player_count
    FROM player_snapshots
    ORDER BY app_id, snapshot_hour DESC
),
player_windows AS (
    SELECT
        app_id,
        MAX(player_count) FILTER (WHERE snapshot_hour > now() - INTERVAL '24 hours') AS peak_24h,
        ROUND(AVG(player_count) FILTER (
            WHERE snapshot_hour > now() - INTERVAL '7 days'))::int AS avg_7d,
        ROUND(AVG(player_count) FILTER (
            WHERE snapshot_hour <= now() - INTERVAL '7 days'
              AND snapshot_hour >  now() - INTERVAL '14 days'))::int AS avg_prior_7d,
        MAX(player_count)  AS peak_since_tracking,
        MIN(snapshot_hour) AS tracking_since
    FROM player_snapshots
    GROUP BY app_id
),
latest_reviews AS (
    SELECT DISTINCT ON (app_id) app_id, total_positive, total_reviews, review_score_desc
    FROM review_snapshots
    ORDER BY app_id, snapshot_hour DESC
),
last_30_days AS (
    SELECT app_id, SUM(positive) AS positive, SUM(negative) AS negative
    FROM review_history
    WHERE kind = 'recent'
      AND period_start > (now() AT TIME ZONE 'UTC')::date - 30
    GROUP BY app_id
),
latest_price AS (
    SELECT DISTINCT ON (app_id) app_id, currency, price_initial, price_final, discount_percent
    FROM price_snapshots
    ORDER BY app_id, snapshot_hour DESC
)
SELECT
    g.app_id,
    g.name AS game,
    g.franchise,
    g.release_date,
    lp.player_count                                       AS players_now,
    lp.snapshot_hour AT TIME ZONE 'America/Los_Angeles'   AS players_as_of_pt,
    pw.peak_24h,
    pw.avg_7d,
    pw.avg_prior_7d,
    ROUND(100.0 * (pw.avg_7d - pw.avg_prior_7d) / NULLIF(pw.avg_prior_7d, 0), 1) AS avg_7d_change_pct,
    pw.peak_since_tracking,
    pw.tracking_since AT TIME ZONE 'America/Los_Angeles'  AS tracking_since_pt,
    lr.total_reviews,
    ROUND(100.0 * lr.total_positive / NULLIF(lr.total_reviews, 0), 1) AS pct_positive_all_time,
    lr.review_score_desc,
    l30.positive + l30.negative                           AS reviews_last_30d,
    ROUND(100.0 * l30.positive / NULLIF(l30.positive + l30.negative, 0), 1) AS pct_positive_last_30d,
    lpr.currency,
    lpr.price_initial,
    lpr.price_final,
    lpr.discount_percent
FROM games g
LEFT JOIN latest_players lp  ON lp.app_id  = g.app_id
LEFT JOIN player_windows pw  ON pw.app_id  = g.app_id
LEFT JOIN latest_reviews lr  ON lr.app_id  = g.app_id
LEFT JOIN last_30_days   l30 ON l30.app_id = g.app_id
LEFT JOIN latest_price   lpr ON lpr.app_id = g.app_id
WHERE g.is_tracked;


-- Monthly review history for every game, whatever granularity Steam returned
-- (newer games come back weekly, older ones monthly). A week is counted in the
-- month it starts in. months_since_release lines launches up for comparison.
CREATE VIEW v_review_history AS
WITH monthly AS (
    SELECT
        app_id,
        date_trunc('month', period_start)::date AS month,
        SUM(positive) AS positive,
        SUM(negative) AS negative
    FROM review_history
    WHERE kind = 'rollup'
    GROUP BY 1, 2
)
SELECT
    g.app_id,
    g.name AS game,
    g.franchise,
    m.month,
    m.positive,
    m.negative,
    m.positive + m.negative AS reviews,
    ROUND(100.0 * m.positive / NULLIF(m.positive + m.negative, 0), 1) AS pct_positive,
    SUM(m.positive + m.negative) OVER (PARTITION BY m.app_id ORDER BY m.month) AS cumulative_reviews,
    CASE WHEN g.release_date IS NOT NULL THEN
        (EXTRACT(YEAR FROM m.month)::int - EXTRACT(YEAR FROM g.release_date)::int) * 12
        + EXTRACT(MONTH FROM m.month)::int - EXTRACT(MONTH FROM g.release_date)::int
    END AS months_since_release
FROM monthly m
JOIN games g
    ON g.app_id = m.app_id AND g.is_tracked;
