"""Tests for Mission 28.1.3.1 Phase A — migration 008 and session store.

Live PostgreSQL tests only: they run against ``SENTINEL_DATABASE_URL`` (or the
default URL) when reachable and are skipped otherwise. Migration tests use a
throwaway schema so the shared database is never mutated destructively.
"""

from __future__ import annotations

import os
import shutil
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from core.persistence.schema import (
    SchemaMigrationError,
    apply_migrations,
    verify_schema,
)
from core.persistence.sessions import (
    LAST_SEEN_UPDATE_INTERVAL,
    REVOKED_SESSION_RETENTION,
    SESSION_ABSOLUTE_LIFETIME,
    SESSION_IDLE_LIFETIME,
    PostgresSessionStore,
    SessionStoreError,
    SessionUserDisabledError,
)
from core.security.tokens import hash_session_token

PG_URL = os.getenv(
    "SENTINEL_DATABASE_URL",
    "postgresql://sentinel:sentinel_dev_password@localhost:5432/sentinel_db",
)
SQL_DIR = Path(__file__).resolve().parent.parent / "core" / "persistence" / "sql"


def _is_postgres_available(url: str) -> bool:
    try:
        with psycopg.connect(url, connect_timeout=1) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() == (1,)
    except Exception:
        return False


POSTGRES_AVAILABLE = _is_postgres_available(PG_URL)


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def scratch_schema():
    """Yield (connection, schema_name, store_conninfo); schema dropped after."""
    schema = f"sess008_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conn = psycopg.connect(PG_URL, options=f"-c search_path={schema}", connect_timeout=3)
    store_conninfo = make_conninfo(PG_URL, options=f"-c search_path={schema}")
    try:
        yield conn, schema, store_conninfo
    finally:
        conn.close()
        admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


