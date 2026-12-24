"""Mission 29.3.3 — live PostgreSQL tests for PostgresKnowledgeStore and
the ingestion service against a real database.

Runs against an isolated throwaway schema on ``SENTINEL_DATABASE_URL``
(local development uses port 5433) with all migrations applied, including
``009_knowledge_rag.sql`` and the pgvector extension. Uses a deterministic
fake embedding provider — no model download, no network.
"""

from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from core.domain.knowledge import EMBEDDING_DIMENSIONS, KnowledgeChunk, KnowledgeSource
from core.knowledge import (
    KnowledgeIngestionService,
    KnowledgeInputError,
    KnowledgeRetriever,
    KnowledgeSourceDeletedError,
    normalise_document,
)
from core.persistence.knowledge_store import (
    KnowledgeStoreError,
    PostgresKnowledgeStore,
    build_or_tsquery,
)
from core.persistence.schema import apply_migrations

from tests.test_knowledge_ingest import FakeEmbedder

PG_URL = os.getenv(
    "SENTINEL_DATABASE_URL",
    "postgresql://sentinel:sentinel_dev_password@localhost:5432/sentinel_db",
)
SQL_DIR = Path(__file__).resolve().parent.parent / "core" / "persistence" / "sql"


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
def knowledge_store():
    """Isolated schema + pool + store; users user_a/user_b pre-created."""
    schema = f"knowledge_store_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conn = psycopg.connect(PG_URL, options=f"-c search_path={schema}", connect_timeout=3)
    try:
        apply_migrations(conn, sql_dir=SQL_DIR)
        conn.commit()
    finally:
        conn.close()

    def _pin_search_path(conn):
        # psycopg_pool kwargs are unreliable in this version; pin the schema
        # per pooled connection instead (session-level SET persists).
        conn.execute(f'SET search_path TO "{schema}"')
        conn.commit()

    # psycopg_pool workers connect without an explicit connect_timeout,
    # which can hang on hosts where 'localhost' resolution stalls; pin a
    # bounded timeout in the conninfo itself.
    pool_conninfo = PG_URL + ("&" if "?" in PG_URL else "?") + "connect_timeout=5"
    pool = ConnectionPool(
        conninfo=pool_conninfo,
        configure=_pin_search_path,
        min_size=1,
        max_size=8,
        open=True,
    )
    store = PostgresKnowledgeStore(pool)
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("INSERT INTO users (user_id) VALUES ('user_a'), ('user_b')")
        c.commit()
    yield store
    store.close()
    pool.close()
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
    admin.close()


@pytest.fixture
def service(knowledge_store):
    return KnowledgeIngestionService(knowledge_store, FakeEmbedder())


def _ingest(service, **kw):
    args = dict(
        owner_user_id="user_a",
        source_type="doc",
        uri=f"docs/{uuid.uuid4().hex[:8]}.md",
        content=b"# Doc\n\nSome runbook content.\n",
    )
    args.update(kw)
    return service.ingest_document(**args)


def _vector(seed: float = 0.01):
    return [seed] * EMBEDDING_DIMENSIONS


def _source(owner="user_a", uri="docs/x.md", source_type="doc", h="a" * 64):
    return KnowledgeSource(
        source_id=f"ksrc_{uuid.uuid4().hex[:12]}",
        owner_user_id=owner,
        source_type=source_type,
        uri=uri,
        content_hash=h,
        status="active",
        metadata={},
    )


def _chunk(source_id, owner, seq, content="chunk text"):
    return KnowledgeChunk(
        chunk_id=f"kchk_{uuid.uuid4().hex[:12]}",
        source_id=source_id,
        owner_user_id=owner,
        seq=seq,
        content=content,
        token_count=3,
        embedding=_vector(0.01 + seq * 0.001),
        metadata={"seq": seq},
    )


