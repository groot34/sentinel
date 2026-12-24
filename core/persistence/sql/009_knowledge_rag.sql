-- ============================================================================
-- Migration 009: RAG knowledge foundation — sources and chunks
--                  (Mission 29.1.1 — database foundation only)
--
-- Adds the persistence foundation for retrieval-augmented generation:
--
--   1. pgvector extension (pinned to schema `public` so the type is
--      resolvable regardless of the caller's search_path, and so dropping an
--      isolated test schema can never drop the database-wide extension).
--   2. knowledge_sources — one row per ingested knowledge source (runbook,
--      documentation, GitHub issue/PR/doc). Private per-user ownership via
--      owner_user_id; UNIQUE (owner_user_id, source_type, uri) is the
--      idempotent re-ingestion key.
--   3. knowledge_chunks — chunked, embedded content. The composite foreign
--      key (source_id, owner_user_id) -> knowledge_sources makes it
--      impossible at the database level for a chunk owned by user A to
--      reference a source owned by user B. Deleting a source cascades to
--      its chunks.
--
-- No embedding generation, chunking, ingestion, retrieval or agent
-- integration is introduced here; later phases consume these primitives.
--
-- NOTE: vector dimensionality is fixed at 384 to match the planned
-- BAAI/bge-small-en-v1.5 embedding model. Changing models requires a new
-- migration.
-- ============================================================================

-- 1. pgvector extension ---------------------------------------------------------
-- Pinned to `public` deliberately: the extension is database-global, and an
-- unqualified CREATE EXTENSION inside a restricted search_path would install
-- it into that schema — where DROP SCHEMA ... CASCADE (used by isolated test
-- fixtures) would silently destroy it for every other schema.

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

-- 2. knowledge_sources ----------------------------------------------------------

CREATE TABLE IF NOT EXISTS knowledge_sources (
    source_id      VARCHAR(128) PRIMARY KEY,
    owner_user_id  VARCHAR(128) NOT NULL
                   REFERENCES users (user_id),
    source_type    VARCHAR(32) NOT NULL
                   CHECK (source_type IN
                          ('runbook', 'doc', 'github_issue', 'github_pr', 'github_doc')),
    -- Canonical locator: filesystem path, URL, or GitHub ref. Unique per
    -- (owner, type) so re-ingesting the same source is idempotent.
    uri            TEXT NOT NULL,
    -- SHA-256 hex digest of the normalised source content; unchanged hash
    -- means re-ingestion is a no-op.
    content_hash   CHAR(64) NOT NULL
                   CHECK (content_hash ~ '^[0-9a-f]{64}$'),
    status         VARCHAR(16) NOT NULL DEFAULT 'active'
                   CHECK (status IN ('active', 'stale', 'deleted')),
    metadata       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Composite uniqueness required by the chunk foreign key below: the FK
    -- references (source_id, owner_user_id), so that pair must be unique.
    -- source_id alone is already the primary key, making this constraint
    -- trivially satisfiable while still binding owner to source identity.
    CONSTRAINT uq_knowledge_sources_owner_id UNIQUE (source_id, owner_user_id)
);

COMMENT ON TABLE knowledge_sources IS
    'RAG knowledge sources (runbooks, docs, GitHub content). Private per-user '
    'ownership; content_hash enables idempotent re-ingestion.';

-- Idempotent re-ingestion key: one source per (owner, type, uri).
CREATE UNIQUE INDEX IF NOT EXISTS uq_knowledge_sources_owner_type_uri
    ON knowledge_sources (owner_user_id, source_type, uri);

CREATE INDEX IF NOT EXISTS idx_knowledge_sources_owner
    ON knowledge_sources (owner_user_id);

CREATE INDEX IF NOT EXISTS idx_knowledge_sources_status
    ON knowledge_sources (status);

-- 3. knowledge_chunks -----------------------------------------------------------

CREATE TABLE IF NOT EXISTS knowledge_chunks (
    chunk_id       VARCHAR(128) PRIMARY KEY,
    source_id      VARCHAR(128) NOT NULL,
    -- Denormalised owner copied from the source at insert time. The composite
    -- FK below guarantees it can never diverge from the source's owner.
    owner_user_id  VARCHAR(128) NOT NULL,
    seq            INTEGER NOT NULL CHECK (seq >= 0),
    content        TEXT NOT NULL,
    token_count    INTEGER NOT NULL CHECK (token_count >= 0),
    -- 384 dims matches BAAI/bge-small-en-v1.5. Schema-qualified because the
    -- extension lives in `public` while writers may run under any
    -- search_path (including isolated per-test schemas).
    embedding      public.vector(384) NOT NULL,
    -- English full-text representation for the keyword side of hybrid
    -- retrieval. Generated column: always consistent with content.
    search         tsvector GENERATED ALWAYS AS
                   (to_tsvector('english', content)) STORED,
    metadata       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Ownership-safe reference: the chunk's (source_id, owner_user_id) pair
    -- must exist in knowledge_sources, so a chunk can never point at another
    -- user's source. CASCADE removes chunks when their source is deleted.
    CONSTRAINT fk_knowledge_chunks_source_owner
        FOREIGN KEY (source_id, owner_user_id)
        REFERENCES knowledge_sources (source_id, owner_user_id)
        ON DELETE CASCADE,
    -- Chunk sequence is unique within a source.
    CONSTRAINT uq_knowledge_chunks_source_seq UNIQUE (source_id, seq)
);

COMMENT ON TABLE knowledge_chunks IS
    'Embedded chunks of knowledge_sources. Composite FK enforces that chunk '
    'owner_user_id always equals the owning source''s owner_user_id.';

CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_owner
    ON knowledge_chunks (owner_user_id);

CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_source
    ON knowledge_chunks (source_id);

CREATE INDEX IF NOT EXISTS idx_knowledge_chunks_search
    ON knowledge_chunks USING gin (search);

-- No approximate vector index yet: exact <=> scans are sufficient for the
-- initial corpus size. Add an HNSW index (vector_cosine_ops) in a later
-- migration once chunk counts justify it.
