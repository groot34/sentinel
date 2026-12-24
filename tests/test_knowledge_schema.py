"""Mission 29.1.1 — live PostgreSQL tests for the RAG knowledge schema.

Runs against an isolated throwaway schema (``knowledge_*``) on
``SENTINEL_DATABASE_URL`` with all real migrations applied, including
``009_knowledge_rag.sql``. Verifies the pgvector extension, table structure,
ownership-safe composite foreign key, cascade deletion and uniqueness rules.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest

from core.persistence.schema import (
    EXPECTED_TABLES,
    apply_migrations,
    verify_schema,
)

PG_URL = os.getenv(
    "SENTINEL_DATABASE_URL",
    "postgresql://sentinel:sentinel_dev_password@localhost:5432/sentinel_db",
)
SQL_DIR = Path(__file__).resolve().parent.parent / "core" / "persistence" / "sql"

HASH_A = "a" * 64
HASH_B = "b" * 64


def _pg_available() -> bool:
    try:
        with psycopg.connect(PG_URL, connect_timeout=1) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() == (1,)
    except Exception:
        return False


POSTGRES_AVAILABLE = _pg_available()
pytestmark = pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")


@pytest.fixture(scope="module")
def knowledge_schema():
    """One isolated ``knowledge_*`` schema with all migrations applied."""
    schema = f"knowledge_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conn = psycopg.connect(PG_URL, options=f"-c search_path={schema}", connect_timeout=3)
    try:
        apply_migrations(conn, sql_dir=SQL_DIR)
        conn.commit()
        yield conn
    finally:
        conn.close()
        admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


def _vector_literal(seed: float = 0.1) -> str:
    return "[" + ",".join([str(seed)] * 384) + "]"


def _insert_user(conn, user_id: str) -> None:
    with conn.cursor() as cur:
        cur.execute("INSERT INTO users (user_id) VALUES (%s) ON CONFLICT DO NOTHING", (user_id,))


def _insert_source(conn, source_id: str, owner: str, uri: str = "runbooks/db-outage.md",
                   source_type: str = "runbook", content_hash: str = HASH_A) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO knowledge_sources
                (source_id, owner_user_id, source_type, uri, content_hash)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (source_id, owner, source_type, uri, content_hash),
        )


def _insert_chunk(conn, chunk_id: str, source_id: str, owner: str, seq: int = 0,
                  content: str = "restart the database connection pool") -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO knowledge_chunks
                (chunk_id, source_id, owner_user_id, seq, content, token_count, embedding)
            VALUES (%s, %s, %s, %s, %s, %s, %s::public.vector)
            """,
            (chunk_id, source_id, owner, seq, content, 7, _vector_literal()),
        )


class TestKnowledgeSchemaStructure:
    """Extension, tables, columns and verification on the isolated schema."""

    def test_vector_extension_installed(self, knowledge_schema):
        with knowledge_schema.cursor() as cur:
            cur.execute("SELECT extname, extnamespace::regnamespace::text FROM pg_extension WHERE extname = 'vector'")
            row = cur.fetchone()
        assert row is not None
        assert row[0] == "vector"
        # Extension is pinned to public so isolated schemas cannot drop it.
        assert row[1] == "public"

    def test_tables_and_columns_exist(self, knowledge_schema):
        for table in ("knowledge_sources", "knowledge_chunks"):
            assert table in EXPECTED_TABLES
        with knowledge_schema.cursor() as cur:
            cur.execute(
                """
                SELECT table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name IN ('knowledge_sources', 'knowledge_chunks')
                """
            )
            cols = {(r[0], r[1]) for r in cur.fetchall()}
        for col in EXPECTED_TABLES["knowledge_sources"]["columns"]:
            assert ("knowledge_sources", col) in cols
        for col in EXPECTED_TABLES["knowledge_chunks"]["columns"]:
            assert ("knowledge_chunks", col) in cols
        # Generated tsvector column is stored and populated.
        assert ("knowledge_chunks", "search") in cols

    def test_expected_indexes_exist(self, knowledge_schema):
        with knowledge_schema.cursor() as cur:
            cur.execute(
                "SELECT tablename, indexname FROM pg_indexes WHERE schemaname = current_schema()"
            )
            idx = {(r[0], r[1]) for r in cur.fetchall()}
        for table, names in (
            ("knowledge_sources", EXPECTED_TABLES["knowledge_sources"]["indexes"]),
            ("knowledge_chunks", EXPECTED_TABLES["knowledge_chunks"]["indexes"]),
        ):
            for name in names:
                assert (table, name) in idx, f"missing index {name} on {table}"

    def test_verify_schema_passes(self, knowledge_schema):
        report = verify_schema(knowledge_schema, raise_on_error=True)
        assert report.is_valid is True
        assert "knowledge_sources" in report.present_tables
        assert "knowledge_chunks" in report.present_tables

    def test_embedding_column_is_vector_384(self, knowledge_schema):
        with knowledge_schema.cursor() as cur:
            cur.execute(
                """
                SELECT format_type(a.atttypid, a.atttypmod)
                FROM pg_attribute a
                JOIN pg_class c ON c.oid = a.attrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema()
                  AND c.relname = 'knowledge_chunks'
                  AND a.attname = 'embedding'
                """
            )
            row = cur.fetchone()
        assert row is not None
        assert "vector" in row[0]
        assert "384" in row[0]