class TestStoreBasics:
    def test_create_source_and_chunks(self, knowledge_store):
        src = _source(uri="docs/basic.md")
        chunks = [_chunk(src.source_id, "user_a", i, f"content {i}") for i in range(3)]
        res = knowledge_store.upsert_source(src, chunks)
        assert res.outcome == "created"
        assert res.chunk_count == 3

        loaded = knowledge_store.get_source("user_a", src.source_id)
        assert loaded is not None
        assert loaded.uri == "docs/basic.md"
        got = knowledge_store.get_chunks("user_a", src.source_id)
        assert [c.seq for c in got] == [0, 1, 2]
        assert all(len(c.embedding) == EMBEDDING_DIMENSIONS for c in got)
        assert got[0].content == "content 0"

    def test_find_source_by_uri_all_statuses(self, knowledge_store):
        src = _source(uri="docs/findme.md")
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])
        found = knowledge_store.find_source_by_uri("user_a", "doc", "docs/findme.md")
        assert found is not None and found.source_id == src.source_id
        assert knowledge_store.find_source_by_uri("user_b", "doc", "docs/findme.md") is None
        assert knowledge_store.find_source_by_uri("user_a", "runbook", "docs/findme.md") is None

    def test_upsert_unchanged_returns_noop(self, knowledge_store):
        src = _source(uri="docs/noop.md")
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])
        before = knowledge_store.get_source("user_a", src.source_id)
        res = knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0, "other")])
        assert res.outcome == "unchanged"
        after = knowledge_store.get_source("user_a", src.source_id)
        assert after.updated_at == before.updated_at
        # Chunks untouched.
        assert knowledge_store.get_chunks("user_a", src.source_id)[0].content == "chunk text"

    def test_upsert_changed_replaces_chunks(self, knowledge_store):
        src = _source(uri="docs/change.md")
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0, "old")])
        new_src = _source(uri="docs/change.md", h="b" * 64)
        res = knowledge_store.upsert_source(
            new_src, [_chunk("ignored", "user_a", 0, "new"), _chunk("ignored", "user_a", 1, "newer")]
        )
        assert res.outcome == "updated"
        assert res.source_id == src.source_id  # ID preserved
        got = knowledge_store.get_chunks("user_a", src.source_id)
        assert [c.content for c in got] == ["new", "newer"]
        # New chunk IDs were used, old ones gone.
        loaded = knowledge_store.get_source("user_a", src.source_id)
        assert loaded.content_hash == "b" * 64
        assert loaded.status == "active"

    def test_upsert_rejects_deleted_source(self, knowledge_store):
        src = _source(uri="docs/deleted.md")
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])
        with knowledge_store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE knowledge_sources SET status='deleted' WHERE source_id=%s",
                (src.source_id,),
            )
            conn.commit()
        with pytest.raises(KnowledgeSourceDeletedError):
            knowledge_store.upsert_source(
                _source(uri="docs/deleted.md", h="c" * 64),
                [_chunk("x", "user_a", 0)],
            )

    def test_upsert_rejects_chunk_owner_mismatch(self, knowledge_store):
        src = _source(owner="user_a", uri="docs/ownermix.md")
        bad = _chunk(src.source_id, "user_b", 0)
        with pytest.raises(KnowledgeStoreError):
            knowledge_store.upsert_source(src, [bad])

    def test_upsert_requires_chunks(self, knowledge_store):
        with pytest.raises(KnowledgeStoreError):
            knowledge_store.upsert_source(_source(uri="docs/empty.md"), [])

    def test_db_failure_rolls_back_everything(self, knowledge_store):
        """A chunk insert failing mid-transaction must leave the previous
        source row AND its chunks untouched."""
        src = _source(uri="docs/rollback.md")
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0, "keep me")])
        before = knowledge_store.get_source("user_a", src.source_id)

        # Bypass domain validation to inject a malformed vector: the DB
        # cast to vector(384) fails inside the transaction.
        bad_chunk = KnowledgeChunk.model_construct(
            chunk_id=f"kchk_{uuid.uuid4().hex[:12]}",
            source_id="whatever",
            owner_user_id="user_a",
            seq=0,
            content="bad",
            token_count=1,
            embedding=[0.1] * 10,  # wrong dims -> vector cast error
            metadata={},
            created_at="2024-01-01T00:00:00+00:00",
        )
        with pytest.raises(KnowledgeStoreError):
            knowledge_store.upsert_source(
                _source(uri="docs/rollback.md", h="d" * 64), [bad_chunk]
            )
        after = knowledge_store.get_source("user_a", src.source_id)
        assert after.content_hash == before.content_hash
        assert after.updated_at == before.updated_at
        chunks = knowledge_store.get_chunks("user_a", src.source_id)
        assert len(chunks) == 1 and chunks[0].content == "keep me"

    def test_delete_source_cascades_chunks(self, knowledge_store):
        src = _source(uri="docs/cascade.md")
        knowledge_store.upsert_source(
            src, [_chunk(src.source_id, "user_a", i) for i in range(3)]
        )
        assert knowledge_store.count_chunks("user_a", src.source_id) == 3
        assert knowledge_store.delete_source("user_a", src.source_id) is True
        assert knowledge_store.count_chunks("user_a", src.source_id) == 0
        assert knowledge_store.get_source("user_a", src.source_id) is None
        # Owner-scoped: wrong owner cannot delete or even see it.
        assert knowledge_store.delete_source("user_b", src.source_id) is False

    def test_delete_frees_uri_key_for_reingest(self, knowledge_store):
        """Mission 29.6.3 — hard delete releases the unique
        (owner, source_type, uri) key so the URI can be ingested anew."""
        uri = "docs/reingest.md"
        src1 = _source(uri=uri, h="a" * 64)
        knowledge_store.upsert_source(
            src1, [_chunk(src1.source_id, "user_a", 0)])
        assert knowledge_store.delete_source("user_a", src1.source_id) is True

        src2 = _source(uri=uri, h="b" * 64)
        res = knowledge_store.upsert_source(
            src2, [_chunk(src2.source_id, "user_a", 0)])
        assert res.outcome == "created"
        assert res.source_id == src2.source_id
        assert res.source_id != src1.source_id

    def test_delete_frees_source_and_chunk_quota(
            self, knowledge_store, monkeypatch):
        """Mission 29.6.3 — deletion decrements both quota counters."""
        import core.knowledge.limits as kl
        monkeypatch.setattr(kl, "MAX_SOURCES_PER_OWNER", 1)
        monkeypatch.setattr(kl, "MAX_CHUNKS_PER_OWNER", 2)
        owner = f"qd_{uuid.uuid4().hex[:8]}"
        _mk_user(knowledge_store, owner)
        src = _mk_source_row(knowledge_store, owner, nchunks=2)

        # At both limits: a second source is rejected.
        with pytest.raises(KnowledgeQuotaExceededError):
            _mk_source_row(knowledge_store, owner, nchunks=1)

        # After delete both quotas have room again.
        assert knowledge_store.delete_source(owner, src.source_id) is True
        _mk_source_row(knowledge_store, owner, nchunks=1)
        _, total = knowledge_store.list_sources(owner)
        assert total == 1


