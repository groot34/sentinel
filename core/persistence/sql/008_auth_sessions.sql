-- ============================================================================
-- Migration 008: Authentication credentials and opaque sessions
--                  (Mission 28.1.3.1 — Phase A foundations)
--
-- Adds the persistence foundation for cookie-based user authentication:
--
--   1. users.password_hash — nullable Argon2id encoded hash. Existing users
--      (including the seeded 'legacy' identity) keep NULL and are never
--      converted into login accounts by this migration.
--   2. Case-insensitive unique index on users.email for non-null addresses.
--   3. auth_sessions — opaque server-side sessions. Only the SHA-256 digest
--      of the raw token is stored; the raw token never touches the database.
--      Sessions cascade-delete with their user so no valid session can
--      outlive its account.
--
-- No authentication routes, middleware, cookies or registration logic is
-- introduced here; later phases consume these primitives.
-- ============================================================================

-- 1. Password credential column ------------------------------------------------

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255);

COMMENT ON COLUMN users.password_hash IS
    'Argon2id encoded password hash (PHC string format). NULL for accounts '
    'without password credentials (legacy, API-key-only or future IdP users).';

-- 2. Case-insensitive email uniqueness ------------------------------------------
-- Multiple NULL emails remain allowed; empty strings are normalised to NULL
-- by the User model before persistence, so lower(email) is only indexed for
-- real addresses. Existing duplicate emails (differing only by case) would
-- make this index fail — none can exist because email was informational-only
-- and unindexed before this migration.

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_unique
    ON users (lower(email))
    WHERE email IS NOT NULL;

-- 3. Session table ---------------------------------------------------------------

CREATE TABLE IF NOT EXISTS auth_sessions (
    -- SHA-256 hex digest of the opaque bearer token. The raw token is never
    -- stored; the fixed-width CHECK enforces the digest representation.
    token_hash   CHAR(64) PRIMARY KEY
                 CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    user_id      VARCHAR(128) NOT NULL
                 REFERENCES users (user_id) ON DELETE CASCADE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Throttled sliding marker used for idle-timeout evaluation.
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Absolute session lifetime ceiling.
    expires_at   TIMESTAMPTZ NOT NULL,
    -- Server-side revocation marker; NULL means active.
    revoked_at   TIMESTAMPTZ,
    -- Bounded, optional audit metadata. Never used for authentication.
    ip_address   VARCHAR(64),
    user_agent   VARCHAR(512),
    CHECK (expires_at > created_at)
);

COMMENT ON TABLE auth_sessions IS
    'Opaque server-side sessions for cookie-based authentication. '
    'token_hash is the SHA-256 digest of the raw session token; the raw '
    'token is only ever held by the client cookie and the issuing request.';

-- 4. Indexes ----------------------------------------------------------------------
-- Primary-key lookup on token_hash already covers session validation.
-- The user index supports revoke-all and per-user session inspection; the
-- expiry index supports cleanup of expired sessions.

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_id
    ON auth_sessions (user_id);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_expires_at
    ON auth_sessions (expires_at);
