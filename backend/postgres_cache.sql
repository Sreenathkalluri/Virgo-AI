-- Apply in pgAdmin Query Tool against the application database.
CREATE UNLOGGED TABLE IF NOT EXISTS pms_cache_entries (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name text NOT NULL UNIQUE,
    value text,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS pms_cache_expiry_idx ON pms_cache_entries (expires_at);
CREATE UNLOGGED TABLE IF NOT EXISTS pms_cache_items (
    entry_id bigint NOT NULL REFERENCES pms_cache_entries(id) ON DELETE CASCADE,
    field text COLLATE "C" NOT NULL,
    value text,
    score double precision,
    PRIMARY KEY (entry_id, field)
);
CREATE INDEX IF NOT EXISTS pms_cache_queue_idx ON pms_cache_items (entry_id, score, field)
    WHERE score IS NOT NULL;

-- Logged aggregate history survives expiration and cache rebuilds.
CREATE TABLE IF NOT EXISTS pms_daily_metrics (
    property_scope text NOT NULL,
    report_date date NOT NULL,
    metric text NOT NULL,
    payload jsonb NOT NULL,
    captured_at timestamptz NOT NULL,
    PRIMARY KEY (property_scope, report_date, metric)
);
CREATE INDEX IF NOT EXISTS pms_daily_metrics_date_idx ON pms_daily_metrics (report_date);
REVOKE ALL ON pms_daily_metrics FROM PUBLIC;