class TestMetadataRefresh:
    """Mission 29.3.4 — provenance refresh on unchanged content."""

    def test_same_hash_new_metadata_refreshes_without_chunk_rewrite(
        self, knowledge_store
    ):
        src = _source(uri="docs/meta.md", h="e" * 64)
        src = src.model_copy(update={"metadata": {"commit_sha": "old"}})
        chunks = [
            _chunk(src.source_id, "user_a", i, f"keep {i}") for i in range(3)
        ]
        knowledge_store.upsert_source(src, chunks)
        before_chunks = knowledge_store.get_chunks("user_a", src.source_id)
        before = knowledge_store.get_source("user_a", src.source_id)

        import time

        time.sleep(0.02)  # ensure NOW() differs between transactions
        new_src = src.model_copy(
            update={"metadata": {"commit_sha": "new", "requested_ref": "main"}}
        )
        res = knowledge_store.upsert_source(new_src, chunks)
        assert res.outcome == "metadata_refreshed"
        assert res.source_id == src.source_id
        assert res.chunk_count == 3

        after = knowledge_store.get_source("user_a", src.source_id)
        assert after.metadata["commit_sha"] == "new"
        assert after.content_hash == "e" * 64
        assert after.status == "active"
        # updated_at bumped, chunks and embeddings byte-identical.
        assert after.updated_at != before.updated_at
        after_chunks = knowledge_store.get_chunks("user_a", src.source_id)
        assert [c.chunk_id for c in after_chunks] == [
            c.chunk_id for c in before_chunks
        ]
        assert [c.embedding for c in after_chunks] == [
            c.embedding for c in before_chunks
        ]
        assert [c.content for c in after_chunks] == [
            c.content for c in before_chunks
        ]

    def test_same_hash_equivalent_metadata_is_pure_noop(self, knowledge_store):
        src = _source(uri="docs/meta-noop.md", h="f" * 64)
        src = src.model_copy(update={"metadata": {"a": 1, "b": {"x": [1, 2]}}})
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])
        before = knowledge_store.get_source("user_a", src.source_id)
        # Key order differs; JSONB + dict equality treats it as equivalent.
        equiv = src.model_copy(
            update={"metadata": {"b": {"x": [1, 2]}, "a": 1}}
        )
        res = knowledge_store.upsert_source(equiv, [_chunk("x", "user_a", 0)])
        assert res.outcome == "unchanged"
        after = knowledge_store.get_source("user_a", src.source_id)
        assert after.updated_at == before.updated_at

    def test_refresh_source_metadata_direct(self, knowledge_store):
        src = _source(uri="docs/refresh.md", h="1" * 64)
        src = src.model_copy(update={"metadata": {"v": 1}})
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])

        # Equivalent metadata: no-op.
        assert (
            knowledge_store.refresh_source_metadata(
                "user_a", "doc", "docs/refresh.md", {"v": 1}
            )
            == "unchanged"
        )
        # Different metadata: refresh.
        assert (
            knowledge_store.refresh_source_metadata(
                "user_a", "doc", "docs/refresh.md", {"v": 2}
            )
            == "metadata_refreshed"
        )
        loaded = knowledge_store.get_source("user_a", src.source_id)
        assert loaded.metadata == {"v": 2}
        # Missing source -> None; wrong owner -> None.
        assert (
            knowledge_store.refresh_source_metadata(
                "user_a", "doc", "docs/nonexistent.md", {"v": 3}
            )
            is None
        )
        assert (
            knowledge_store.refresh_source_metadata(
                "user_b", "doc", "docs/refresh.md", {"v": 3}
            )
            is None
        )

    def test_refresh_source_metadata_hash_guard(self, knowledge_store):
        src = _source(uri="docs/hashguard.md", h="2" * 64)
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])
        # Simulate a concurrent content update changing the hash.
        with knowledge_store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE knowledge_sources SET content_hash=%s WHERE source_id=%s",
                ("9" * 64, src.source_id),
            )
            conn.commit()
        res = knowledge_store.refresh_source_metadata(
            "user_a",
            "doc",
            "docs/hashguard.md",
            {"v": 9},
            expected_content_hash="2" * 64,
        )
        assert res == "conflict"
        loaded = knowledge_store.get_source("user_a", src.source_id)
        assert loaded.metadata == {}  # untouched

    def test_refresh_source_metadata_rejects_deleted(self, knowledge_store):
        src = _source(uri="docs/refreshdel.md", h="3" * 64)
        knowledge_store.upsert_source(src, [_chunk(src.source_id, "user_a", 0)])
        with knowledge_store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE knowledge_sources SET status='deleted' WHERE source_id=%s",
                (src.source_id,),
            )
            conn.commit()
        with pytest.raises(KnowledgeSourceDeletedError):
            knowledge_store.refresh_source_metadata(
                "user_a", "doc", "docs/refreshdel.md", {"v": 1}
            )

    def test_metadata_refresh_is_owner_scoped(self, knowledge_store):
        """user_b refreshing user_a's URI creates nothing and touches nothing."""
        sa = _source(owner="user_a", uri="docs/ownermeta.md", h="4" * 64)
        sa = sa.model_copy(update={"metadata": {"owner": "a"}})
        knowledge_store.upsert_source(sa, [_chunk(sa.source_id, "user_a", 0)])
        res = knowledge_store.refresh_source_metadata(
            "user_b", "doc", "docs/ownermeta.md", {"owner": "b"}
        )
        assert res is None
        loaded = knowledge_store.get_source("user_a", sa.source_id)
        assert loaded.metadata == {"owner": "a"}


