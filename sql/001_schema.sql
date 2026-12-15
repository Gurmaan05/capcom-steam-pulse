-- Core tables. Every statement is safe to run more than once.
-- To change an existing table later, add a new numbered file (003_...sql) with ALTER TABLE.

-- One row per tracked game. name/franchise come from config/project.toml;
-- the rest is refreshed from Steam's store data on every run.
CREATE TABLE IF NOT EXISTS games (
    app_id             INTEGER PRIMARY KEY,
    name               TEXT    NOT NULL,
    franchise          TEXT    NOT NULL,
    is_tracked         BOOLEAN NOT NULL DEFAULT TRUE,  -- FALSE once removed from the config
    steam_name         TEXT,
    developers         TEXT,
    publishers         TEXT,
    release_date       DATE,
    coming_soon        BOOLEAN,
    genres             TEXT,
    is_free            BOOLEAN,
    details_updated_at TIMESTAMPTZ
);

-- One row per pipeline run, so failures and slow runs are visible over time.
CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id       BIGSERIAL PRIMARY KEY,
    job          TEXT        NOT NULL,                    -- 'collect' or 'publish'
    started_at   TIMESTAMPTZ NOT NULL,
    finished_at  TIMESTAMPTZ,
    status       TEXT        NOT NULL DEFAULT 'running',  -- running | success | partial | failed
    calls_ok     INTEGER     NOT NULL DEFAULT 0,
    calls_failed INTEGER     NOT NULL DEFAULT 0,
    dq_warnings  INTEGER     NOT NULL DEFAULT 0,
    dq_failures  INTEGER     NOT NULL DEFAULT 0
);

-- Fact tables: one row per game per hour. The (app_id, snapshot_hour) key makes
-- loads idempotent: re-running within the same hour updates the row instead of
-- adding a duplicate. Each source gets its own table so one failing API never
-- blocks data from the others.
CREATE TABLE IF NOT EXISTS player_snapshots (
    app_id        INTEGER     NOT NULL REFERENCES games (app_id),
    snapshot_hour TIMESTAMPTZ NOT NULL,  -- captured_at rounded down to the hour
    captured_at   TIMESTAMPTZ NOT NULL,
    player_count  INTEGER     NOT NULL CHECK (player_count >= 0),
    run_id        BIGINT      REFERENCES pipeline_runs (run_id),
    PRIMARY KEY (app_id, snapshot_hour)
);

CREATE TABLE IF NOT EXISTS review_snapshots (
    app_id            INTEGER     NOT NULL REFERENCES games (app_id),
    snapshot_hour     TIMESTAMPTZ NOT NULL,
    captured_at       TIMESTAMPTZ NOT NULL,
    total_positive    INTEGER     NOT NULL CHECK (total_positive >= 0),
    total_negative    INTEGER     NOT NULL CHECK (total_negative >= 0),
    total_reviews     INTEGER     NOT NULL CHECK (total_reviews >= 0),
    review_score      SMALLINT,
    review_score_desc TEXT,
    source            TEXT        NOT NULL,  -- 'GetAppReviews' or 'appreviews_legacy'
    run_id            BIGINT      REFERENCES pipeline_runs (run_id),
    PRIMARY KEY (app_id, snapshot_hour)
);

CREATE TABLE IF NOT EXISTS price_snapshots (
    app_id           INTEGER     NOT NULL REFERENCES games (app_id),
    snapshot_hour    TIMESTAMPTZ NOT NULL,
    captured_at      TIMESTAMPTZ NOT NULL,
    currency         TEXT,
    price_initial    NUMERIC(8, 2),
    price_final      NUMERIC(8, 2),
    discount_percent SMALLINT    NOT NULL DEFAULT 0,
    run_id           BIGINT      REFERENCES pipeline_runs (run_id),
    PRIMARY KEY (app_id, snapshot_hour)
);

-- Review counts over time from Steam's review histogram.
-- 'rollup' rows are the full lifetime history and get replaced on each refresh;
-- 'recent' rows are daily counts that accumulate, building a daily history going forward.
CREATE TABLE IF NOT EXISTS review_history (
    app_id       INTEGER     NOT NULL REFERENCES games (app_id),
    kind         TEXT        NOT NULL CHECK (kind IN ('rollup', 'recent')),
    period_start DATE        NOT NULL,
    granularity  TEXT        NOT NULL CHECK (granularity IN ('day', 'week', 'month')),
    positive     INTEGER     NOT NULL CHECK (positive >= 0),
    negative     INTEGER     NOT NULL CHECK (negative >= 0),
    loaded_at    TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (app_id, kind, period_start)
);

-- Data quality log: only problems are stored (warn or fail).
CREATE TABLE IF NOT EXISTS dq_issues (
    issue_id   BIGSERIAL PRIMARY KEY,
    run_id     BIGINT      NOT NULL REFERENCES pipeline_runs (run_id),
    checked_at TIMESTAMPTZ NOT NULL,
    check_name TEXT        NOT NULL,
    severity   TEXT        NOT NULL CHECK (severity IN ('warn', 'fail')),
    app_id     INTEGER,
    detail     TEXT        NOT NULL
);

CREATE INDEX IF NOT EXISTS dq_issues_checked_at_idx ON dq_issues (checked_at);
CREATE INDEX IF NOT EXISTS player_snapshots_hour_idx ON player_snapshots (snapshot_hour);