def _insert_user(conn, user_id: str, *, email=None, disabled=False):
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO users (user_id, email, role, disabled_at)
            VALUES (%s, %s, 'user', %s);
            """,
            (user_id, email, _utcnow() if disabled else None),
        )
    conn.commit()


def _count(conn, sql: str, params=()) -> int:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()[0]


# ============================================================================
# Migration 008 — schema and compatibility
# ============================================================================


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL is not available at " + PG_URL)
class TestMigration008:
    def test_full_migration_applies_and_verifies(self, scratch_schema):
        conn, _, _ = scratch_schema
        applied = apply_migrations(conn, sql_dir=SQL_DIR)
        assert "008_auth_sessions" in applied

        report = verify_schema(conn, raise_on_error=True)
        assert report.is_valid
        assert "auth_sessions" in report.present_tables
        assert "users" in report.present_tables

    def test_repeat_application_is_noop(self, scratch_schema):
        conn, _, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        assert apply_migrations(conn, sql_dir=SQL_DIR) == []

    def test_legacy_user_and_ownership_preserved(self, scratch_schema):
        conn, _, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, role, password_hash FROM users WHERE user_id = 'legacy'")
            row = cur.fetchone()
            assert row == ("legacy", "legacy", None)

            # A legacy-owned investigation keeps its owner untouched.
            cur.execute(
                """
                INSERT INTO investigations
                    (investigation_id, status, started_at, state_payload, owner_user_id)
                VALUES ('mig008_inv', 'COMPLETED', NOW(), '{}'::jsonb, 'legacy');
                """
            )
            cur.execute(
                "SELECT owner_user_id FROM investigations WHERE investigation_id = 'mig008_inv'"
            )
            assert cur.fetchone() == ("legacy",)

    def test_password_hash_column_nullable(self, scratch_schema):
        conn, _, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        _insert_user(conn, _uid("u"))
        # Column exists and accepts NULL for non-login accounts (legacy + new user).
        assert _count(conn, "SELECT COUNT(*) FROM users WHERE password_hash IS NULL") >= 2

    def test_case_insensitive_email_uniqueness(self, scratch_schema):
        conn, _, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        _insert_user(conn, _uid("u1"), email="Alice@Example.com")
        with pytest.raises(psycopg.errors.UniqueViolation):
            _insert_user(conn, _uid("u2"), email="alice@example.COM")
        conn.rollback()

    def test_null_and_duplicate_null_emails_allowed(self, scratch_schema):
        conn, _, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        _insert_user(conn, _uid("u1"))
        _insert_user(conn, _uid("u2"))
        assert _count(conn, "SELECT COUNT(*) FROM users WHERE email IS NULL") >= 3  # + legacy

    def test_session_token_hash_check_constraint(self, scratch_schema):
        conn, _, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        _insert_user(conn, _uid("u"))
        with conn.cursor() as cur:
            with pytest.raises(psycopg.errors.CheckViolation):
                cur.execute(
                    """
                    INSERT INTO auth_sessions
                        (token_hash, user_id, expires_at)
                    VALUES ('not-a-sha256', %s, NOW() + INTERVAL '1 hour');
                    """,
                    (_uid("u"),),
                )
        conn.rollback()

    def test_case_variant_duplicate_emails_fail_safely(self, scratch_schema, tmp_path):
        """Pre-existing case-variant duplicate emails abort 008 without data loss.

        Simulates an installation that applied 001-007 while ``users.email``
        was informational-only, then contains 'User@example.com' and
        'user@example.com'. The migration must fail with an actionable
        diagnostic and leave every row untouched.
        """
        conn, _, _ = scratch_schema

        # Apply 001-007 only, reproducing a pre-008 database.
        pre_dir = tmp_path / "pre008_sql"
        pre_dir.mkdir()
        for f in SQL_DIR.glob("*.sql"):
            if f.name[:3] <= "007":
                shutil.copy(f, pre_dir / f.name)
        apply_migrations(conn, sql_dir=pre_dir)

        # Two users whose emails differ only by case — legal before 008.
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (user_id, email, role) VALUES "
                "('dup_u1', 'User@example.com', 'user'), "
                "('dup_u2', 'user@example.com', 'user');"
            )
        conn.commit()

        # The unique-index build fails inside the migration transaction:
        # SchemaMigrationError wraps the PostgreSQL UniqueViolation, which
        # names the index and the duplicate key — an actionable diagnostic.
        with pytest.raises(SchemaMigrationError, match="008_auth_sessions") as excinfo:
            apply_migrations(conn, sql_dir=SQL_DIR)
        assert "idx_users_email_unique" in str(excinfo.value)

        # Nothing was modified: both rows intact, no auth_sessions, 008 unrecorded.
        with conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, email FROM users WHERE user_id IN ('dup_u1','dup_u2') "
                "ORDER BY user_id"
            )
            assert cur.fetchall() == [
                ("dup_u1", "User@example.com"),
                ("dup_u2", "user@example.com"),
            ]
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = 'auth_sessions'"
            )
            assert cur.fetchone() == (0,)
            cur.execute(
                "SELECT COUNT(*) FROM schema_migrations WHERE version = '008_auth_sessions'"
            )
            assert cur.fetchone() == (0,)

        # Operator resolves duplicates → migration then succeeds.
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET email = 'user2@example.com' WHERE user_id = 'dup_u2'")
        conn.commit()
        applied = apply_migrations(conn, sql_dir=SQL_DIR)
        assert "008_auth_sessions" in applied
        report = verify_schema(conn, raise_on_error=True)
        assert report.is_valid

    def test_session_user_delete_cascades(self, scratch_schema):
        conn, _, store_conninfo = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        user_id = _uid("u")
        _insert_user(conn, user_id)

        store = PostgresSessionStore(store_conninfo)
        try:
            token, _ = store.create_session(user_id)
            digest = hash_session_token(token)
            assert _count(
                conn, "SELECT COUNT(*) FROM auth_sessions WHERE token_hash = %s", (digest,)
            ) == 1

            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
            conn.commit()

            assert _count(conn, "SELECT COUNT(*) FROM auth_sessions") == 0
            assert store.validate_session(digest) is None
        finally:
            store.close()


# ============================================================================
# Session store behaviour
# ============================================================================


@pytest.fixture
def migrated_store(scratch_schema):
    conn, _, store_conninfo = scratch_schema
    apply_migrations(conn, sql_dir=SQL_DIR)
    # The store reads through its own pooled connections, so the migration
    # transaction must be committed to be visible outside this connection.
    conn.commit()
    store = PostgresSessionStore(store_conninfo)
    yield conn, store
    store.close()


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL is not available at " + PG_URL)
class TestPostgresSessionStore:
    def test_create_and_validate_round_trip(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)

        token, info = store.create_session(user_id, ip_address="10.0.0.1", user_agent="pytest")
        assert info.user_id == user_id
        assert info.expires_at - info.created_at == SESSION_ABSOLUTE_LIFETIME
        assert info.ip_address == "10.0.0.1"

        digest = hash_session_token(token)
        validated = store.validate_session(digest)
        assert validated is not None
        assert validated.user_id == user_id

    def test_only_token_hash_persisted(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        token, _ = store.create_session(user_id)

        digest = hash_session_token(token)
        row = _count(
            conn,
            "SELECT COUNT(*) FROM auth_sessions WHERE token_hash = %s",
            (digest,),
        )
        assert row == 1
        # The raw token must appear nowhere in the table.
        assert _count(
            conn,
            "SELECT COUNT(*) FROM auth_sessions WHERE token_hash = %s",
            (token,),
        ) == 0
        with conn.cursor() as cur:
            cur.execute("SELECT token_hash FROM auth_sessions")
            for (stored,) in cur.fetchall():
                assert stored != token
                assert len(stored) == 64

    def test_unknown_token_fails(self, migrated_store):
        _, store = migrated_store
        assert store.validate_session(hash_session_token("nonexistent-token")) is None
        assert store.validate_session("0" * 64) is None
        assert store.validate_session("garbage") is None
        assert store.validate_session("") is None

    def test_expired_session_fails(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        token, _ = store.create_session(user_id)
        digest = hash_session_token(token)

        expired_created = _utcnow() - SESSION_ABSOLUTE_LIFETIME - timedelta(seconds=1)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET created_at = %s, expires_at = %s "
                "WHERE token_hash = %s",
                (expired_created, _utcnow() - timedelta(seconds=1), digest),
            )
        conn.commit()
        assert store.validate_session(digest) is None

    def test_revoked_session_fails(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        token, _ = store.create_session(user_id)
        digest = hash_session_token(token)

        assert store.revoke_session(digest) is True
        assert store.validate_session(digest) is None
        # Idempotent: second revoke changes nothing.
        assert store.revoke_session(digest) is False

    def test_disabled_user_session_fails(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        token, _ = store.create_session(user_id)
        digest = hash_session_token(token)
        assert store.validate_session(digest) is not None

        with conn.cursor() as cur:
            cur.execute(
                "UPDATE users SET disabled_at = NOW() WHERE user_id = %s",
                (user_id,),
            )
        conn.commit()
        assert store.validate_session(digest) is None

    def test_create_session_rejects_disabled_and_missing_user(self, migrated_store):
        conn, store = migrated_store
        disabled_id = _uid("u")
        _insert_user(conn, disabled_id, disabled=True)
        with pytest.raises(SessionUserDisabledError):
            store.create_session(disabled_id)
        with pytest.raises(SessionUserDisabledError):
            store.create_session(_uid("ghost"))

    def test_idle_timeout_fails(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        token, _ = store.create_session(user_id)
        digest = hash_session_token(token)

        stale = _utcnow() - SESSION_IDLE_LIFETIME - timedelta(minutes=1)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET last_seen_at = %s WHERE token_hash = %s",
                (stale, digest),
            )
        conn.commit()
        assert store.validate_session(digest) is None

    def test_last_seen_throttled(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        token, _ = store.create_session(user_id, now=_utcnow() - timedelta(hours=2))
        digest = hash_session_token(token)

        first = store.validate_session(digest)
        assert first is not None
        assert first.last_seen_at > _utcnow() - timedelta(seconds=5)

        # Immediate second validation must not rewrite last_seen_at.
        seen_after_first = _utcnow()
        second = store.validate_session(digest)
        assert second is not None
        assert second.last_seen_at <= seen_after_first + LAST_SEEN_UPDATE_INTERVAL
        assert abs((second.last_seen_at - first.last_seen_at).total_seconds()) < 1

        # Force staleness beyond the throttle interval → next validate touches.
        old = _utcnow() - LAST_SEEN_UPDATE_INTERVAL - timedelta(seconds=5)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET last_seen_at = %s WHERE token_hash = %s",
                (old, digest),
            )
        conn.commit()
        third = store.validate_session(digest)
        assert third is not None
        assert third.last_seen_at > old

    def test_revoke_all_sessions(self, migrated_store):
        conn, store = migrated_store
        user_a, user_b = _uid("ua"), _uid("ub")
        _insert_user(conn, user_a)
        _insert_user(conn, user_b)
        tok_a1, _ = store.create_session(user_a)
        tok_a2, _ = store.create_session(user_a)
        tok_b, _ = store.create_session(user_b)

        assert store.revoke_all_sessions(user_a) == 2
        assert store.validate_session(hash_session_token(tok_a1)) is None
        assert store.validate_session(hash_session_token(tok_a2)) is None
        # Cross-user isolation: user B's session is untouched.
        assert store.validate_session(hash_session_token(tok_b)) is not None

    def test_delete_inactive_sessions(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)

        # Active session — must survive.
        tok_live, _ = store.create_session(user_id)
        live_digest = hash_session_token(tok_live)

        # Expired session.
        tok_exp, _ = store.create_session(user_id)
        exp_digest = hash_session_token(tok_exp)
        expired_created = _utcnow() - SESSION_ABSOLUTE_LIFETIME - timedelta(seconds=1)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET created_at = %s, expires_at = %s "
                "WHERE token_hash = %s",
                (expired_created, _utcnow() - timedelta(seconds=1), exp_digest),
            )

        # Recently revoked session — retained for audit.
        tok_rev, _ = store.create_session(user_id)
        rev_digest = hash_session_token(tok_rev)
        assert store.revoke_session(rev_digest)

        # Long-revoked session — eligible for deletion.
        tok_old, _ = store.create_session(user_id)
        old_digest = hash_session_token(tok_old)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET revoked_at = %s WHERE token_hash = %s",
                (_utcnow() - REVOKED_SESSION_RETENTION - timedelta(days=1), old_digest),
            )
        conn.commit()

        deleted = store.delete_inactive_sessions()
        assert deleted == 2
        remaining = _count(conn, "SELECT COUNT(*) FROM auth_sessions")
        assert remaining == 2  # live + recently revoked
        assert store.validate_session(live_digest) is not None

    def test_metadata_bounded(self, migrated_store):
        conn, store = migrated_store
        user_id = _uid("u")
        _insert_user(conn, user_id)
        _, info = store.create_session(
            user_id,
            ip_address="1" * 500,
            user_agent="x" * 2000,
        )
        assert info.ip_address is not None and len(info.ip_address) == 64
        assert info.user_agent is not None and len(info.user_agent) == 512

    def test_create_session_validates_user_id(self, migrated_store):
        _, store = migrated_store
        with pytest.raises(SessionStoreError):
            store.create_session("bad id with spaces!!")
        with pytest.raises(SessionStoreError):
            store.revoke_all_sessions("bad id!!")

    def test_session_store_error_on_bad_conninfo(self):
        with pytest.raises(SessionStoreError):
            PostgresSessionStore("")
        with pytest.raises(SessionStoreError):
            PostgresSessionStore(12345)  # type: ignore[arg-type]