class TestOrTsqueryBuilder:
    """Mission 29.7.x — pure-function tests for the keyword tsquery builder."""

    def test_terms_or_joined_lowercased(self):
        assert build_or_tsquery("Postgres FAILOVER drill") == (
            "'postgres' | 'failover' | 'drill'"
        )

    def test_dedupes_preserving_order(self):
        assert build_or_tsquery("alpha beta alpha gamma beta") == (
            "'alpha' | 'beta' | 'gamma'"
        )

    def test_reserved_words_are_quoted_literals(self):
        # 'and'/'or'/'not' must not act as tsquery operators.
        assert build_or_tsquery("and or not") == "'and' | 'or' | 'not'"

    def test_single_char_and_empty_terms_dropped(self):
        assert build_or_tsquery("a I x9 --- 42 ok") == "'x9' | '42' | 'ok'"

    def test_no_usable_terms_returns_empty(self):
        for bad in ("", "   ", "!!! ??? ---", "a b c"):
            assert build_or_tsquery(bad) == ""

    def test_term_cap(self):
        query = " ".join(f"term{i:03d}" for i in range(100))
        terms = build_or_tsquery(query).split(" | ")
        assert len(terms) == 64


class TestHybridRetrieval:
    """Mission 29.4.1 — live PostgreSQL hybrid search tests."""

    @pytest.fixture
    def retriever(self, knowledge_store):
        return KnowledgeRetriever(knowledge_store, FakeEmbedder())

    def _ingest_doc(self, service, owner="user_a", uri=None, content=None,
                    source_type="doc", metadata=None):
        return service.ingest_document(
            owner_user_id=owner,
            source_type=source_type,
            uri=uri or f"docs/{uuid.uuid4().hex[:8]}.md",
            content=content if content is not None else b"# Doc\n\ncontent\n",
            metadata=metadata,
        )

    def test_keyword_exact_match(self, service, retriever, knowledge_store):
        uri = "runbooks/zephyr-recovery.md"
        self._ingest_doc(
            service, uri=uri, source_type="runbook",
            content=b"# Zephyr\n\nUse the zephyrquixotic failover drill.\n",
        )
        res = retriever.search(
            owner_user_id="user_a",
            query="zephyrquixotic failover drill",
            top_k=5,
        )
        assert res.keyword_count >= 1
        uris = [h.uri for h in res.hits]
        assert uri in uris
        hit = next(h for h in res.hits if h.uri == uri)
        assert hit.keyword_rank is not None
        assert hit.keyword_score is not None
        assert hit.content
        assert hit.source_type == "runbook"

    def test_semantic_arm_returns_ranked_candidates(
        self, service, retriever
    ):
        self._ingest_doc(service, content=b"# Alpha\n\nsome unique text here\n")
        res = retriever.search(
            owner_user_id="user_a", query="anything at all", top_k=5
        )
        # FakeEmbedder produces deterministic non-zero vectors; the semantic
        # arm must return candidates with distances for an active corpus.
        assert res.semantic_count >= 1
        assert any(h.semantic_distance is not None for h in res.hits)
        assert all(h.rank >= 1 for h in res.hits)

    def test_owner_isolation(self, service, retriever):
        self._ingest_doc(
            service, owner="user_a", uri="docs/a-secret.md",
            content=b"# Secret\n\ntopsecretkeyword here\n",
        )
        res_b = retriever.search(
            owner_user_id="user_b", query="topsecretkeyword", top_k=5
        )
        assert all("a-secret" not in h.uri for h in res_b.hits)
        assert res_b.semantic_count == 0 and res_b.keyword_count == 0
        res_a = retriever.search(
            owner_user_id="user_a", query="topsecretkeyword", top_k=5
        )
        assert any("a-secret" in h.uri for h in res_a.hits)

    def test_stale_and_deleted_excluded(self, service, retriever,
                                        knowledge_store):
        r1 = self._ingest_doc(
            service, uri="docs/stale-src.md",
            content=b"# S\n\nstaleuniqueterm\n",
        )
        r2 = self._ingest_doc(
            service, uri="docs/del-src.md",
            content=b"# D\n\ndeleteuniqueterm\n",
        )
        for rid, status in ((r1.source_id, "stale"), (r2.source_id, "deleted")):
            with knowledge_store.pool.connection() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE knowledge_sources SET status=%s WHERE source_id=%s",
                    (status, rid),
                )
                conn.commit()
        res = retriever.search(
            owner_user_id="user_a",
            query="staleuniqueterm deleteuniqueterm",
            top_k=10,
        )
        uris = {h.uri for h in res.hits}
        assert "docs/stale-src.md" not in uris
        assert "docs/del-src.md" not in uris

    def test_active_source_included(self, service, retriever):
        self._ingest_doc(
            service, uri="docs/active-src.md",
            content=b"# A\n\nactiveuniqueterm\n",
        )
        res = retriever.search(
            owner_user_id="user_a", query="activeuniqueterm", top_k=5
        )
        assert any(h.uri == "docs/active-src.md" for h in res.hits)

    def test_keyword_or_recalls_partial_term_match(
        self, service, retriever
    ):
        # OR semantics: a doc matching only some query terms must still be
        # recalled (AND semantics — the previous websearch_to_tsquery —
        # required every term and collapsed recall on natural-language
        # queries; v2 benchmark: keyword nDCG@5 0.273 AND vs 0.729 OR).
        uri = "runbooks/or-match.md"
        self._ingest_doc(
            service, uri=uri, source_type="runbook",
            content=b"# Or\n\nThe zephyrquixotic drill restores quorum.\n",
        )
        res = retriever.search(
            owner_user_id="user_a",
            query="zephyrquixotic completelyunmatchedtoken drill",
            top_k=5,
        )
        assert res.keyword_count >= 1
        assert any(h.uri == uri for h in res.hits)

    def test_keyword_no_term_overlap_returns_no_candidates(
        self, service, retriever
    ):
        self._ingest_doc(service, content=b"# N\n\nplain content\n")
        res = retriever.search(
            owner_user_id="user_a",
            query="zzznomatchone zzznomatchtwo", top_k=5
        )
        assert res.keyword_count == 0

    def test_punctuation_only_query_no_keyword_candidates(
        self, service, retriever
    ):
        self._ingest_doc(service, content=b"# P\n\nplain content\n")
        res = retriever.search(
            owner_user_id="user_a", query="!!! ??? ---", top_k=5
        )
        assert res.keyword_count == 0
        # Semantic arm still runs (query embeds fine).
        assert res.semantic_count >= 1

    def test_empty_query_rejected_before_db(self, retriever):
        for bad in ("", "   ", None, 42):
            with pytest.raises(KnowledgeInputError):
                retriever.search(owner_user_id="user_a", query=bad, top_k=5)

    def test_github_provenance_in_hit(self, knowledge_store):
        svc = KnowledgeIngestionService(
            knowledge_store, FakeEmbedder(),
            source_types=["doc", "runbook", "github_doc"],
        )
        svc.ingest_document(
            owner_user_id="user_a",
            source_type="github_doc",
            uri="github/octo/demo/docs/recovery.md",
            content=b"# Recovery\n\nfailover steps\n",
            metadata={
                "commit_sha": "deadbeef" * 5,
                "repo_full_name": "octo/demo",
                "blob_url": "https://github.com/octo/demo/blob/x",
                "path": "docs/recovery.md",
                "file_sha": "fsha1",
                "requested_ref": "main",
                "connection_id": "conn_9",
            },
        )
        retriever = KnowledgeRetriever(knowledge_store, FakeEmbedder())
        res = retriever.search(
            owner_user_id="user_a", query="failover steps", top_k=5
        )
        hit = next(
            (h for h in res.hits if "github/octo/demo" in h.uri), None
        )
        assert hit is not None
        assert hit.commit_sha == "deadbeef" * 5
        assert hit.repo_full_name == "octo/demo"
        assert hit.connection_id == "conn_9"
        assert hit.requested_ref == "main"

    def test_deterministic_ordering(self, service, retriever):
        for i in range(3):
            self._ingest_doc(
                service, uri=f"docs/det-{i}.md",
                content=f"# D{i}\n\ndetunique{i} shareddetterm\n".encode(),
            )
        r1 = retriever.search(
            owner_user_id="user_a", query="shareddetterm", top_k=5
        )
        r2 = retriever.search(
            owner_user_id="user_a", query="shareddetterm", top_k=5
        )
        assert [h.chunk_id for h in r1.hits] == [h.chunk_id for h in r2.hits]
        assert [h.rrf_score for h in r1.hits] == [
            h.rrf_score for h in r2.hits
        ]

    def test_rrf_scores_in_live_hits(self, service, retriever):
        self._ingest_doc(
            service, uri="docs/hybrid.md",
            content=b"# H\n\nhybridtermone hybridtermtwo\n",
        )
        res = retriever.search(
            owner_user_id="user_a",
            query="hybridtermone hybridtermtwo",
            top_k=5,
        )
        assert res.hits
        # Every hit has a positive RRF score and 1-based rank.
        for h in res.hits:
            assert h.rrf_score > 0
            assert h.rank >= 1


