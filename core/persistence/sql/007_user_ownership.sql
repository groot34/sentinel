-- ============================================================================
-- Migration 007: User identity and resource ownership (Mission 28.1.1)
--
-- Adds the identity/ownership data foundation. No authentication, sessions,
-- or authorisation enforcement is introduced here; this migration only makes
-- ownership representable and migrates pre-existing rows to the legacy owner.
--
-- Contents:
--   1. users table: stable Sentinel identities (issuer/subject for a future
--      OIDC provider, email/display name, role, lifecycle timestamps).
--   2. Seed the stable legacy owner 'legacy' (role 'legacy' — non-login,
--      non-admin sentinel identity owning all pre-existing data).
--   3. investigations.owner_user_id and github_integrations.owner_user_id,
--      backfilled to 'legacy'.
--   4. Foreign keys to users(user_id) and owner indexes.
--   5. GitHub repository uniqueness re-scoped per owner: the previous global
--      case-insensitive (lower(owner), lower(repo)) index is replaced by one
--      keyed on the effective owner (COALESCE(owner_user_id, 'legacy')) so
--      different users may connect the same repository while one owner still
--      cannot hold case-variant duplicates. Unowned (NULL) rows behave as
--      legacy-owned, matching the filesystem backend's compatibility rule.
--
-- Approval snapshots and event history are deliberately untouched: they are
-- children of investigations and inherit ownership through the parent row.
-- Snapshot payloads and integrity hashes are not modified in any way.
-- ============================================================================

-- 1. User identities ---------------------------------------------------------

CREATE TABLE IF NOT EXISTS users (
    user_id      VARCHAR(128) PRIMARY KEY,
    issuer       VARCHAR(255),
    subject      VARCHAR(255),
    email        VARCHAR(255),
    display_name VARCHAR(255),
    role         VARCHAR(32)  NOT NULL DEFAULT 'user'
                 CHECK (role IN ('user', 'admin', 'legacy')),
    created_at   TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    disabled_at  TIMESTAMPTZ
);

COMMENT ON TABLE users IS
    'Sentinel user identities. issuer/subject carry a future OIDC identity; '
    'user_id is Sentinel''s own stable key. No credentials are stored here.';

-- Uniqueness for external identities applies only when both parts are
-- present, so local/legacy users without an IdP pair are unaffected.
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_issuer_subject
    ON users (issuer, subject)
    WHERE issuer IS NOT NULL AND subject IS NOT NULL;

-- 2. Seed the legacy owner ----------------------------------------------------
-- 'legacy' is created once and never deleted; it is the stable owner of all
-- records that predate ownership. Its role is 'legacy', not 'admin' or 'user',
-- so it cannot be mistaken for a login-capable account. Later authentication
-- missions decide explicitly how (if ever) a principal may act on legacy data.

INSERT INTO users (user_id, role)
VALUES ('legacy', 'legacy')
ON CONFLICT (user_id) DO NOTHING;

-- 3. Ownership columns --------------------------------------------------------

ALTER TABLE investigations
    ADD COLUMN IF NOT EXISTS owner_user_id VARCHAR(128);

ALTER TABLE github_integrations
    ADD COLUMN IF NOT EXISTS owner_user_id VARCHAR(128);

-- 4. Backfill pre-existing rows to the legacy owner ---------------------------
-- NULL means "created before ownership existed"; assigning 'legacy' keeps
-- every existing record reachable by the same principal that owns it today
-- (the single shared deployment) without exposing it to arbitrary users.

UPDATE investigations
   SET owner_user_id = 'legacy'
 WHERE owner_user_id IS NULL;

UPDATE github_integrations
   SET owner_user_id = 'legacy'
 WHERE owner_user_id IS NULL;

-- 5. Indexes and foreign keys -------------------------------------------------

CREATE INDEX IF NOT EXISTS idx_investigations_owner
    ON investigations (owner_user_id);

CREATE INDEX IF NOT EXISTS idx_github_integrations_owner
    ON github_integrations (owner_user_id);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'fk_investigations_owner_user'
          AND conrelid = 'investigations'::regclass
    ) THEN
        ALTER TABLE investigations
            ADD CONSTRAINT fk_investigations_owner_user
            FOREIGN KEY (owner_user_id) REFERENCES users (user_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'fk_github_integrations_owner_user'
          AND conrelid = 'github_integrations'::regclass
    ) THEN
        ALTER TABLE github_integrations
            ADD CONSTRAINT fk_github_integrations_owner_user
            FOREIGN KEY (owner_user_id) REFERENCES users (user_id);
    END IF;
END $$;

-- 6. Re-scope repository uniqueness per owner ---------------------------------
-- The 006-era global index forbade two users connecting the same repository.
-- Replace it with a per-owner index. COALESCE maps NULL owners onto 'legacy'
-- so unowned rows (e.g. written by a pre-ownership binary mid-rollout) keep
-- the same uniqueness behaviour as legacy-owned rows.

DROP INDEX IF EXISTS idx_github_integrations_owner_repo;

CREATE UNIQUE INDEX idx_github_integrations_owner_repo
    ON github_integrations (COALESCE(owner_user_id, 'legacy'), lower(owner), lower(repo));
