-- Virgo AI application schema for PostgreSQL with pgvector.
BEGIN;

CREATE TABLE IF NOT EXISTS app_users (
    id BIGSERIAL PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS app_sessions (
    token_hash TEXT PRIMARY KEY,
    user_id BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS app_sessions_user_idx ON app_sessions(user_id);

-- Explicit approval is required; existing accounts are NOT automatically approved.
CREATE TABLE IF NOT EXISTS approved_emails (
    email TEXT PRIMARY KEY,
    is_approved BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (email = lower(trim(email)))
);

-- Expiring PMS cache, snapshots, queues, and leases.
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

-- Expiring property-scoped pgvector knowledge.
CREATE EXTENSION IF NOT EXISTS vector;
CREATE UNLOGGED TABLE IF NOT EXISTS hotel_knowledge_corpora (
    scope text PRIMARY KEY,
    expires_at timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS hotel_knowledge_expiry_idx ON hotel_knowledge_corpora (expires_at);
CREATE UNLOGGED TABLE IF NOT EXISTS hotel_knowledge_chunks (
    scope text NOT NULL REFERENCES hotel_knowledge_corpora(scope) ON DELETE CASCADE,
    position integer NOT NULL,
    source text NOT NULL,
    content text NOT NULL,
    embedding vector(1536) NOT NULL,
    PRIMARY KEY (scope, position)
);
CREATE INDEX IF NOT EXISTS hotel_knowledge_embedding_idx
    ON hotel_knowledge_chunks USING hnsw (embedding vector_cosine_ops);

COMMIT;