class TestOwnerIsolation:
    def test_same_uri_two_owners_isolated(self, knowledge_store):
        uri = "docs/isolated.md"
        sa = _source(owner="user_a", uri=uri)
        sb = _source(owner="user_b", uri=uri)
        knowledge_store.upsert_source(sa, [_chunk(sa.source_id, "user_a", 0, "A")])
        knowledge_store.upsert_source(sb, [_chunk(sb.source_id, "user_b", 0, "B")])
        assert knowledge_store.get_chunks("user_a", sa.source_id)[0].content == "A"
        assert knowledge_store.get_chunks("user_b", sb.source_id)[0].content == "B"
        # A cannot read B's source by id.
        assert knowledge_store.get_source("user_a", sb.source_id) is None
        assert knowledge_store.get_chunks("user_a", sb.source_id) == []
        assert knowledge_store.count_chunks("user_a", sb.source_id) == 0

    def test_owner_cannot_replace_other_owners_chunks(self, knowledge_store):
        sb = _source(owner="user_b", uri="docs/b-only.md")
        knowledge_store.upsert_source(sb, [_chunk(sb.source_id, "user_b", 0, "B")])
        # A attempts upsert keyed to B's URI but as owner A — creates a
        # *separate* A-owned source; B's data untouched.
        sa = _source(owner="user_a", uri="docs/b-only.md")
        knowledge_store.upsert_source(sa, [_chunk(sa.source_id, "user_a", 0, "A")])
        assert knowledge_store.get_chunks("user_b", sb.source_id)[0].content == "B"

    def test_chunk_owner_mismatch_impossible_via_fk(self, knowledge_store):
        """Even bypassing the store, the composite FK rejects cross-owner
        chunks (already proven in test_knowledge_schema; re-asserted here
        through the store's own guard)."""
        src = _source(owner="user_a", uri="docs/fk.md")
        bad = _chunk(src.source_id, "user_b", 0)
        with pytest.raises(KnowledgeStoreError):
            knowledge_store.upsert_source(src, [bad])


