-- Explicit approval is required; existing accounts are NOT automatically approved.
CREATE TABLE IF NOT EXISTS approved_emails (
    email TEXT PRIMARY KEY,
    is_approved BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (email = lower(trim(email)))
);
