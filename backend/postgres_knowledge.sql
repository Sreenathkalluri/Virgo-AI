-- Apply in pgAdmin Query Tool. The PostgreSQL server must provide pgvector.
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