class TestConcurrentIngestion:
    def test_concurrent_same_source_serialises(self, knowledge_store):
        uri = "docs/race.md"
        results = []
        errors = []

        def worker(content: bytes):
            try:
                results.append(
                    KnowledgeIngestionService(
                        knowledge_store, FakeEmbedder()
                    ).ingest_document(
                        owner_user_id="user_a",
                        source_type="doc",
                        uri=uri,
                        content=content,
                    )
                )
            except Exception as e:
                errors.append(e)

        threads = [
            threading.Thread(target=worker, args=(b"alpha content\n",)),
            threading.Thread(target=worker, args=(b"beta content\n",)),
            threading.Thread(target=worker, args=(b"alpha content\n",)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent ingestion raised: {errors}"
        assert len(results) == 3
        assert {r.outcome for r in results} <= {"created", "updated", "unchanged"}
        src = knowledge_store.find_source_by_uri("user_a", "doc", uri)
        assert src is not None
        chunks = knowledge_store.get_chunks("user_a", src.source_id)
        assert len(chunks) == knowledge_store.count_chunks("user_a", src.source_id)
        # No duplicate chunk seqs.
        assert len({c.seq for c in chunks}) == len(chunks)


class TestServiceIntegration:
    def test_ingest_doc_and_runbook(self, service):
        r1 = _ingest(service, source_type="doc", uri="docs/a.md")
        r2 = _ingest(service, source_type="runbook", uri="runbooks/b.md")
        assert r1.outcome == "created" and r2.outcome == "created"
        assert r1.source_status == "active"

    def test_ingested_chunks_roundtrip(self, service, knowledge_store):
        content = (
            "# Runbook\n\n"
            "## Steps\n\n"
            "1. check the pool\n2. restart it\n\n"
            "```\nrestart pool\n```\n"
        )
        res = service.ingest_document(
            owner_user_id="user_a",
            source_type="runbook",
            uri="runbooks/pg.md",
            content=content.encode(),
        )
        chunks = knowledge_store.get_chunks("user_a", res.source_id)
        doc = normalise_document(content)
        assert "".join(c.content for c in chunks) == doc.text
        assert all(len(c.embedding) == EMBEDDING_DIMENSIONS for c in chunks)
        assert all(c.token_count > 0 for c in chunks)  # FakeEmbedder counts
        # Chunks carry provenance metadata.
        assert all("heading_path" in c.metadata for c in chunks)
        assert all("start_line" in c.metadata for c in chunks)

    def test_unchanged_ingest_skips_embedding(self, knowledge_store):
        embedder = FakeEmbedder()
        svc = KnowledgeIngestionService(knowledge_store, embedder)
        content = b"# Same\n\nidentical body\n"
        r1 = svc.ingest_document(
            owner_user_id="user_a", source_type="doc",
            uri="docs/same.md", content=content,
        )
        calls = len(embedder.calls)
        r2 = svc.ingest_document(
            owner_user_id="user_a", source_type="doc",
            uri="docs/same.md", content=content,
        )
        assert r2.outcome == "unchanged" and r2.source_id == r1.source_id
        assert len(embedder.calls) == calls

    def test_changed_ingest_replaces_atomically(self, service, knowledge_store):
        uri = "docs/atomic.md"
        r1 = service.ingest_document(
            owner_user_id="user_a", source_type="doc", uri=uri,
            content=b"first version\n",
        )
        r2 = service.ingest_document(
            owner_user_id="user_a", source_type="doc", uri=uri,
            content=b"second version, different\n",
        )
        assert r2.outcome == "updated" and r2.source_id == r1.source_id
        chunks = knowledge_store.get_chunks("user_a", r1.source_id)
        joined = "".join(c.content for c in chunks)
        assert "second version" in joined and "first version" not in joined

    def test_embedding_failure_preserves_pg_data(self, knowledge_store):
        uri = "docs/embedfail.md"
        svc_ok = KnowledgeIngestionService(knowledge_store, FakeEmbedder())
        r1 = svc_ok.ingest_document(
            owner_user_id="user_a", source_type="doc", uri=uri,
            content=b"good content\n",
        )
        before = knowledge_store.get_chunks("user_a", r1.source_id)
        svc_bad = KnowledgeIngestionService(
            knowledge_store, FakeEmbedder(fail_on_call=1)
        )
        with pytest.raises(Exception):
            svc_bad.ingest_document(
                owner_user_id="user_a", source_type="doc", uri=uri,
                content=b"changed content\n",
            )
        src = knowledge_store.find_source_by_uri("user_a", "doc", uri)
        assert src.content_hash == r1.content_hash
        after = knowledge_store.get_chunks("user_a", r1.source_id)
        assert [c.chunk_id for c in after] == [c.chunk_id for c in before]

    def test_no_filesystem_or_network_access(self, service):
        """URI is never resolved: a uri that looks like a path still only
        stores the identifier; content comes from the caller."""
        res = _ingest(service, uri="docs/not/a/real/path.md")
        assert res.outcome == "created"

    def test_chunk_sequence_integrity(self, service, knowledge_store):
        content = "\n\n".join(f"block {i} " + "word " * 100 for i in range(8))
        res = service.ingest_document(
            owner_user_id="user_a", source_type="doc",
            uri="docs/seq.md", content=content.encode(),
        )
        chunks = knowledge_store.get_chunks("user_a", res.source_id)
        assert [c.seq for c in chunks] == list(range(len(chunks)))
        assert "".join(c.content for c in chunks) == normalise_document(
            content
        ).text


# ---------------------------------------------------------------------------
# Mission 29.6.1 — owner-scoped source listing
# ---------------------------------------------------------------------------


def _mk_user(store, name: str) -> None:
    with store.pool.connection() as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO users (user_id) VALUES (%s)", (name,))
        conn.commit()


def _mk_source_row(store, owner: str, *, source_type: str = "doc",
                   status: str = "active", nchunks: int = 1):
    """Insert one source + chunks directly; returns the KnowledgeSource."""
    src = _source(
        owner=owner,
        uri=f"{source_type}s/{uuid.uuid4().hex[:10]}.md",
        source_type=source_type,
    )
    store.upsert_source(
        src, [_chunk(src.source_id, owner, i) for i in range(nchunks)]
    )
    if status != "active":
        with store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE knowledge_sources SET status=%s WHERE source_id=%s",
                (status, src.source_id),
            )
            conn.commit()
    return src


class TestListSources:
    def test_owner_scoped_listing_with_chunk_counts(self, knowledge_store):
        owner = f"lu_{uuid.uuid4().hex[:8]}"
        _mk_user(knowledge_store, owner)
        other = f"lu_{uuid.uuid4().hex[:8]}"
        _mk_user(knowledge_store, other)
        s1 = _mk_source_row(knowledge_store, owner, nchunks=3)
        s2 = _mk_source_row(knowledge_store, owner, nchunks=1)
        _mk_source_row(knowledge_store, other, nchunks=7)

        items, total = knowledge_store.list_sources(owner)
        assert total == 2
        assert {i.source.source_id for i in items} == {s1.source_id, s2.source_id}
        counts = {i.source.source_id: i.chunk_count for i in items}
        assert counts[s1.source_id] == 3
        assert counts[s2.source_id] == 1
        # The other owner's source is invisible.
        assert all(i.source.owner_user_id == owner for i in items)

    def test_status_and_type_filters(self, knowledge_store):
        owner = f"lu_{uuid.uuid4().hex[:8]}"
        _mk_user(knowledge_store, owner)
        active_doc = _mk_source_row(knowledge_store, owner, source_type="doc")
        stale_doc = _mk_source_row(
            knowledge_store, owner, source_type="doc", status="stale"
        )
        deleted_doc = _mk_source_row(
            knowledge_store, owner, source_type="doc", status="deleted"
        )
        runbook = _mk_source_row(
            knowledge_store, owner, source_type="runbook"
        )

        items, total = knowledge_store.list_sources(owner, status="stale")
        assert total == 1 and items[0].source.source_id == stale_doc.source_id

        items, total = knowledge_store.list_sources(owner, status="deleted")
        assert total == 1 and items[0].source.source_id == deleted_doc.source_id

        items, total = knowledge_store.list_sources(owner, source_type="runbook")
        assert total == 1 and items[0].source.source_id == runbook.source_id

        items, total = knowledge_store.list_sources(
            owner, status="active", source_type="doc"
        )
        ids = {i.source.source_id for i in items}
        assert ids == {active_doc.source_id}

        # No filters: everything for this owner.
        _, total_all = knowledge_store.list_sources(owner)
        assert total_all == 4

    def test_pagination_total_and_stable_ordering(self, knowledge_store):
        owner = f"lu_{uuid.uuid4().hex[:8]}"
        _mk_user(knowledge_store, owner)
        created = [
            _mk_source_row(knowledge_store, owner) for _ in range(5)
        ]
        items, total = knowledge_store.list_sources(owner, limit=2, offset=0)
        assert total == 5 and len(items) == 2
        keys = [(i.source.created_at, i.source.source_id) for i in items]
        assert keys == sorted(keys, reverse=True)

        page2, _ = knowledge_store.list_sources(owner, limit=2, offset=2)
        page3, _ = knowledge_store.list_sources(owner, limit=2, offset=4)
        seen = [i.source.source_id for i in items + page2 + page3]
        assert len(set(seen)) == 5
        assert set(seen) == {s.source_id for s in created}

        empty, total_empty = knowledge_store.list_sources(owner, limit=2, offset=10)
        assert empty == [] and total_empty == 5

        # Ordering is deterministic across calls even when timestamps tie.
        again, _ = knowledge_store.list_sources(owner, limit=5)
        assert [i.source.source_id for i in again] == [
            i.source.source_id for i in
            knowledge_store.list_sources(owner, limit=5)[0]
        ]

    def test_empty_owner_returns_empty(self, knowledge_store):
        owner = f"lu_{uuid.uuid4().hex[:8]}"
        _mk_user(knowledge_store, owner)
        items, total = knowledge_store.list_sources(owner)
        assert items == [] and total == 0

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"limit": 0}, {"limit": 201}, {"limit": -1}, {"limit": True},
            {"limit": "10"}, {"offset": -1}, {"offset": 1_000_001},
            {"offset": True}, {"status": "bogus"}, {"source_type": "bogus"},
        ],
    )
    def test_invalid_arguments_rejected(self, knowledge_store, kwargs):
        with pytest.raises(KnowledgeStoreError):
            knowledge_store.list_sources("user_a", **kwargs)