class TestKnowledgeOwnershipAndConstraints:
    """Composite FK ownership safety, cascade delete and uniqueness."""

    def test_valid_source_and_chunk_insert(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        _insert_source(knowledge_schema, "ksrc_1", "user_a")
        _insert_chunk(knowledge_schema, "kchk_1", "ksrc_1", "user_a", seq=0)
        with knowledge_schema.cursor() as cur:
            cur.execute("SELECT count(*) FROM knowledge_chunks WHERE source_id = 'ksrc_1'")
            assert cur.fetchone()[0] == 1
        knowledge_schema.rollback()

    def test_chunk_owner_mismatch_rejected(self, knowledge_schema):
        """A chunk owned by B cannot reference a source owned by A — the
        composite FK makes this impossible regardless of application code."""
        _insert_user(knowledge_schema, "user_a")
        _insert_user(knowledge_schema, "user_b")
        _insert_source(knowledge_schema, "ksrc_own", "user_a")
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            _insert_chunk(knowledge_schema, "kchk_bad", "ksrc_own", "user_b")
        knowledge_schema.rollback()

    def test_chunk_with_unknown_source_rejected(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            _insert_chunk(knowledge_schema, "kchk_orphan", "ksrc_missing", "user_a")
        knowledge_schema.rollback()

    def test_source_delete_cascades_chunks(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        _insert_source(knowledge_schema, "ksrc_cascade", "user_a")
        _insert_chunk(knowledge_schema, "kchk_c1", "ksrc_cascade", "user_a", seq=0)
        _insert_chunk(knowledge_schema, "kchk_c2", "ksrc_cascade", "user_a", seq=1)
        with knowledge_schema.cursor() as cur:
            cur.execute("DELETE FROM knowledge_sources WHERE source_id = 'ksrc_cascade'")
            cur.execute("SELECT count(*) FROM knowledge_chunks WHERE source_id = 'ksrc_cascade'")
            assert cur.fetchone()[0] == 0
        knowledge_schema.rollback()

    def test_duplicate_chunk_seq_rejected(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        _insert_source(knowledge_schema, "ksrc_seq", "user_a")
        _insert_chunk(knowledge_schema, "kchk_s1", "ksrc_seq", "user_a", seq=0)
        with pytest.raises(psycopg.errors.UniqueViolation):
            _insert_chunk(knowledge_schema, "kchk_s2", "ksrc_seq", "user_a", seq=0)
        knowledge_schema.rollback()

    def test_duplicate_source_uri_per_owner_rejected(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        _insert_source(knowledge_schema, "ksrc_u1", "user_a", uri="docs/a.md")
        with pytest.raises(psycopg.errors.UniqueViolation):
            _insert_source(knowledge_schema, "ksrc_u2", "user_a", uri="docs/a.md")
        knowledge_schema.rollback()

    def test_same_uri_allowed_for_different_owners(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        _insert_user(knowledge_schema, "user_b")
        _insert_source(knowledge_schema, "ksrc_o1", "user_a", uri="docs/shared.md")
        _insert_source(knowledge_schema, "ksrc_o2", "user_b", uri="docs/shared.md")
        with knowledge_schema.cursor() as cur:
            cur.execute("SELECT count(*) FROM knowledge_sources WHERE uri = 'docs/shared.md'")
            assert cur.fetchone()[0] == 2
        knowledge_schema.rollback()

    def test_source_requires_existing_user(self, knowledge_schema):
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            _insert_source(knowledge_schema, "ksrc_noowner", "ghost_user")
        knowledge_schema.rollback()

    def test_invalid_source_type_rejected(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        with pytest.raises(psycopg.errors.CheckViolation):
            _insert_source(knowledge_schema, "ksrc_badtype", "user_a", source_type="evil")
        knowledge_schema.rollback()


class TestKnowledgeSearchColumn:
    """Generated tsvector column feeds keyword retrieval later."""

    def test_tsvector_generated_and_queryable(self, knowledge_schema):
        _insert_user(knowledge_schema, "user_a")
        _insert_source(knowledge_schema, "ksrc_fts", "user_a")
        _insert_chunk(
            knowledge_schema, "kchk_fts", "ksrc_fts", "user_a",
            content="restart the database connection pool after failover",
        )
        with knowledge_schema.cursor() as cur:
            cur.execute(
                """
                SELECT count(*) FROM knowledge_chunks
                WHERE source_id = 'ksrc_fts'
                  AND search @@ plainto_tsquery('english', 'database failover')
                """
            )
            assert cur.fetchone()[0] == 1
        knowledge_schema.rollback()
