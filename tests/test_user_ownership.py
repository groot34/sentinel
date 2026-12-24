"""Tests for Mission 28.1.1 — user identity and ownership schema.

Covers the users table, migration 007 (fresh + legacy-data paths), ownership
round-trips on both persistence backends, owner-filtered listing, GitHub
connection ownership and per-owner repository uniqueness, and legacy-owner
compatibility. Live PostgreSQL tests run only when SENTINEL_DATABASE_URL (or
the default URL) is reachable; migration tests use a throwaway schema so the
shared database is never mutated destructively.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from core.domain.state import InvestigationState
from core.domain.user import (
    LEGACY_USER_ID,
    ROLE_ADMIN,
    ROLE_LEGACY,
    ROLE_USER,
    USER_ROLES,
    User,
    validate_user_id,
)
from core.integrations.filesystem_store import FilesystemIntegrationStore
from core.integrations.postgres_store import PostgresIntegrationStore
from core.integrations.repository_store import (
    DuplicateConnectionError,
    GitHubConnection,
    IntegrationStoreError,
    effective_owner_user_id,
)
from core.persistence.filesystem import FilesystemRepository
from core.persistence.postgres import PostgresRepository
from core.persistence.repository import PersistenceError
from core.persistence.schema import apply_migrations, verify_schema
from core.persistence.users import (
    DuplicateUserError,
    PostgresUserStore,
    UserStoreError,
)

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


def _conn(connection_id: str, owner_user_id=None, owner="acme", repo="widget") -> GitHubConnection:
    return GitHubConnection(
        connection_id=connection_id,
        label="test connection",
        owner=owner,
        repo=repo,
        owner_user_id=owner_user_id,
    )


# ============================================================================
# OFFLINE — User identity model
# ============================================================================


class TestUserModel:
    def test_minimal_user_defaults(self):
        user = User(user_id="alice")
        assert user.role == ROLE_USER
        assert user.issuer is None and user.subject is None
        assert user.disabled_at is None
        assert not user.is_disabled

    def test_full_user_round_trip(self):
        user = User(
            user_id="bob",
            issuer="https://idp.example.com",
            subject="auth0|12345",
            email="bob@example.com",
            display_name="Bob",
            role=ROLE_ADMIN,
        )
        data = user.to_dict()
        restored = User.from_dict(data)
        assert restored.user_id == "bob"
        assert restored.role == ROLE_ADMIN
        assert restored.issuer == "https://idp.example.com"

    @pytest.mark.parametrize("bad", ["", "  ", "has space", "a/b", "..", "x" * 200, 123])
    def test_invalid_user_id_rejected(self, bad):
        with pytest.raises(Exception):
            User(user_id=bad)

    def test_validate_user_id_strips(self):
        assert validate_user_id("  alice_1  ") == "alice_1"

    @pytest.mark.parametrize("role", sorted(USER_ROLES))
    def test_all_audited_roles_accepted(self, role):
        assert User(user_id="u", role=role).role == role

    @pytest.mark.parametrize("role", ["superuser", "ADMIN", "root", "", None])
    def test_arbitrary_roles_rejected(self, role):
        with pytest.raises(Exception):
            User(user_id="u", role=role)

    def test_disabled_timestamp(self):
        user = User(user_id="u", disabled_at="2024-01-01T00:00:00+00:00")
        assert user.is_disabled

    def test_bad_timestamp_rejected(self):
        with pytest.raises(Exception):
            User(user_id="u", created_at="not-a-date")

    def test_legacy_constants(self):
        assert LEGACY_USER_ID == "legacy"
        assert ROLE_LEGACY in USER_ROLES and ROLE_LEGACY != ROLE_ADMIN


class TestEffectiveOwner:
    def test_none_maps_to_legacy(self):
        assert effective_owner_user_id(None) == LEGACY_USER_ID
        assert effective_owner_user_id("") == LEGACY_USER_ID
        assert effective_owner_user_id("  ") == LEGACY_USER_ID

    def test_value_passthrough(self):
        assert effective_owner_user_id("alice") == "alice"


# ============================================================================
# OFFLINE — Domain state ownership
# ============================================================================


class TestInvestigationStateOwnership:
    def test_owner_round_trip(self):
        state = InvestigationState(incident_id="own_1", owner_user_id="alice")
        restored = InvestigationState.from_dict(state.to_dict())
        assert restored.owner_user_id == "alice"

    def test_missing_owner_defaults_none(self):
        # Simulates a pre-ownership persisted payload.
        payload = InvestigationState(incident_id="own_2").to_dict()
        payload.pop("owner_user_id", None)
        restored = InvestigationState.from_dict(payload)
        assert restored.owner_user_id is None


# ============================================================================
# OFFLINE — Filesystem repository ownership
# ============================================================================


class TestFilesystemRepositoryOwnership:
    @pytest.fixture
    def repo(self, tmp_path: Path) -> FilesystemRepository:
        return FilesystemRepository(persistence_root=tmp_path)

    def _save(self, repo, inc_id, owner):
        state = InvestigationState(incident_id=inc_id, owner_user_id=owner)
        repo.save(state)

    def test_owner_persisted_in_state_json(self, repo, tmp_path):
        self._save(repo, "fs_own_a", "alice")
        raw = json.loads((tmp_path / "fs_own_a" / "state.json").read_text())
        assert raw["owner_user_id"] == "alice"
        assert repo.load("fs_own_a").owner_user_id == "alice"

    def test_owner_filtered_list(self, repo):
        self._save(repo, "fs_own_a1", "alice")
        self._save(repo, "fs_own_b1", "bob")
        self._save(repo, "fs_own_l1", LEGACY_USER_ID)

        assert repo.list("alice") == ["fs_own_a1"]
        assert repo.list("bob") == ["fs_own_b1"]
        assert repo.list(LEGACY_USER_ID) == ["fs_own_l1"]
        assert set(repo.list()) >= {"fs_own_a1", "fs_own_b1", "fs_own_l1"}

    def test_unowned_record_treated_as_legacy(self, repo, tmp_path):
        # Write a state.json with no owner field, as pre-ownership records look.
        state = InvestigationState(incident_id="fs_own_old")
        repo.save(state)
        path = tmp_path / "fs_own_old" / "state.json"
        data = json.loads(path.read_text())
        data.pop("owner_user_id", None)
        path.write_text(json.dumps(data))

        assert repo.list(LEGACY_USER_ID) == ["fs_own_old"]
        assert repo.list("alice") == []


# ============================================================================
# OFFLINE — Filesystem integration store ownership
# ============================================================================


class TestFilesystemIntegrationStoreOwnership:
    @pytest.fixture
    def store(self, tmp_path: Path) -> FilesystemIntegrationStore:
        return FilesystemIntegrationStore(persistence_root=tmp_path)

    def test_owner_persisted_and_loaded(self, store):
        store.create(_conn("c1", owner_user_id="alice"))
        loaded = store.get("c1")
        assert loaded.owner_user_id == "alice"
        assert store.get("c1", owner_user_id="alice").connection_id == "c1"
        assert store.get("c1", owner_user_id="bob") is None

    def test_owner_filtered_list(self, store):
        store.create(_conn("ca", owner_user_id="alice", repo="r1"))
        store.create(_conn("cb", owner_user_id="bob", repo="r2"))
        store.create(_conn("cl", owner_user_id=LEGACY_USER_ID, repo="r3"))

        assert [c.connection_id for c in store.list("alice")] == ["ca"]
        assert [c.connection_id for c in store.list("bob")] == ["cb"]
        assert [c.connection_id for c in store.list(LEGACY_USER_ID)] == ["cl"]
        assert len(store.list()) == 3

    def test_same_repo_same_user_case_insensitive_rejected(self, store):
        store.create(_conn("c1", owner_user_id="alice", owner="Acme", repo="Widget"))
        with pytest.raises(DuplicateConnectionError):
            store.create(_conn("c2", owner_user_id="alice", owner="acme", repo="widget"))

    def test_same_repo_different_users_allowed(self, store):
        store.create(_conn("c1", owner_user_id="alice", owner="acme", repo="widget"))
        store.create(_conn("c2", owner_user_id="bob", owner="acme", repo="widget"))
        store.create(_conn("c3", owner_user_id=LEGACY_USER_ID, owner="acme", repo="widget"))
        assert len(store.list()) == 3

    def test_unowned_record_is_legacy_bucket(self, store):
        # A record with no owner behaves as legacy-owned for uniqueness.
        store.create(_conn("cold"))  # owner_user_id=None
        with pytest.raises(DuplicateConnectionError):
            store.create(_conn("cnew", owner_user_id=LEGACY_USER_ID))
        # ...but a real user may still connect the same repository.
        store.create(_conn("cuser", owner_user_id="alice"))
        assert len(store.list()) == 2

    def test_invalid_owner_user_id_rejected(self, store):
        with pytest.raises(IntegrationStoreError):
            _conn("cbad", owner_user_id="bad owner!")


# ============================================================================
# OFFLINE — Connection model ownership
# ============================================================================


class TestGitHubConnectionOwnership:
    def test_owner_round_trip(self):
        conn = _conn("cx", owner_user_id="alice")
        restored = GitHubConnection.from_dict(conn.to_dict())
        assert restored.owner_user_id == "alice"

    def test_missing_owner_defaults_none(self):
        data = _conn("cy").to_dict()
        data.pop("owner_user_id", None)
        assert GitHubConnection.from_dict(data).owner_user_id is None

    def test_owner_user_id_does_not_collide_with_github_owner(self):
        conn = _conn("cz", owner_user_id="alice", owner="github-org")
        assert conn.owner == "github-org"
        assert conn.owner_user_id == "alice"


# ============================================================================
# OFFLINE — Schema expectations
# ============================================================================


class TestSchemaExpectations:
    def test_users_table_expected(self):
        from core.persistence.schema import EXPECTED_TABLES

        assert "users" in EXPECTED_TABLES
        cols = EXPECTED_TABLES["users"]["columns"]
        assert {"user_id", "issuer", "subject", "role", "disabled_at"} <= cols

    def test_ownership_columns_expected(self):
        from core.persistence.schema import EXPECTED_TABLES

        assert "owner_user_id" in EXPECTED_TABLES["investigations"]["columns"]
        assert "owner_user_id" in EXPECTED_TABLES["github_integrations"]["columns"]
        assert "idx_investigations_owner" in EXPECTED_TABLES["investigations"]["indexes"]
        assert "idx_github_integrations_owner" in EXPECTED_TABLES["github_integrations"]["indexes"]

    def test_approval_snapshots_have_no_owner_column(self):
        from core.persistence.schema import EXPECTED_TABLES

        assert "owner_user_id" not in EXPECTED_TABLES["approval_snapshots"]["columns"]
        assert "owner_user_id" not in EXPECTED_TABLES["event_outbox"]["columns"]

    def test_migration_007_exists_and_001_006_untouched(self):
        names = sorted(p.name for p in SQL_DIR.glob("*.sql"))
        assert "007_user_ownership.sql" in names
        for n in ("001_initial_schema.sql", "006_github_integrations_case_insensitive_unique.sql"):
            assert n in names


# ============================================================================
# LIVE POSTGRESQL — migration 007 on throwaway schemas
# ============================================================================


@pytest.fixture
def scratch_schema():
    """Yield (connection, schema_name) inside a temporary schema; dropped after."""
    schema = f"mig007_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conn = psycopg.connect(PG_URL, options=f"-c search_path={schema}", connect_timeout=3)
    try:
        yield conn, schema
    finally:
        conn.close()
        admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL is not available at " + PG_URL)
class TestMigration007Live:
    def test_fresh_database_full_migration(self, scratch_schema):
        conn, _ = scratch_schema
        applied = apply_migrations(conn, sql_dir=SQL_DIR)
        assert "007_user_ownership" in applied

        report = verify_schema(conn, raise_on_error=True)
        assert report.is_valid
        assert "users" in report.present_tables

        with conn.cursor() as cur:
            cur.execute("SELECT user_id, role FROM users WHERE user_id = 'legacy'")
            row = cur.fetchone()
        assert row == ("legacy", "legacy")

    def test_repeat_application_is_noop(self, scratch_schema):
        conn, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        assert apply_migrations(conn, sql_dir=SQL_DIR) == []

    def test_backfill_legacy_investigations_and_connections(self, scratch_schema, tmp_path):
        conn, _ = scratch_schema

        # Apply only 001-006 to simulate a pre-ownership database. Later
        # ownership-dependent migrations (007+) are excluded as a group.
        legacy_dir = tmp_path / "legacy_sql"
        legacy_dir.mkdir()
        for f in SQL_DIR.glob("*.sql"):
            if f.name[:3] <= "006":
                shutil.copy(f, legacy_dir / f.name)
        apply_migrations(conn, sql_dir=legacy_dir)

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO investigations
                    (investigation_id, status, started_at, state_payload)
                VALUES ('legacy_inv', 'RUNNING', NOW(), '{}'::jsonb);
                """
            )
            cur.execute(
                """
                INSERT INTO github_integrations
                    (connection_id, label, owner, repo)
                VALUES ('legacy_conn', 'old', 'acme', 'widget');
                """
            )
            conn.commit()

        # Now apply the full migration set: only 007+ should be pending.
        applied = apply_migrations(conn, sql_dir=SQL_DIR)
        assert applied == [
            "007_user_ownership",
            "008_auth_sessions",
            "009_knowledge_rag",
        ]

        with conn.cursor() as cur:
            cur.execute(
                "SELECT owner_user_id FROM investigations WHERE investigation_id = 'legacy_inv'"
            )
            assert cur.fetchone() == ("legacy",)
            cur.execute(
                "SELECT owner_user_id FROM github_integrations WHERE connection_id = 'legacy_conn'"
            )
            assert cur.fetchone() == ("legacy",)

            # Post-migration: two different owners may hold the same repo,
            # while one owner still cannot hold a case-variant duplicate.
            cur.execute(
                """
                INSERT INTO users (user_id) VALUES ('u_a'), ('u_b');
                INSERT INTO github_integrations
                    (connection_id, label, owner, repo, owner_user_id)
                VALUES ('c_a', 'a', 'acme', 'widget', 'u_a'),
                       ('c_b', 'b', 'ACME', 'WIDGET', 'u_b');
                """
            )
            conn.commit()

            with pytest.raises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    with conn.cursor() as cur2:
                        cur2.execute(
                            """
                            INSERT INTO github_integrations
                                (connection_id, label, owner, repo, owner_user_id)
                            VALUES ('c_a2', 'dup', 'Acme', 'WIDGET', 'u_a');
                            """
                        )
            conn.rollback()

    def test_per_owner_uniqueness_and_legacy_bucket(self, scratch_schema):
        conn, _ = scratch_schema
        apply_migrations(conn, sql_dir=SQL_DIR)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (user_id) VALUES ('u1'), ('u2');
                INSERT INTO github_integrations
                    (connection_id, label, owner, repo, owner_user_id)
                VALUES ('k1', 'x', 'o', 'r', 'u1'),
                       ('k2', 'x', 'O', 'R', 'u2'),
                       ('k3', 'x', 'o', 'r', NULL);
                """
            )
            conn.commit()
            # NULL owner counts as legacy: a 'legacy'-owned duplicate conflicts.
            with pytest.raises(psycopg.errors.UniqueViolation):
                with conn.transaction():
                    with conn.cursor() as cur2:
                        cur2.execute(
                            """
                            INSERT INTO github_integrations
                                (connection_id, label, owner, repo, owner_user_id)
                            VALUES ('k4', 'x', 'o', 'r', 'legacy');
                            """
                        )
            conn.rollback()


# ============================================================================
# LIVE POSTGRESQL — repository & store ownership behaviour (shared DB)
# ============================================================================


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL is not available at " + PG_URL)
class TestPostgresOwnershipLive:
    @pytest.fixture(scope="class", autouse=True)
    def setup_schema(self):
        with PostgresRepository(PG_URL) as r:
            r.initialize_schema()

    @pytest.fixture
    def repo(self):
        r = PostgresRepository(PG_URL)
        yield r
        try:
            with r.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM investigations WHERE investigation_id LIKE 'own_%';"
                        )
                        cur.execute(
                            "DELETE FROM github_integrations WHERE connection_id LIKE 'pgc_%';"
                        )
                        cur.execute(
                            "DELETE FROM users WHERE user_id LIKE 'pguser_%';"
                        )
        except Exception:
            pass
        r.close()

    def _make_user(self, store, prefix="pguser"):
        uid = _uid(prefix)
        store.create_user(User(user_id=uid, email=f"{uid}@example.com"))
        return uid

    def test_user_store_round_trip(self, repo):
        uid = _uid("pguser_store")
        with PostgresUserStore(repo.pool) as store:
            user = User(
                user_id=uid,
                issuer="https://idp.example.com",
                subject="sub-123",
                email="t@example.com",
                display_name="T",
            )
            store.create_user(user)
            loaded = store.get_user(uid)
            assert loaded is not None and loaded.user_id == uid
            assert loaded.issuer == "https://idp.example.com"
            assert store.get_user_by_identity("https://idp.example.com", "sub-123").user_id == uid
            assert uid in [u.user_id for u in store.list_users()]

            with pytest.raises(DuplicateUserError):
                store.create_user(User(user_id=uid))

            # Same issuer/subject under a different user_id also conflicts.
            with pytest.raises(DuplicateUserError):
                store.create_user(
                    User(user_id=_uid("pguser_dup"), issuer="https://idp.example.com", subject="sub-123")
                )

            # A user without an IdP pair does not collide on issuer/subject.
            store.create_user(User(user_id=_uid("pguser_local")))

    def test_legacy_user_seeded(self, repo):
        with PostgresUserStore(repo.pool) as store:
            legacy = store.get_user(LEGACY_USER_ID)
            assert legacy is not None
            assert legacy.role == ROLE_LEGACY

    def test_investigation_owner_round_trip_and_list(self, repo):
        uid_a = _uid("pguser_a")
        uid_b = _uid("pguser_b")
        with PostgresUserStore(repo.pool) as store:
            store.create_user(User(user_id=uid_a))
            store.create_user(User(user_id=uid_b))

        state_a = InvestigationState(incident_id="own_a1", owner_user_id=uid_a)
        state_b = InvestigationState(incident_id="own_b1", owner_user_id=uid_b)
        state_l = InvestigationState(incident_id="own_l1", owner_user_id=LEGACY_USER_ID)
        repo.save(state_a)
        repo.save(state_b)
        repo.save(state_l)

        loaded = repo.load("own_a1")
        assert loaded.owner_user_id == uid_a
        # Column is authoritative: payload agrees here.
        assert repo.list(uid_a) == ["own_a1"]
        assert repo.list(uid_b) == ["own_b1"]
        # The shared database may hold other legacy-owned rows; assert
        # membership rather than exact equality.
        assert "own_l1" in repo.list(LEGACY_USER_ID)
        assert "own_a1" not in repo.list(LEGACY_USER_ID)
        assert {"own_a1", "own_b1", "own_l1"} <= set(repo.list())

    def test_null_owner_column_loads_as_unowned(self, repo):
        # Simulate a row written by a pre-ownership binary: NULL owner column.
        with repo.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO investigations
                            (investigation_id, status, started_at, state_payload, owner_user_id)
                        VALUES ('own_null1', 'RUNNING', NOW(), %s, NULL);
                        """,
                        (Jsonb(InvestigationState(incident_id="own_null1").to_dict()),),
                    )
        loaded = repo.load("own_null1")
        assert loaded is not None
        assert loaded.owner_user_id is None
        assert "own_null1" in repo.list(LEGACY_USER_ID)
        assert "own_null1" not in repo.list(_uid("pguser_none"))

    def test_github_connection_ownership_pg(self, repo):
        uid_a = _uid("pguser_ca")
        uid_b = _uid("pguser_cb")
        with PostgresUserStore(repo.pool) as store:
            store.create_user(User(user_id=uid_a))
            store.create_user(User(user_id=uid_b))

        with PostgresIntegrationStore(repo.pool) as store:
            store.create(_conn("pgc_a", owner_user_id=uid_a, owner="acme", repo="widget"))
            store.create(_conn("pgc_b", owner_user_id=uid_b, owner="acme", repo="widget"))

            # Same user, case-variant repo -> duplicate.
            with pytest.raises(DuplicateConnectionError):
                store.create(_conn("pgc_a2", owner_user_id=uid_a, owner="ACME", repo="WIDGET"))

            assert store.get("pgc_a", owner_user_id=uid_a) is not None
            assert store.get("pgc_a", owner_user_id=uid_b) is None
            assert [c.connection_id for c in store.list(uid_a) if c.connection_id.startswith("pgc_")] == ["pgc_a"]
            assert [c.connection_id for c in store.list(uid_b) if c.connection_id.startswith("pgc_")] == ["pgc_b"]