# ---------------------------------------------------------------------------
# Mission 29.6.2 — per-owner quotas (enforced inside upsert_source txn)
# ---------------------------------------------------------------------------

import core.knowledge.limits as _knowledge_limits
from core.knowledge import KnowledgeQuotaExceededError


def _quota_owner(store, prefix="quota"):
    owner = f"{prefix}_{uuid.uuid4().hex[:8]}"
    _mk_user(store, owner)
    return owner


class TestQuotas:
    def test_source_quota_enforced_and_rolled_back(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 2)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 10_000)
        owner = _quota_owner(knowledge_store)
        _mk_source_row(knowledge_store, owner)
        _mk_source_row(knowledge_store, owner)

        with pytest.raises(KnowledgeQuotaExceededError):
            _mk_source_row(knowledge_store, owner)

        # Rejected insert rolled back: still exactly two sources.
        _, total = knowledge_store.list_sources(owner)
        assert total == 2

    def test_refresh_at_source_limit_allowed(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 1)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 10_000)
        owner = _quota_owner(knowledge_store)
        src = _mk_source_row(knowledge_store, owner, nchunks=1)

        # Same (owner, type, uri) with changed content → update path, no
        # new source row, so the source quota does not apply.
        updated = _source(owner=owner, uri=src.uri, source_type=src.source_type,
                          h="b" * 64)
        res = knowledge_store.upsert_source(
            updated, [_chunk(updated.source_id, owner, 0)])
        assert res.outcome == "updated"
        _, total = knowledge_store.list_sources(owner)
        assert total == 1

    def test_chunk_quota_counts_replacement_not_double(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 100)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 3)
        owner = _quota_owner(knowledge_store)
        src_a = _mk_source_row(knowledge_store, owner, nchunks=2)
        _mk_source_row(knowledge_store, owner, nchunks=1)

        # Refresh A with 2 chunks: post-delete owner count is 1, +2 = 3 → ok.
        same_hash_refresh = _source(
            owner=owner, uri=src_a.uri, source_type=src_a.source_type,
            h="c" * 64)
        res = knowledge_store.upsert_source(
            same_hash_refresh,
            [_chunk(same_hash_refresh.source_id, owner, i) for i in range(2)])
        assert res.outcome == "updated"
        assert knowledge_store.count_chunks(owner, src_a.source_id) == 2

        # Refresh A with 4 chunks: 1 remaining + 4 = 5 > 3 → rejected,
        # previous valid chunks preserved.
        big_refresh = _source(
            owner=owner, uri=src_a.uri, source_type=src_a.source_type,
            h="d" * 64)
        with pytest.raises(KnowledgeQuotaExceededError):
            knowledge_store.upsert_source(
                big_refresh,
                [_chunk(big_refresh.source_id, owner, i) for i in range(4)])
        assert knowledge_store.count_chunks(owner, src_a.source_id) == 2
        stored = knowledge_store.get_source(owner, src_a.source_id)
        assert stored.content_hash == "c" * 64

    def test_chunk_quota_blocks_new_source(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 100)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 2)
        owner = _quota_owner(knowledge_store)
        _mk_source_row(knowledge_store, owner, nchunks=2)

        with pytest.raises(KnowledgeQuotaExceededError):
            _mk_source_row(knowledge_store, owner, nchunks=1)
        _, total = knowledge_store.list_sources(owner)
        assert total == 1

    def test_quota_is_owner_scoped(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 1)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 2)
        owner_a = _quota_owner(knowledge_store, "qa")
        owner_b = _quota_owner(knowledge_store, "qb")
        _mk_source_row(knowledge_store, owner_a, nchunks=2)
        with pytest.raises(KnowledgeQuotaExceededError):
            _mk_source_row(knowledge_store, owner_a, nchunks=1)
        # Owner B unaffected by A's exhausted quota.
        _mk_source_row(knowledge_store, owner_b, nchunks=1)
        _, total_b = knowledge_store.list_sources(owner_b)
        assert total_b == 1

    def test_deleted_sources_do_not_consume_quota(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 1)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 100)
        owner = _quota_owner(knowledge_store)
        src = _mk_source_row(knowledge_store, owner)
        with knowledge_store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE knowledge_sources SET status='deleted' "
                "WHERE source_id=%s",
                (src.source_id,))
            conn.commit()
        # Deleted row frees the non-deleted quota slot.
        _mk_source_row(knowledge_store, owner)
        _, total = knowledge_store.list_sources(owner)
        assert total == 2  # listing includes deleted rows

    def test_concurrent_ingests_cannot_exceed_source_quota(
            self, knowledge_store, monkeypatch):
        monkeypatch.setattr(_knowledge_limits, "MAX_SOURCES_PER_OWNER", 1)
        monkeypatch.setattr(_knowledge_limits, "MAX_CHUNKS_PER_OWNER", 10_000)
        owner = _quota_owner(knowledge_store, "qc")
        results, errors = [], []
        barrier = threading.Barrier(2)

        def worker(i: int):
            src = _source(owner=owner, uri=f"docs/race-{i}.md")
            try:
                barrier.wait(timeout=10)
                results.append(knowledge_store.upsert_source(
                    src, [_chunk(src.source_id, owner, 0)]))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert len(results) == 1, f"expected exactly one winner: {results} {errors}"
        assert len(errors) == 1
        assert isinstance(errors[0], KnowledgeQuotaExceededError)
        _, total = knowledge_store.list_sources(owner)
        assert total == 1
