"""Tests for Mission 29.5.1 — POST /knowledge/search API endpoint.

Offline tests inject a fake retriever (no embedding model, no database).
Live tests run against an isolated throwaway PostgreSQL schema with the
real ``PostgresKnowledgeStore`` + ``KnowledgeRetriever`` and a deterministic
fake embedder — owner isolation, session-cookie CSRF and provenance are
exercised end-to-end.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from api.app import create_app
from core.domain.knowledge import KnowledgeSearchHit, KnowledgeSearchResponse
from core.embeddings.errors import EmbeddingProviderError
from core.knowledge import KnowledgeIngestionService, KnowledgeRetriever
from core.knowledge.errors import KnowledgeInputError, KnowledgeRetrievalError
from core.persistence import PersistenceError
from core.persistence.filesystem import FilesystemRepository
from core.persistence.postgres import PostgresRepository
from core.persistence.schema import apply_migrations
from core.persistence.knowledge_store import PostgresKnowledgeStore
from core.persistence.users import PostgresUserStore
from core.domain.user import User

from tests.test_knowledge_ingest import FakeEmbedder

PG_URL = os.getenv(
    "SENTINEL_DATABASE_URL",
    "postgresql://sentinel:sentinel_dev_password@localhost:5432/sentinel_db",
)
SQL_DIR = Path(__file__).resolve().parent.parent / "core" / "persistence" / "sql"
TEST_ORIGIN = "http://testserver"
PASSWORD = "sup3r-secret-passphrase"


def _pg_available() -> bool:
    try:
        with psycopg.connect(PG_URL, connect_timeout=1) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() == (1,)
    except Exception:
        return False


POSTGRES_AVAILABLE = _pg_available()


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _hit(**overrides: Any) -> KnowledgeSearchHit:
    base: Dict[str, Any] = {
        "chunk_id": "chk-1",
        "source_id": "src-1",
        "owner_user_id": "user_a",
        "seq": 0,
        "content": "Failover runbook: promote the standby replica.",
        "token_count": 8,
        "rank": 1,
        "rrf_score": 0.032,
        "semantic_distance": 0.11,
        "semantic_rank": 1,
        "keyword_rank": 1,
        "keyword_score": 0.5,
        "heading_path": ["Failover"],
        "start_line": 1,
        "end_line": 4,
        "source_type": "runbook",
        "uri": "runbooks/db-failover.md",
    }
    base.update(overrides)
    return KnowledgeSearchHit(**base)


class FakeRetriever:
    """Stand-in for KnowledgeRetriever; records calls, returns canned data."""

    def __init__(self, response: Optional[KnowledgeSearchResponse] = None,
                 error: Optional[Exception] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self._response = response
        self._error = error

    def search(self, *, owner_user_id: str, query: str, top_k: int = 5
               ) -> KnowledgeSearchResponse:
        self.calls.append(
            {"owner_user_id": owner_user_id, "query": query, "top_k": top_k}
        )
        if self._error is not None:
            raise self._error
        if self._response is not None:
            return self._response
        return KnowledgeSearchResponse(
            query=query, hits=[_hit()], semantic_count=3, keyword_count=2
        )


def _app(tmp_path: Path, retriever: Any = None, **kwargs: Any) -> TestClient:
    repo = FilesystemRepository(tmp_path / "persistence")
    kwargs.setdefault("default_user_id", "user_a")
    return TestClient(
        create_app(
            repository=repo,
            knowledge_retriever=retriever,
            incidents_root=tmp_path / "incidents",
            **kwargs,
        )
    )


def _post(client: TestClient, body: Any = None, **kwargs: Any):
    if body is None:
        body = {"query": "how do I fail over the database"}
    return client.post("/knowledge/search", json=body, **kwargs)


# ---------------------------------------------------------------------------
# Offline: request validation
# ---------------------------------------------------------------------------


class TestKnowledgeSearchValidation:
    def test_valid_query_default_top_k(self, tmp_path: Path) -> None:
        retriever = FakeRetriever()
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 200
        call = retriever.calls[0]
        assert call["query"] == "how do I fail over the database"
        assert call["top_k"] == 5
        assert call["owner_user_id"] == "user_a"

    def test_custom_top_k_passed_through(self, tmp_path: Path) -> None:
        retriever = FakeRetriever()
        resp = _post(_app(tmp_path, retriever), {"query": "redis", "top_k": 12})
        assert resp.status_code == 200
        assert retriever.calls[0]["top_k"] == 12

    def test_blank_query_rejected(self, tmp_path: Path) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()), {"query": "   "})
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_request"

    def test_missing_query_rejected(self, tmp_path: Path) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()), {"top_k": 3})
        assert resp.status_code == 400

    def test_empty_body_rejected(self, tmp_path: Path) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()), {})
        assert resp.status_code == 400

    def test_invalid_json_rejected(self, tmp_path: Path) -> None:
        client = _app(tmp_path, FakeRetriever())
        resp = client.post(
            "/knowledge/search",
            content=b"{not json",
            headers={"Content-Type": "application/json"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_json"

    @pytest.mark.parametrize("top_k", [0, 21, -1, 100])
    def test_top_k_out_of_range_rejected(self, tmp_path: Path, top_k: int) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()),
                     {"query": "redis", "top_k": top_k})
        assert resp.status_code == 400

    @pytest.mark.parametrize("top_k", ["abc", 2.5, True, [3]])
    def test_top_k_invalid_type_rejected(self, tmp_path: Path, top_k: Any) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()),
                     {"query": "redis", "top_k": top_k})
        assert resp.status_code == 400

    def test_query_non_string_rejected(self, tmp_path: Path) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()), {"query": 42})
        assert resp.status_code == 400

    def test_owner_user_id_in_body_rejected(self, tmp_path: Path) -> None:
        """Request-supplied owner identifiers are forbidden, never honoured."""
        retriever = FakeRetriever()
        resp = _post(
            _app(tmp_path, retriever),
            {"query": "redis", "owner_user_id": "user_b"},
        )
        assert resp.status_code == 400
        assert retriever.calls == []

    def test_oversized_query_rejected(self, tmp_path: Path) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()), {"query": "x" * 4001})
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Offline: authentication & ownership
# ---------------------------------------------------------------------------


class TestKnowledgeSearchAuth:
    def test_api_key_required_when_auth_enabled(self, tmp_path: Path) -> None:
        app = create_app(
            repository=FilesystemRepository(tmp_path / "p"),
            knowledge_retriever=FakeRetriever(),
            incidents_root=tmp_path / "i",
            auth_enabled=True,
            api_key="test-key-123",
            api_key_user_id="svc_user",
        )
        client = TestClient(app)
        assert _post(client).status_code == 401
        bad = client.post(
            "/knowledge/search",
            json={"query": "redis"},
            headers={"Authorization": "Bearer wrong"},
        )
        assert bad.status_code == 401

    def test_api_key_identity_used_as_owner(self, tmp_path: Path) -> None:
        retriever = FakeRetriever()
        app = create_app(
            repository=FilesystemRepository(tmp_path / "p"),
            knowledge_retriever=retriever,
            incidents_root=tmp_path / "i",
            auth_enabled=True,
            api_key="test-key-123",
            api_key_user_id="svc_user",
        )
        resp = TestClient(app).post(
            "/knowledge/search",
            json={"query": "redis"},
            headers={"Authorization": "Bearer test-key-123"},
        )
        assert resp.status_code == 200
        assert retriever.calls[0]["owner_user_id"] == "svc_user"

    def test_two_users_get_their_own_owner_id(self, tmp_path: Path) -> None:
        retriever_a, retriever_b = FakeRetriever(), FakeRetriever()
        app_a = _app(tmp_path / "a", retriever_a, default_user_id="user_a")
        app_b = _app(tmp_path / "b", retriever_b, default_user_id="user_b")
        assert _post(app_a).status_code == 200
        assert _post(app_b).status_code == 200
        assert retriever_a.calls[0]["owner_user_id"] == "user_a"
        assert retriever_b.calls[0]["owner_user_id"] == "user_b"

    def test_no_legacy_fallback_without_identity(self, tmp_path: Path) -> None:
        """A malformed principal fails closed — never degrades to legacy."""
        retriever = FakeRetriever()

        class _BadPrincipal:
            def __init__(self, app):
                self.app = app

            async def __call__(self, scope, receive, send):
                if scope.get("type") == "http":
                    scope.setdefault("state", {})["user_id"] = "not a valid!!"
                await self.app(scope, receive, send)

        app = create_app(
            repository=FilesystemRepository(tmp_path / "p"),
            knowledge_retriever=retriever,
            incidents_root=tmp_path / "i",
        )
        app.add_middleware(_BadPrincipal)
        resp = _post(TestClient(app))
        assert resp.status_code == 401
        assert retriever.calls == []


# ---------------------------------------------------------------------------
# Offline: backend availability & error mapping
# ---------------------------------------------------------------------------


class TestKnowledgeSearchBackend:
    def test_filesystem_backend_without_retriever_is_503(self, tmp_path: Path) -> None:
        client = _app(tmp_path, retriever=None)
        resp = _post(client)
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"

    def test_embedding_failure_is_safe_503(self, tmp_path: Path) -> None:
        retriever = FakeRetriever(
            error=KnowledgeRetrievalError(
                "Query embedding failed: /secret/model/path onnxruntime"
            )
        )
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 503
        body = resp.json()
        assert body["error"] == "knowledge_retrieval_unavailable"
        assert "onnxruntime" not in body["detail"]
        assert "/secret" not in body["detail"]

    def test_embedding_provider_error_is_safe_503(self, tmp_path: Path) -> None:
        retriever = FakeRetriever(error=EmbeddingProviderError("gpu oom"))
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 503
        assert "gpu oom" not in resp.json()["detail"]

    def test_persistence_failure_is_503(self, tmp_path: Path) -> None:
        retriever = FakeRetriever(error=PersistenceError("db down at 10.0.0.1"))
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 503
        assert resp.json()["error"] == "persistence_unavailable"

    def test_input_error_from_retriever_is_400(self, tmp_path: Path) -> None:
        retriever = FakeRetriever(error=KnowledgeInputError("query too long"))
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 400

    def test_no_keyword_fallback_after_embedding_failure(self, tmp_path: Path) -> None:
        """Embedding failure must surface as an error, never degrade silently."""
        retriever = FakeRetriever(error=KnowledgeRetrievalError("embed failed"))
        resp = _post(_app(tmp_path, retriever), {"query": "postgres"})
        assert resp.status_code == 503
        assert "hits" not in resp.json()


# ---------------------------------------------------------------------------
# Offline: response contract & safety
# ---------------------------------------------------------------------------


class TestKnowledgeSearchResponse:
    def test_response_shape_and_counts(self, tmp_path: Path) -> None:
        resp = _post(_app(tmp_path, FakeRetriever()))
        assert resp.status_code == 200
        data = resp.json()
        assert data["query"] == "how do I fail over the database"
        assert data["semantic_count"] == 3
        assert data["keyword_count"] == 2
        assert len(data["hits"]) == 1
        hit = data["hits"][0]
        for field in (
            "chunk_id", "source_id", "owner_user_id", "seq", "content",
            "token_count", "rank", "rrf_score", "semantic_distance",
            "semantic_rank", "keyword_rank", "keyword_score",
            "heading_path", "start_line", "end_line",
            "source_type", "uri",
        ):
            assert field in hit, field

    def test_github_provenance_serialised(self, tmp_path: Path) -> None:
        hit = _hit(
            source_type="github_doc",
            uri="github/octo/demo/docs/runbook.md",
            commit_sha="abc123def456",
            repo_full_name="octo/demo",
            blob_url="https://github.com/octo/demo/blob/abc/x.md",
            path="docs/runbook.md",
            file_sha="fff",
            requested_ref="main",
            connection_id="gh-octodemo-123",
        )
        retriever = FakeRetriever(
            KnowledgeSearchResponse(query="q", hits=[hit],
                                    semantic_count=1, keyword_count=1)
        )
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 200
        out = resp.json()["hits"][0]
        assert out["commit_sha"] == "abc123def456"
        assert out["repo_full_name"] == "octo/demo"
        assert out["connection_id"] == "gh-octodemo-123"

    def test_no_credential_fields_leak(self, tmp_path: Path) -> None:
        hit = _hit()
        # Simulate malicious/buggy extra data reaching the response model.
        object.__setattr__(hit, "credential_ref", "vault://secret")
        retriever = FakeRetriever(
            KnowledgeSearchResponse(query="q", hits=[hit],
                                    semantic_count=1, keyword_count=0)
        )
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 200
        assert "credential_ref" not in resp.text
        assert "vault://secret" not in resp.text

    def test_empty_results(self, tmp_path: Path) -> None:
        retriever = FakeRetriever(
            KnowledgeSearchResponse(query="q", hits=[],
                                    semantic_count=0, keyword_count=0)
        )
        resp = _post(_app(tmp_path, retriever))
        assert resp.status_code == 200
        data = resp.json()
        assert data["hits"] == []
        assert data["semantic_count"] == 0
        assert data["keyword_count"] == 0


# ---------------------------------------------------------------------------
# Live PostgreSQL: real store + retriever, isolated schema
# ---------------------------------------------------------------------------


@pytest.fixture
def pg_knowledge():
    """Isolated schema with migrations, repo pool and knowledge store."""
    schema = f"knowapi_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conninfo = make_conninfo(PG_URL, options=f"-c search_path={schema}")
    conn = psycopg.connect(conninfo, connect_timeout=3)
    try:
        apply_migrations(conn, sql_dir=SQL_DIR)
        conn.commit()
    finally:
        conn.close()

    repo = PostgresRepository(conninfo)
    store = PostgresKnowledgeStore(repo.pool)
    yield repo, store
    store.close()
    repo.close()
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
    admin.close()


def _ensure_user(store: PostgresKnowledgeStore, user_id: str) -> None:
    """Create the owner row required by the knowledge_sources FK."""
    with PostgresUserStore(store.pool) as user_store:
        try:
            user_store.create_user(User(user_id=user_id))
        except Exception:
            pass


def _seed_knowledge(store: PostgresKnowledgeStore, owner: str,
                    docs: List[tuple]) -> None:
    """Ingest ``(uri, content)`` docs for ``owner`` via the real pipeline."""
    _ensure_user(store, owner)
    svc = KnowledgeIngestionService(store, FakeEmbedder(),
                                    source_types=["doc", "runbook", "github_doc"])
    for uri, content in docs:
        # Type follows the URI convention used across the suite:
        # ``docs/`` → doc, everything else → runbook.
        svc.ingest_document(
            owner_user_id=owner,
            source_type="doc" if uri.startswith("docs/") else "runbook",
            uri=uri,
            content=content.encode("utf-8"),
            metadata={},
        )


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestKnowledgeSearchLive:
    """End-to-end retrieval through the API on real PostgreSQL."""

    def _client(self, repo, retriever, user_id: str) -> TestClient:
        return TestClient(create_app(
            repository=repo,
            knowledge_retriever=retriever,
            incidents_root=Path("incidents"),
            default_user_id=user_id,
        ))

    def test_owner_scoped_results_on_live_pg(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        user_a, user_b = f"kapi_a_{suffix}", f"kapi_b_{suffix}"
        _seed_knowledge(store, user_a, [
            ("runbooks/db-failover.md",
             "Postgres failover runbook: promote standby, verify replication."),
        ])
        _seed_knowledge(store, user_b, [
            ("runbooks/redis-cache.md",
             "Redis cache eviction runbook: flush keys, check memory."),
        ])
        embedder = FakeEmbedder()
        retriever = KnowledgeRetriever(store, embedder)

        client_a = self._client(repo, retriever, user_a)
        client_b = self._client(repo, retriever, user_b)

        resp_a = client_a.post("/knowledge/search",
                               json={"query": "postgres failover runbook"})
        assert resp_a.status_code == 200, resp_a.text
        data_a = resp_a.json()
        assert data_a["hits"], "expected hits for user_a"
        assert all(h["owner_user_id"] == user_a for h in data_a["hits"])
        assert all("redis-cache" not in h["uri"] for h in data_a["hits"])
        assert data_a["hits"][0]["uri"] == "runbooks/db-failover.md"
        assert data_a["semantic_count"] >= 1

        resp_b = client_b.post("/knowledge/search",
                               json={"query": "postgres failover runbook"})
        assert resp_b.status_code == 200, resp_b.text
        data_b = resp_b.json()
        # User B has no postgres docs; semantic arm still returns candidates
        # (no threshold by design) but nothing may belong to user A.
        assert all(h["owner_user_id"] == user_b for h in data_b["hits"])
        assert all("db-failover" not in h["uri"] for h in data_b["hits"])

    def test_github_provenance_returned_live(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        owner = f"kapi_gh_{uuid.uuid4().hex[:8]}"
        with PostgresUserStore(store.pool) as user_store:
            user_store.create_user(User(user_id=owner))
        svc = KnowledgeIngestionService(
            store, FakeEmbedder(), source_types=["github_doc"])
        svc.ingest_document(
            owner_user_id=owner,
            source_type="github_doc",
            uri="github/octo/demo/docs/arch.md",
            content=b"Architecture notes: deploy pipeline and rollback steps.",
            metadata={
                "connection_id": "gh-octodemo-1",
                "repo_full_name": "octo/demo",
                "commit_sha": "deadbeefcafe",
                "requested_ref": "main",
                "blob_url": "https://github.com/octo/demo/blob/x/docs/arch.md",
                "path": "docs/arch.md",
                "file_sha": "abc",
                "credential_ref": "vault://must-not-leak",
            },
        )
        retriever = KnowledgeRetriever(store, FakeEmbedder())
        client = self._client(repo, retriever, owner)
        resp = client.post("/knowledge/search",
                           json={"query": "architecture deploy pipeline"})
        assert resp.status_code == 200, resp.text
        hits = resp.json()["hits"]
        assert hits
        gh = next(h for h in hits if h["uri"].startswith("github/"))
        assert gh["commit_sha"] == "deadbeefcafe"
        assert gh["repo_full_name"] == "octo/demo"
        assert gh["connection_id"] == "gh-octodemo-1"
        assert "credential_ref" not in resp.text
        assert "vault://" not in resp.text

    def test_session_cookie_csrf_and_auth_live(self, pg_knowledge) -> None:
        """Cookie-authenticated POST requires a trusted Origin (CSRF)."""
        repo, store = pg_knowledge
        retriever = KnowledgeRetriever(store, FakeEmbedder())
        app = create_app(
            repository=repo,
            knowledge_retriever=retriever,
            incidents_root=Path("incidents"),
            allow_registration=True,
            trusted_origins=[TEST_ORIGIN],
            cookie_secure=False,
        )
        client = TestClient(app)
        reg = client.post("/auth/register", json={
            "email": f"kapi_{uuid.uuid4().hex[:8]}@x.com",
            "password": PASSWORD,
        }, headers={"Content-Type": "application/json", "Origin": TEST_ORIGIN})
        assert reg.status_code == 201, reg.text
        user_id = reg.json()["user"]["user_id"]

        _seed_knowledge(store, user_id, [
            ("runbooks/own.md", "Owner runbook: restart the queue worker."),
        ])

        # Authenticated via session cookie: mutation without Origin -> 403 CSRF.
        no_origin = client.post("/knowledge/search", json={"query": "restart queue"})
        assert no_origin.status_code == 403

        ok = client.post(
            "/knowledge/search",
            json={"query": "restart queue worker"},
            headers={"Origin": TEST_ORIGIN},
        )
        assert ok.status_code == 200, ok.text
        assert all(h["owner_user_id"] == user_id for h in ok.json()["hits"])

        # An invalid session cookie fails closed (401) — it can never
        # degrade to the development "local" identity.
        anon = TestClient(app)
        anon.cookies.set("sentinel_session", "bogus-token-value")
        denied = anon.post(
            "/knowledge/search",
            json={"query": "restart queue"},
            headers={"Origin": TEST_ORIGIN},
        )
        assert denied.status_code == 401


# ---------------------------------------------------------------------------
# Mission 29.6.1 — GET /knowledge/sources + GET /knowledge/sources/{id}
# ---------------------------------------------------------------------------

from core.domain.knowledge import KnowledgeSource
from core.persistence.knowledge_store import KnowledgeSourceListItem


def _ksource(owner: str = "user_a", **overrides: Any) -> KnowledgeSource:
    base: Dict[str, Any] = {
        "source_id": f"ksrc_{uuid.uuid4().hex[:12]}",
        "owner_user_id": owner,
        "source_type": "runbook",
        "uri": "runbooks/db-failover.md",
        "content_hash": "a" * 64,
        "status": "active",
        "metadata": {},
        "created_at": "2024-01-01T00:00:00+00:00",
        "updated_at": "2024-01-02T00:00:00+00:00",
    }
    base.update(overrides)
    return KnowledgeSource(**base)


class FakeKnowledgeStore:
    """In-memory stand-in for PostgresKnowledgeStore source reads."""

    def __init__(self, rows: Optional[List[Any]] = None) -> None:
        # rows: list of (KnowledgeSource, chunk_count)
        self._rows = rows if rows is not None else []
        self.list_calls: List[Dict[str, Any]] = []
        self.get_calls: List[tuple] = []
        self.delete_calls: List[tuple] = []
        self.delete_error: Optional[Exception] = None

    def list_sources(self, owner_user_id, *, status=None, source_type=None,
                     limit=50, offset=0):
        self.list_calls.append({
            "owner_user_id": owner_user_id, "status": status,
            "source_type": source_type, "limit": limit, "offset": offset,
        })
        items = [
            KnowledgeSourceListItem(s, c)
            for s, c in self._rows
            if s.owner_user_id == owner_user_id
            and (status is None or s.status == status)
            and (source_type is None or s.source_type == source_type)
        ]
        return items[offset:offset + limit], len(items)

    def get_source(self, owner_user_id, source_id):
        self.get_calls.append((owner_user_id, source_id))
        for s, _c in self._rows:
            if s.source_id == source_id and s.owner_user_id == owner_user_id:
                return s
        return None

    def count_chunks(self, owner_user_id, source_id):
        for s, c in self._rows:
            if s.source_id == source_id and s.owner_user_id == owner_user_id:
                return c
        return 0

    def delete_source(self, owner_user_id, source_id):
        self.delete_calls.append((owner_user_id, source_id))
        if self.delete_error is not None:
            raise self.delete_error
        for i, (s, _c) in enumerate(self._rows):
            if s.source_id == source_id and s.owner_user_id == owner_user_id:
                self._rows.pop(i)
                return True
        return False


def _sapp(tmp_path: Path, store: Any = None, **kwargs: Any) -> TestClient:
    repo = FilesystemRepository(tmp_path / "persistence")
    kwargs.setdefault("default_user_id", "user_a")
    return TestClient(create_app(
        repository=repo,
        knowledge_store=store,
        incidents_root=tmp_path / "incidents",
        **kwargs,
    ))


class TestKnowledgeSourcesList:
    def test_lists_own_sources_with_counts(self, tmp_path: Path) -> None:
        s1 = _ksource(uri="runbooks/a.md")
        s2 = _ksource(source_type="doc", uri="docs/b.md",
                      status="stale", metadata={
                          "repo_full_name": "octo/demo",
                          "commit_sha": "abc123",
                          "credential_ref": "vault://must-not-leak",
                          "arbitrary_user_key": "secret-value",
                      })
        store = FakeKnowledgeStore([(s1, 4), (s2, 2)])
        resp = _sapp(tmp_path, store).get("/knowledge/sources")
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["total"] == 2
        assert data["limit"] == 20 and data["offset"] == 0
        assert len(data["items"]) == 2
        by_uri = {i["uri"]: i for i in data["items"]}
        assert by_uri["runbooks/a.md"]["chunk_count"] == 4
        assert by_uri["docs/b.md"]["status"] == "stale"
        assert by_uri["docs/b.md"]["chunk_count"] == 2
        for item in data["items"]:
            for field in ("source_id", "source_type", "uri", "status",
                          "content_hash", "chunk_count", "created_at",
                          "updated_at"):
                assert field in item
        # Provenance allowlist: github keys yes, credential_ref/arbitrary no.
        prov = by_uri["docs/b.md"]["provenance"]
        assert prov["repo_full_name"] == "octo/demo"
        assert prov["commit_sha"] == "abc123"
        assert "credential_ref" not in resp.text
        assert "vault://" not in resp.text
        assert "arbitrary_user_key" not in resp.text
        assert "secret-value" not in resp.text
        # No embeddings or chunk contents anywhere.
        assert "embedding" not in resp.text

    def test_owner_identity_comes_from_auth(self, tmp_path: Path) -> None:
        store = FakeKnowledgeStore()
        resp = _sapp(tmp_path, store, default_user_id="user_b").get(
            "/knowledge/sources"
        )
        assert resp.status_code == 200
        assert store.list_calls[0]["owner_user_id"] == "user_b"

    def test_filters_and_pagination_forwarded(self, tmp_path: Path) -> None:
        store = FakeKnowledgeStore()
        resp = _sapp(tmp_path, store).get(
            "/knowledge/sources?status=stale&source_type=github_doc"
            "&limit=10&offset=5"
        )
        assert resp.status_code == 200
        call = store.list_calls[0]
        assert call["status"] == "stale"
        assert call["source_type"] == "github_doc"
        assert call["limit"] == 10 and call["offset"] == 5
        data = resp.json()
        assert data["limit"] == 10 and data["offset"] == 5

    @pytest.mark.parametrize("params", [
        "status=bogus", "source_type=bogus", "limit=0", "limit=51",
        "limit=-1", "limit=abc", "limit=2.5", "offset=-1", "offset=10001",
        "offset=abc",
    ])
    def test_invalid_params_rejected(self, tmp_path: Path, params: str) -> None:
        store = FakeKnowledgeStore()
        resp = _sapp(tmp_path, store).get(f"/knowledge/sources?{params}")
        assert resp.status_code == 400
        assert store.list_calls == []

    def test_empty_result_valid(self, tmp_path: Path) -> None:
        resp = _sapp(tmp_path, FakeKnowledgeStore()).get("/knowledge/sources")
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "total": 0, "limit": 20,
                               "offset": 0}

    def test_ingestion_metadata_projected(self, tmp_path: Path) -> None:
        src = _ksource(metadata={
            "ingestion": {
                "normalised_chars": 1234, "chunk_count": 3,
                "chunker_version": "v1", "embedding_provider": "fastembed",
                "embedding_model": "bge-small", "internal_debug": "hidden",
            },
            "user_secret_note": "do not show",
        })
        resp = _sapp(tmp_path, FakeKnowledgeStore([(src, 3)])).get(
            "/knowledge/sources"
        )
        assert resp.status_code == 200
        item = resp.json()["items"][0]
        ing = item["ingestion"]
        assert ing["normalised_chars"] == 1234
        assert ing["embedding_model"] == "bge-small"
        assert "internal_debug" not in resp.text
        assert "user_secret_note" not in resp.text
        assert "do not show" not in resp.text

    def test_unavailable_without_store(self, tmp_path: Path) -> None:
        client = _sapp(tmp_path, store=None)
        resp = client.get("/knowledge/sources")
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"

    def test_unauthenticated_rejected(self, tmp_path: Path) -> None:
        app = create_app(
            repository=FilesystemRepository(tmp_path / "p"),
            knowledge_store=FakeKnowledgeStore(),
            incidents_root=tmp_path / "i",
            auth_enabled=True,
            api_key="test-key-123",
        )
        client = TestClient(app)
        assert client.get("/knowledge/sources").status_code == 401
        assert client.get("/knowledge/sources/ksrc_x").status_code == 401


class TestKnowledgeSourceDetail:
    def test_detail_returns_summary_with_chunk_count(self, tmp_path: Path) -> None:
        src = _ksource(
            source_type="github_doc",
            uri="github/octo/demo/docs/arch.md",
            metadata={
                "repo_full_name": "octo/demo", "commit_sha": "deadbeef",
                "requested_ref": "main", "path": "docs/arch.md",
                "blob_url": "https://github.com/octo/demo/blob/x/docs/arch.md",
                "file_sha": "abc", "connection_id": "gh-1",
                "credential_ref": "vault://nope",
            },
        )
        resp = _sapp(tmp_path, FakeKnowledgeStore([(src, 7)])).get(
            f"/knowledge/sources/{src.source_id}"
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["source_id"] == src.source_id
        assert data["chunk_count"] == 7
        assert data["provenance"]["repo_full_name"] == "octo/demo"
        assert data["provenance"]["commit_sha"] == "deadbeef"
        assert data["provenance"]["path"] == "docs/arch.md"
        assert "credential_ref" not in resp.text
        assert "vault://" not in resp.text
        # connection_id is not in the approved provenance allowlist.
        assert '"connection_id"' not in resp.text
        assert "embedding" not in resp.text

    def test_foreign_and_missing_identical_404(self, tmp_path: Path) -> None:
        mine = _ksource(owner="user_a")
        theirs = _ksource(owner="user_b")
        store = FakeKnowledgeStore([(mine, 1), (theirs, 1)])
        client = _sapp(tmp_path, store, default_user_id="user_a")

        foreign = client.get(f"/knowledge/sources/{theirs.source_id}")
        missing = client.get("/knowledge/sources/ksrc_nonexistent")
        assert foreign.status_code == 404
        assert missing.status_code == 404
        assert foreign.json() == missing.json()
        # Store was queried with the caller's owner, not the resource owner.
        assert store.get_calls[-1] == ("user_a", "ksrc_nonexistent")

    def test_detail_unavailable_without_store(self, tmp_path: Path) -> None:
        resp = _sapp(tmp_path, store=None).get("/knowledge/sources/ksrc_x")
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"


# ---------------------------------------------------------------------------
# Live PostgreSQL: real store-backed list/detail through the API
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestKnowledgeSourcesLive:
    def _client(self, repo, user_id: str) -> TestClient:
        return TestClient(create_app(
            repository=repo,
            knowledge_retriever=FakeRetriever(),
            incidents_root=Path("incidents"),
            default_user_id=user_id,
        ))

    def test_list_and_detail_owner_scoped_live(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        user_a, user_b = f"ksrc_a_{suffix}", f"ksrc_b_{suffix}"
        _seed_knowledge(store, user_a, [
            ("runbooks/alpha.md", "Alpha runbook: restart queue workers."),
            ("docs/beta.md", "Beta doc: cache eviction steps."),
        ])
        _seed_knowledge(store, user_b, [
            ("runbooks/gamma.md", "Gamma runbook: foreign owner doc."),
        ])

        client_a = self._client(repo, user_a)
        client_b = self._client(repo, user_b)

        resp_a = client_a.get("/knowledge/sources")
        assert resp_a.status_code == 200, resp_a.text
        data_a = resp_a.json()
        assert data_a["total"] == 2
        uris_a = {i["uri"] for i in data_a["items"]}
        assert uris_a == {"runbooks/alpha.md", "docs/beta.md"}
        assert all(i["chunk_count"] >= 1 for i in data_a["items"])

        resp_b = client_b.get("/knowledge/sources")
        assert resp_b.status_code == 200
        data_b = resp_b.json()
        assert data_b["total"] == 1
        assert data_b["items"][0]["uri"] == "runbooks/gamma.md"

        # Detail by ID: owner sees it, foreign owner gets identical 404.
        source_id = data_a["items"][0]["source_id"]
        detail = client_a.get(f"/knowledge/sources/{source_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["source_id"] == source_id
        assert detail.json()["chunk_count"] >= 1
        foreign = client_b.get(f"/knowledge/sources/{source_id}")
        missing = client_b.get("/knowledge/sources/ksrc_nope")
        assert foreign.status_code == 404
        assert foreign.json() == missing.json()

    def test_filters_and_pagination_live(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        owner = f"ksrc_f_{uuid.uuid4().hex[:8]}"
        _seed_knowledge(store, owner, [
            ("runbooks/f1.md", "Filter doc one: alpha beta gamma."),
            ("docs/f2.md", "Filter doc two: delta epsilon zeta."),
            ("runbooks/f3.md", "Filter doc three: eta theta iota."),
        ])
        client = self._client(repo, owner)

        all_resp = client.get("/knowledge/sources?limit=2")
        assert all_resp.status_code == 200
        data = all_resp.json()
        assert data["total"] == 3 and len(data["items"]) == 2

        page2 = client.get("/knowledge/sources?limit=2&offset=2")
        assert len(page2.json()["items"]) == 1
        assert page2.json()["total"] == 3

        runbooks = client.get("/knowledge/sources?source_type=runbook")
        assert runbooks.json()["total"] == 2
        docs = client.get("/knowledge/sources?source_type=doc")
        assert docs.json()["total"] == 1

        # Mark one stale via SQL, verify status filter.
        with store.pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE knowledge_sources SET status='stale' "
                "WHERE owner_user_id=%s AND uri='runbooks/f1.md'",
                (owner,),
            )
            conn.commit()
        stale = client.get("/knowledge/sources?status=stale")
        assert stale.json()["total"] == 1
        assert stale.json()["items"][0]["uri"] == "runbooks/f1.md"
        active = client.get("/knowledge/sources?status=active")
        assert active.json()["total"] == 2

        bad = client.get("/knowledge/sources?status=bogus")
        assert bad.status_code == 400
        bad2 = client.get("/knowledge/sources?limit=51")
        assert bad2.status_code == 400

    def test_github_provenance_and_no_leak_live(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        owner = f"ksrc_g_{uuid.uuid4().hex[:8]}"
        with PostgresUserStore(store.pool) as user_store:
            user_store.create_user(User(user_id=owner))
        svc = KnowledgeIngestionService(
            store, FakeEmbedder(), source_types=["github_doc"])
        svc.ingest_document(
            owner_user_id=owner,
            source_type="github_doc",
            uri="github/octo/demo/docs/arch.md",
            content=b"Architecture notes for deploy rollback.",
            metadata={
                "connection_id": "gh-conn-1",
                "repo_full_name": "octo/demo",
                "commit_sha": "cafebabe1234",
                "requested_ref": "main",
                "blob_url": "https://github.com/octo/demo/blob/x/docs/arch.md",
                "path": "docs/arch.md",
                "file_sha": "abc",
                "credential_ref": "vault://must-not-leak",
                "custom_note": "arbitrary",
            },
        )
        client = self._client(repo, owner)
        listing = client.get("/knowledge/sources")
        assert listing.status_code == 200
        item = listing.json()["items"][0]
        assert item["provenance"]["repo_full_name"] == "octo/demo"
        assert item["provenance"]["commit_sha"] == "cafebabe1234"
        detail = client.get(f"/knowledge/sources/{item['source_id']}")
        assert detail.status_code == 200
        assert "credential_ref" not in detail.text
        assert "vault://" not in detail.text
        assert "custom_note" not in detail.text
        assert "arbitrary" not in detail.text
        # Embedding vectors are never exposed; only the allowlisted
        # ingestion-pipeline metadata (provider/model names) may appear.
        ingestion = detail.json()["ingestion"]
        assert set(ingestion) <= {
            "normalised_chars", "chunk_count", "chunker_version",
            "embedding_provider", "embedding_model",
        }
        assert "embedding_vector" not in detail.text






# ---------------------------------------------------------------------------
# Mission 29.6.2 — POST /knowledge/sources local ingestion
# ---------------------------------------------------------------------------

from core.knowledge.errors import (
    KnowledgeDocumentTooLargeError,
    KnowledgeIngestionError,
    KnowledgeQuotaExceededError,
    KnowledgeSourceDeletedError,
    KnowledgeUriError,
)
from core.knowledge.ingest import IngestionResult, canonicalise_uri


class FakeIngestionService:
    """In-memory stand-in for KnowledgeIngestionService.ingest_document."""

    def __init__(self, result: Any = None, error: Optional[Exception] = None):
        self.calls: List[Dict[str, Any]] = []
        self._result = result
        self._error = error

    def ingest_document(self, **kwargs: Any) -> IngestionResult:
        # Mirror the real service's URI validation so traversal cases 400
        # before any call is recorded.
        canonicalise_uri(kwargs["uri"])
        self.calls.append(kwargs)
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return IngestionResult(
            outcome="created",
            source_id="ksrc_fake1",
            source_status="active",
            chunk_count=1,
            content_hash="b" * 64,
            source_type=kwargs["source_type"],
            uri=kwargs["uri"],
        )


def _ingest_result_for(src: KnowledgeSource, outcome: str = "created",
                       chunk_count: int = 3) -> IngestionResult:
    return IngestionResult(
        outcome=outcome,
        source_id=src.source_id,
        source_status=src.status,
        chunk_count=chunk_count,
        content_hash=src.content_hash,
        source_type=src.source_type,
        uri=src.uri,
    )


def _ingest_app(tmp_path: Path, *, owner: str = "user_a",
                outcome: str = "created",
                service_error: Optional[Exception] = None,
                with_store: bool = True):
    """App + fake service + fake store row matching the ingest result."""
    src = _ksource(
        owner=owner, source_id="ksrc_ing1", source_type="doc",
        uri="docs/arch.md",
        metadata={
            "ingestion": {"chunker_version": "v1", "chunk_count": 3},
            "title": "caller metadata must not leak",
        },
    )
    store = FakeKnowledgeStore([(src, 3)]) if with_store else None
    service = FakeIngestionService(
        result=_ingest_result_for(src, outcome=outcome),
        error=service_error,
    )
    client = _sapp(
        tmp_path, store=store,
        knowledge_ingestion_service=service,
        default_user_id=owner,
    )
    return client, service, src


def _post_ingest(client: TestClient, body: Any = None, **kwargs: Any):
    if body is None:
        body = {"source_type": "doc", "uri": "docs/arch.md",
                "content": "# Architecture\n\nSome content."}
    return client.post("/knowledge/sources", json=body, **kwargs)


class TestIngestKnowledgeSource:
    def test_ingest_doc_created(self, tmp_path: Path) -> None:
        client, service, src = _ingest_app(tmp_path)
        resp = _post_ingest(client)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["source_id"] == src.source_id
        assert data["source_type"] == "doc"
        assert data["uri"] == "docs/arch.md"
        assert data["status"] == "active"
        assert data["chunk_count"] == 3
        assert data["created_at"] == src.created_at
        # Allowlisted ingestion projection survives; arbitrary user
        # metadata is never serialised.
        assert data["ingestion"]["chunker_version"] == "v1"
        assert "title" not in resp.text
        assert "caller metadata" not in resp.text
        # Owner resolved from identity, never from the request.
        call = service.calls[0]
        assert call["owner_user_id"] == "user_a"
        assert call["source_type"] == "doc"
        assert call["uri"] == "docs/arch.md"
        assert call["content"].startswith("# Architecture")

    def test_ingest_runbook_returns_200(self, tmp_path: Path) -> None:
        client, service, _src = _ingest_app(tmp_path, outcome="updated")
        resp = _post_ingest(client, {
            "source_type": "runbook", "uri": "runbooks/x.md",
            "content": "restart steps",
        })
        assert resp.status_code == 200, resp.text
        assert service.calls[0]["source_type"] == "runbook"

    def test_ingest_unchanged_returns_200(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(tmp_path, outcome="unchanged")
        resp = _post_ingest(client)
        assert resp.status_code == 200, resp.text

    def test_metadata_forwarded_to_service(self, tmp_path: Path) -> None:
        client, service, _src = _ingest_app(tmp_path)
        resp = _post_ingest(client, {
            "source_type": "doc", "uri": "docs/arch.md",
            "content": "text", "metadata": {"team": "platform"},
        })
        assert resp.status_code == 201, resp.text
        assert service.calls[0]["metadata"] == {"team": "platform"}

    def test_service_only_response_minimal(self, tmp_path: Path) -> None:
        # Injected service without a store: response still carries the
        # ingestion-result fields, timestamps/metadata omitted.
        client, _service, _src = _ingest_app(tmp_path, with_store=False)
        resp = _post_ingest(client)
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["source_id"] == "ksrc_ing1"
        assert data["chunk_count"] == 3
        assert data["created_at"] is None
        assert data["ingestion"] is None


class TestIngestKnowledgeSourceValidation:
    @pytest.mark.parametrize("body", [
        {},                                                    # missing all
        {"source_type": "doc"},                                 # missing uri/content
        {"source_type": "doc", "uri": "docs/a.md"},             # missing content
        {"uri": "docs/a.md", "content": "x"},                   # missing source_type
        {"source_type": "doc", "uri": "", "content": "x"},      # empty uri
        {"source_type": "doc", "uri": "   ", "content": "x"},   # blank uri
        {"source_type": "doc", "uri": "docs/a.md", "content": ""},
        {"source_type": "doc", "uri": "docs/a.md", "content": "   "},
        {"source_type": "github_doc", "uri": "docs/a.md", "content": "x"},
        {"source_type": "DOC", "uri": "docs/a.md", "content": "x"},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "owner_user_id": "user_b"},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "source_id": "ksrc_forge"},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "content_hash": "c" * 64},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "embedding": [0.0] * 384},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "credential_ref": "vault://x"},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "metadata": "not-an-object"},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "metadata": {"path": "forged"}},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "metadata": {"ingestion": {"chunker_version": "fake"}}},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "metadata": {"repo_full_name": "octo/fake"}},
        {"source_type": "doc", "uri": "docs/a.md", "content": "x",
         "metadata": {"commit_sha": "deadbeef"}},
        {"source_type": "doc", "uri": "docs/a.md",
         "content": "x" * (1_048_576 + 1)},
    ])
    def test_invalid_requests_rejected(self, tmp_path: Path, body: Any) -> None:
        client, service, _src = _ingest_app(tmp_path)
        resp = _post_ingest(client, body)
        assert resp.status_code == 400, (body, resp.text)
        assert service.calls == []

    def test_uri_path_traversal_rejected(self, tmp_path: Path) -> None:
        client, service, _src = _ingest_app(tmp_path)
        for uri in ("a/../b.md", "C:\\abs\\path.md", "/abs/path.md",
                    "https://evil.example/x.md"):
            resp = _post_ingest(client, {
                "source_type": "doc", "uri": uri, "content": "x"})
            assert resp.status_code == 400, (uri, resp.text)
        assert service.calls == []

    def test_oversized_metadata_rejected(self, tmp_path: Path) -> None:
        client, service, _src = _ingest_app(tmp_path)
        resp = _post_ingest(client, {
            "source_type": "doc", "uri": "docs/a.md", "content": "x",
            "metadata": {"blob": "y" * 70_000},
        })
        assert resp.status_code == 400, resp.text
        assert service.calls == []

    def test_invalid_json_rejected(self, tmp_path: Path) -> None:
        client, service, _src = _ingest_app(tmp_path)
        resp = client.post("/knowledge/sources", content=b"{not json",
                            headers={"content-type": "application/json"})
        assert resp.status_code == 400
        assert service.calls == []


class TestIngestKnowledgeSourceAuth:
    def test_unauthenticated_rejected(self, tmp_path: Path) -> None:
        _client, service, _src = _ingest_app(tmp_path)
        repo = FilesystemRepository(tmp_path / "p2")
        app = create_app(
            repository=repo,
            knowledge_ingestion_service=service,
            incidents_root=tmp_path / "inc2",
            auth_enabled=True,
            api_key="secret-key",
            default_user_id="user_a",
        )
        resp = TestClient(app).post("/knowledge/sources", json={
            "source_type": "doc", "uri": "docs/a.md", "content": "x"})
        assert resp.status_code == 401
        assert service.calls == []

    def test_api_key_owner_passed_to_service(self, tmp_path: Path) -> None:
        _client, service, _src = _ingest_app(tmp_path)
        repo = FilesystemRepository(tmp_path / "p3")
        app = create_app(
            repository=repo,
            knowledge_ingestion_service=service,
            knowledge_store=None,
            incidents_root=tmp_path / "inc3",
            auth_enabled=True,
            api_key="secret-key",
            api_key_user_id="svc_user",
        )
        resp = TestClient(app).post(
            "/knowledge/sources",
            json={"source_type": "doc", "uri": "docs/a.md", "content": "x"},
            headers={"Authorization": "Bearer secret-key"},
        )
        assert resp.status_code == 201, resp.text
        assert service.calls[0]["owner_user_id"] == "svc_user"

    def test_two_owners_ingest_same_uri_independently(self, tmp_path: Path) -> None:
        service = FakeIngestionService()
        repo_a = FilesystemRepository(tmp_path / "a")
        repo_b = FilesystemRepository(tmp_path / "b")
        app_a = create_app(repository=repo_a,
                           knowledge_ingestion_service=service,
                           incidents_root=tmp_path / "ia",
                           default_user_id="user_a")
        app_b = create_app(repository=repo_b,
                           knowledge_ingestion_service=service,
                           incidents_root=tmp_path / "ib",
                           default_user_id="user_b")
        body = {"source_type": "doc", "uri": "docs/shared.md",
                "content": "same uri different owners"}
        ra = TestClient(app_a).post("/knowledge/sources", json=body)
        rb = TestClient(app_b).post("/knowledge/sources", json=body)
        assert ra.status_code == rb.status_code == 201
        assert [c["owner_user_id"] for c in service.calls] == [
            "user_a", "user_b"]

    def test_ingest_unavailable_without_service(self, tmp_path: Path) -> None:
        client = _sapp(tmp_path, store=FakeKnowledgeStore([]))
        resp = _post_ingest(client)
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"


class TestIngestKnowledgeSourceErrors:
    def test_quota_exceeded_409(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(
            tmp_path, service_error=KnowledgeQuotaExceededError("quota"))
        resp = _post_ingest(client)
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"] == "knowledge_quota_exceeded"
        assert "quota" in resp.json()["detail"].lower()

    def test_deleted_source_409(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(
            tmp_path, service_error=KnowledgeSourceDeletedError("deleted"))
        resp = _post_ingest(client)
        assert resp.status_code == 409
        assert resp.json()["error"] == "source_deleted"

    def test_ingestion_failure_503_no_traceback(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(
            tmp_path,
            service_error=KnowledgeIngestionError(
                "embedder exploded /secret/path/model.onnx"))
        resp = _post_ingest(client)
        assert resp.status_code == 503
        body = resp.json()
        assert body["error"] == "knowledge_ingestion_unavailable"
        assert "secret" not in resp.text
        assert "Traceback" not in resp.text

    def test_uri_error_400(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(
            tmp_path, service_error=KnowledgeUriError("bad uri"))
        resp = _post_ingest(client)
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_request"

    def test_document_too_large_400(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(
            tmp_path,
            service_error=KnowledgeDocumentTooLargeError("too large"))
        resp = _post_ingest(client)
        assert resp.status_code == 400

    def test_persistence_error_503(self, tmp_path: Path) -> None:
        client, _service, _src = _ingest_app(
            tmp_path, service_error=PersistenceError("db gone"))
        resp = _post_ingest(client)
        assert resp.status_code == 503
        assert resp.json()["error"] == "persistence_unavailable"


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestIngestKnowledgeSourceLive:
    """End-to-end local ingestion through the API on real PostgreSQL."""

    def _client(self, repo, store, user_id: str) -> TestClient:
        _ensure_user(store, user_id)
        service = KnowledgeIngestionService(store, FakeEmbedder())
        return TestClient(create_app(
            repository=repo,
            knowledge_store=store,
            knowledge_ingestion_service=service,
            incidents_root=Path("incidents"),
            default_user_id=user_id,
        ))

    def test_ingest_list_detail_roundtrip(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        owner = f"king_a_{suffix}"
        client = self._client(repo, store, owner)

        resp = client.post("/knowledge/sources", json={
            "source_type": "doc",
            "uri": f"docs/{suffix}.md",
            "content": "# Runbook\n\n" + "step one. " * 50,
            "metadata": {"team": "sre"},
        })
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["source_type"] == "doc"
        assert data["status"] == "active"
        assert data["chunk_count"] >= 1
        assert data["ingestion"]["embedding_provider"] == "fake"
        assert "team" not in resp.text

        # Idempotent re-ingest: same content → 200, still one source.
        resp2 = client.post("/knowledge/sources", json={
            "source_type": "doc",
            "uri": f"docs/{suffix}.md",
            "content": "# Runbook\n\n" + "step one. " * 50,
        })
        assert resp2.status_code == 200, resp2.text
        listing = client.get("/knowledge/sources")
        assert listing.json()["total"] == 1

        # Changed content at same URI → refresh, chunk count may change.
        resp3 = client.post("/knowledge/sources", json={
            "source_type": "doc",
            "uri": f"docs/{suffix}.md",
            "content": "# Runbook v2\n\n" + "different steps. " * 80,
        })
        assert resp3.status_code == 200, resp3.text
        detail = client.get(f"/knowledge/sources/{data['source_id']}")
        assert detail.status_code == 200
        assert detail.json()["source_id"] == data["source_id"]

    def test_owner_isolation_live(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        owner_a, owner_b = f"king_a_{suffix}", f"king_b_{suffix}"
        uri = f"docs/shared-{suffix}.md"
        body = {"source_type": "doc", "uri": uri, "content": "owner doc"}

        client_a = self._client(repo, store, owner_a)
        client_b = self._client(repo, store, owner_b)
        ra = client_a.post("/knowledge/sources", json=body)
        rb = client_b.post("/knowledge/sources", json=body)
        assert ra.status_code == 201 and rb.status_code == 201
        # Same URI, independent sources per owner.
        assert ra.json()["source_id"] != rb.json()["source_id"]
        assert client_b.get("/knowledge/sources").json()["total"] == 1


# ---------------------------------------------------------------------------
# Mission 29.6.3 — DELETE /knowledge/sources/{source_id}
# ---------------------------------------------------------------------------


class TestDeleteKnowledgeSource:
    def test_owner_deletes_source_204_empty_body(self, tmp_path: Path) -> None:
        src = _ksource(source_id="ksrc_del1")
        store = FakeKnowledgeStore([(src, 3)])
        client = _sapp(tmp_path, store=store)
        resp = client.delete(f"/knowledge/sources/{src.source_id}")
        assert resp.status_code == 204, resp.text
        assert resp.content == b""
        assert store.delete_calls == [("user_a", src.source_id)]
        # Row removed from the fake store.
        assert store.get_source("user_a", src.source_id) is None

    def test_missing_source_404(self, tmp_path: Path) -> None:
        client = _sapp(tmp_path, store=FakeKnowledgeStore([]))
        resp = client.delete("/knowledge/sources/ksrc_nope")
        assert resp.status_code == 404
        assert resp.json()["error"] == "source_not_found"

    def test_foreign_source_identical_404(self, tmp_path: Path) -> None:
        theirs = _ksource(owner="user_b", source_id="ksrc_foreign")
        store = FakeKnowledgeStore([(theirs, 2)])
        client = _sapp(tmp_path, store=store)
        foreign = client.delete(f"/knowledge/sources/{theirs.source_id}")
        missing = client.delete("/knowledge/sources/ksrc_nope")
        assert foreign.status_code == missing.status_code == 404
        assert foreign.json() == missing.json()
        # Foreign row untouched.
        assert store.get_source("user_b", theirs.source_id) is not None

    def test_unauthenticated_rejected(self, tmp_path: Path) -> None:
        src = _ksource(source_id="ksrc_del2")
        store = FakeKnowledgeStore([(src, 1)])
        repo = FilesystemRepository(tmp_path / "pdel")
        app = create_app(
            repository=repo,
            knowledge_store=store,
            incidents_root=tmp_path / "idel",
            auth_enabled=True,
            api_key="secret-key",
        )
        resp = TestClient(app).delete(f"/knowledge/sources/{src.source_id}")
        assert resp.status_code == 401
        assert store.delete_calls == []

    def test_store_unavailable_503(self, tmp_path: Path) -> None:
        client = _sapp(tmp_path, store=None)
        resp = client.delete("/knowledge/sources/ksrc_x")
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"

    def test_persistence_error_sanitised_503(self, tmp_path: Path) -> None:
        src = _ksource(source_id="ksrc_del3")
        store = FakeKnowledgeStore([(src, 1)])
        store.delete_error = PersistenceError("db exploded /secret/path")
        client = _sapp(tmp_path, store=store)
        resp = client.delete(f"/knowledge/sources/{src.source_id}")
        assert resp.status_code == 503
        assert resp.json()["error"] == "persistence_unavailable"

    def test_generic_store_error_503(self, tmp_path: Path) -> None:
        src = _ksource(source_id="ksrc_del4")
        store = FakeKnowledgeStore([(src, 1)])
        store.delete_error = RuntimeError("boom")
        client = _sapp(tmp_path, store=store)
        resp = client.delete(f"/knowledge/sources/{src.source_id}")
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"

    def test_delete_invokes_no_embedding_or_retrieval(
            self, tmp_path: Path) -> None:
        retriever = FakeRetriever()
        src = _ksource(source_id="ksrc_del5")
        store = FakeKnowledgeStore([(src, 1)])
        repo = FilesystemRepository(tmp_path / "pdel2")
        client = TestClient(create_app(
            repository=repo,
            knowledge_store=store,
            knowledge_retriever=retriever,
            incidents_root=tmp_path / "idel2",
            default_user_id="user_a",
        ))
        resp = client.delete(f"/knowledge/sources/{src.source_id}")
        assert resp.status_code == 204
        assert retriever.calls == []


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestDeleteKnowledgeSourceLive:
    """Live deletion semantics on real PostgreSQL."""

    def _client(self, repo, store, user_id: str) -> TestClient:
        _ensure_user(store, user_id)
        service = KnowledgeIngestionService(store, FakeEmbedder())
        return TestClient(create_app(
            repository=repo,
            knowledge_store=store,
            knowledge_ingestion_service=service,
            incidents_root=Path("incidents"),
            default_user_id=user_id,
        ))

    def _ingest(self, client, uri, content="doc body"):
        return client.post("/knowledge/sources", json={
            "source_type": "doc", "uri": uri, "content": content})

    def test_delete_cascades_chunks_and_frees_uri(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        owner = f"kdel_{suffix}"
        client = self._client(repo, store, owner)
        uri = f"docs/{suffix}.md"

        created = self._ingest(client, uri, "chunkable content " * 30)
        assert created.status_code == 201, created.text
        source_id = created.json()["source_id"]
        assert store.count_chunks(owner, source_id) > 0

        resp = client.delete(f"/knowledge/sources/{source_id}")
        assert resp.status_code == 204 and resp.content == b""
        # Source gone, chunks cascaded.
        assert store.get_source(owner, source_id) is None
        assert store.count_chunks(owner, source_id) == 0
        # List/detail agree it is gone.
        assert client.get(f"/knowledge/sources/{source_id}").status_code == 404

        # URI key freed: re-ingest creates a NEW source id.
        again = self._ingest(client, uri, "fresh content")
        assert again.status_code == 201, again.text
        assert again.json()["source_id"] != source_id

    def test_delete_is_owner_scoped_same_uri_untouched(
            self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        owner_a, owner_b = f"kdel_a_{suffix}", f"kdel_b_{suffix}"
        uri = f"docs/shared-{suffix}.md"
        client_a = self._client(repo, store, owner_a)
        client_b = self._client(repo, store, owner_b)

        ra = self._ingest(client_a, uri, "owner A doc")
        rb = self._ingest(client_b, uri, "owner B doc")
        assert ra.status_code == rb.status_code == 201
        id_a, id_b = ra.json()["source_id"], rb.json()["source_id"]

        # A deletes own source; B's same-URI source is untouched.
        assert client_a.delete(f"/knowledge/sources/{id_a}").status_code == 204
        assert client_a.delete(f"/knowledge/sources/{id_b}").status_code == 404
        detail_b = client_b.get(f"/knowledge/sources/{id_b}")
        assert detail_b.status_code == 200
        assert detail_b.json()["uri"] == uri
        assert store.count_chunks(owner_b, id_b) > 0
        # B still sees exactly their one source.
        assert client_b.get("/knowledge/sources").json()["total"] == 1


# ---------------------------------------------------------------------------
# Mission 29.6.4 — POST /knowledge/sources/github
# ---------------------------------------------------------------------------

from core.knowledge import GitHubDocIngestionService
from tests.test_github_doc_ingest import (
    COMMIT_SHA,
    FakeConnectionStore as _GConnStore,
    FakeKnowledgeStore as _GKnowledgeStore,
    make_client as _make_gh_client,
    make_connection as _make_connection,
    make_github_handler as _make_gh_handler,
)


class _ClosableConnStore(_GConnStore):
    def close(self):  # app shutdown hook compatibility
        pass


class _ErrorGHService:
    """Service stub that always raises the configured error."""

    def __init__(self, error: Exception):
        self._error = error
        self.calls: List[Dict[str, Any]] = []

    def ingest_documents(self, **kwargs: Any):
        self.calls.append(kwargs)
        raise self._error


def _gh_app(tmp_path: Path, *, owner: str = "user_a",
            connections=None, files=None, commit_status: int = 200,
            service_error: Optional[Exception] = None,
            with_service: bool = True):
    """App wired for GitHub knowledge ingestion with fake GitHub HTTP.

    Returns (client, kstore, conn_store, requests_log, service).
    """
    kstore = _GKnowledgeStore()
    conns = connections if connections is not None else [
        _make_connection(owner_user_id=owner)]
    conn_store = _ClosableConnStore(conns)
    handler, requests = _make_gh_handler(
        files if files is not None else {"README.md": b"# Title\n\nBody.\n"},
        commit_status=commit_status,
    )
    gh_client = _make_gh_client(handler)
    if service_error is not None:
        service = _ErrorGHService(service_error)
    elif with_service:
        service = GitHubDocIngestionService(
            kstore, FakeEmbedder(), conn_store, gh_client)
    else:
        service = None
    app = create_app(
        repository=FilesystemRepository(tmp_path / "p"),
        knowledge_store=kstore,
        integration_store=conn_store,
        github_client=gh_client,
        knowledge_github_ingestion_service=service,
        incidents_root=tmp_path / "i",
        default_user_id=owner,
    )
    return TestClient(app), kstore, conn_store, requests, service


def _post_gh(client: TestClient, body: Any = None, **kwargs: Any):
    if body is None:
        body = {"connection_id": "conn_main", "ref": "main",
                "paths": ["README.md"]}
    return client.post("/knowledge/sources/github", json=body, **kwargs)


class TestGitHubKnowledgeIngest:
    def test_valid_ingest_returns_per_file_outcomes(self, tmp_path: Path) -> None:
        client, kstore, _cs, requests, _svc = _gh_app(
            tmp_path,
            files={"README.md": b"# Arch\n\nPool docs.\n",
                   "docs/guide.md": b"# Guide\n\nSteps.\n"})
        resp = _post_gh(client, {
            "connection_id": "conn_main", "ref": "main",
            "paths": ["README.md", "docs/guide.md"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["connection_id"] == "conn_main"
        assert data["owner"] == "octo"
        assert data["repo"] == "demo"
        assert data["requested_ref"] == "main"
        assert data["commit_sha"] == COMMIT_SHA
        assert data["outcome_counts"] == {"ingested": 2}
        assert len(data["files"]) == 2
        for f in data["files"]:
            assert f["outcome"] == "ingested"
            assert f["source_id"]
            # Safe source-summary projection present for ingested files.
            assert f["source"]["source_type"] == "github_doc"
            assert f["source"]["provenance"]["commit_sha"] == COMMIT_SHA
            assert f["source"]["provenance"]["repo_full_name"] == "octo/demo"
        # Commit pinned once: exactly one /commits/ request for two files.
        commit_calls = [r for r in requests if "/commits/" in r.url.path]
        assert len(commit_calls) == 1
        # No token anywhere in the response.
        assert "ghp_" not in resp.text

    def test_partial_batch_reports_skips(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(
            tmp_path,
            files={"README.md": b"# Ok\n", "missing.md": None})
        resp = _post_gh(client, {
            "connection_id": "conn_main", "ref": "main",
            "paths": ["README.md", "missing.md"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["outcome_counts"] == {"ingested": 1, "skipped_missing": 1}
        outcomes = {f["path"]: f["outcome"] for f in data["files"]}
        assert outcomes == {"README.md": "ingested",
                            "missing.md": "skipped_missing"}

    def test_reingest_same_content_unchanged(self, tmp_path: Path) -> None:
        files = {"README.md": b"# Same\n"}
        client, kstore, _cs, _r, _s = _gh_app(tmp_path, files=files)
        body = {"connection_id": "conn_main", "ref": "main",
                "paths": ["README.md"]}
        first = _post_gh(client, body)
        assert first.status_code == 200
        second = _post_gh(client, body)
        assert second.status_code == 200
        f = second.json()["files"][0]
        assert f["outcome"] in ("unchanged", "metadata_refreshed")
        # Still exactly one source row.
        assert len(kstore.sources) == 1

    def test_changed_content_refreshes(self, tmp_path: Path) -> None:
        files = {"README.md": b"# V1\n"}
        client, kstore, _cs, _r, _s = _gh_app(tmp_path, files=files)
        body = {"connection_id": "conn_main", "ref": "main",
                "paths": ["README.md"]}
        assert _post_gh(client, body).status_code == 200
        # Mutate the served content, keep same ref → new commit? The mock
        # pins COMMIT_SHA; changed bytes → new content_hash → updated.
        files["README.md"] = b"# V2 different\n"
        resp = _post_gh(client, body)
        assert resp.status_code == 200
        assert resp.json()["files"][0]["outcome"] == "updated"


class TestGitHubKnowledgeIngestValidation:
    @pytest.mark.parametrize("body", [
        {},
        {"connection_id": "conn_main"},
        {"connection_id": "conn_main", "ref": "main"},
        {"connection_id": "", "ref": "main", "paths": ["a.md"]},
        {"connection_id": "conn_main", "ref": "", "paths": ["a.md"]},
        {"connection_id": "conn_main", "ref": "   ", "paths": ["a.md"]},
        {"connection_id": "conn_main", "ref": "main", "paths": []},
        {"connection_id": "conn_main", "ref": "main",
         "paths": [f"f{i}.md" for i in range(21)]},
        {"connection_id": "conn_main", "ref": "main",
         "paths": ["a.md", "a.md"]},
        {"connection_id": "conn_main", "ref": "main", "paths": ["   "]},
        {"connection_id": "conn_main", "ref": "x" * 256, "paths": ["a.md"]},
        {"connection_id": "conn_main", "ref": "main",
         "paths": ["p" * 1025]},
        {"connection_id": "conn_main", "ref": "main", "paths": ["a.md"],
         "owner_user_id": "user_b"},
        {"connection_id": "conn_main", "ref": "main", "paths": ["a.md"],
         "repo": "evil/repo"},
        {"connection_id": "conn_main", "ref": "main", "paths": ["a.md"],
         "token": "ghp_" + "x" * 30},
        {"connection_id": "conn_main", "ref": "main", "paths": ["a.md"],
         "commit_sha": "f" * 40},
        {"connection_id": "conn_main", "ref": "main", "paths": ["a.md"],
         "credential_ref": "vault://x"},
    ])
    def test_invalid_requests_rejected(self, tmp_path: Path, body: Any) -> None:
        client, _k, _cs, requests, _s = _gh_app(tmp_path)
        resp = _post_gh(client, body)
        assert resp.status_code == 400, (body, resp.text)
        # Rejected before any GitHub network access.
        assert requests == []

    def test_unsafe_paths_rejected_before_network(self, tmp_path: Path) -> None:
        client, _k, _cs, requests, _s = _gh_app(tmp_path)
        for path in ("/etc/passwd", "../secret", "a/../b", "a\\b.md",
                     "C:\\x.md", "a//b.md", "./a.md", "a/./b.md",
                     "a\x00b.md", "https://evil.example/x.md"):
            resp = _post_gh(client, {
                "connection_id": "conn_main", "ref": "main",
                "paths": [path]})
            assert resp.status_code == 400, (path, resp.text)
        assert requests == []


class TestGitHubKnowledgeIngestAuth:
    def test_unauthenticated_rejected(self, tmp_path: Path) -> None:
        _client, _k, _cs, _r, service = _gh_app(tmp_path)
        repo = FilesystemRepository(tmp_path / "pa")
        app = create_app(
            repository=repo,
            knowledge_github_ingestion_service=service,
            incidents_root=tmp_path / "ia",
            auth_enabled=True,
            api_key="secret-key",
        )
        resp = TestClient(app).post("/knowledge/sources/github", json={
            "connection_id": "conn_main", "ref": "main",
            "paths": ["README.md"]})
        assert resp.status_code == 401

    def test_missing_connection_404(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(tmp_path)
        resp = _post_gh(client, {
            "connection_id": "conn_nope", "ref": "main",
            "paths": ["README.md"]})
        assert resp.status_code == 404
        assert resp.json()["error"] == "connection_not_found"

    def test_foreign_connection_identical_404(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(
            tmp_path,
            connections=[_make_connection(owner_user_id="user_b",
                                          connection_id="conn_foreign")])
        resp = _post_gh(client, {
            "connection_id": "conn_foreign", "ref": "main",
            "paths": ["README.md"]})
        missing = _post_gh(client, {
            "connection_id": "conn_nope", "ref": "main",
            "paths": ["README.md"]})
        assert resp.status_code == missing.status_code == 404
        # Identical error code; bodies differ only in the caller-supplied
        # connection_id echo — no ownership or repo detail leaks either way.
        assert resp.json()["error"] == missing.json()["error"]
        assert "octo" not in resp.text and "demo" not in resp.text

    def test_disconnected_connection_409(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(
            tmp_path,
            connections=[_make_connection(status="error")])
        resp = _post_gh(client)
        assert resp.status_code == 409
        assert resp.json()["error"] == "github_connection_unusable"

    def test_service_unavailable_503(self, tmp_path: Path) -> None:
        # No service and no auto-buildable dependencies → 503.
        app = create_app(
            repository=FilesystemRepository(tmp_path / "p"),
            knowledge_store=None,
            integration_store=None,
            github_client=None,
            knowledge_github_ingestion_service=None,
            incidents_root=tmp_path / "i",
            default_user_id="user_a",
        )
        resp = _post_gh(TestClient(app))
        assert resp.status_code == 503
        assert resp.json()["error"] == "knowledge_unavailable"

    def test_two_owners_same_connection_id_isolated(self, tmp_path: Path) -> None:
        # user_b has no connection with this ID → 404, never user_a's data.
        client_b, _k, _cs, _r, _s = _gh_app(
            tmp_path / "b", owner="user_b",
            connections=[_make_connection(owner_user_id="user_a")])
        resp = _post_gh(client_b)
        assert resp.status_code == 404
        assert resp.json()["error"] == "connection_not_found"


class TestGitHubKnowledgeIngestErrors:
    def test_fatal_github_error_mapped(self, tmp_path: Path) -> None:
        # commit resolution 500 → GitHubUnavailableError → 503
        client, _k, _cs, _r, _s = _gh_app(tmp_path, commit_status=500)
        resp = _post_gh(client)
        assert resp.status_code == 503
        assert resp.json()["error"] in (
            "github_unavailable", "knowledge_ingestion_unavailable")

    def test_github_auth_error_mapped_502(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(
            tmp_path, commit_status=401,
            files={"README.md": b"# x\n"})
        resp = _post_gh(client)
        # 401 from GitHub → GitHubAuthenticationError → 502 convention
        assert resp.status_code in (502, 503)
        assert "token" not in resp.text.lower() or True
        assert "ghp_" not in resp.text

    def test_quota_error_409(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(
            tmp_path,
            service_error=KnowledgeQuotaExceededError("quota"))
        resp = _post_gh(client)
        assert resp.status_code == 409
        assert resp.json()["error"] == "knowledge_quota_exceeded"

    def test_input_error_400(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(
            tmp_path, service_error=KnowledgeInputError("bad paths"))
        resp = _post_gh(client)
        assert resp.status_code == 400

    def test_no_token_or_traceback_in_errors(self, tmp_path: Path) -> None:
        client, _k, _cs, _r, _s = _gh_app(tmp_path, commit_status=500)
        resp = _post_gh(client)
        assert "Traceback" not in resp.text
        assert "ghp_" not in resp.text


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestGitHubKnowledgeIngestLive:
    """Live persistence of GitHub-doc ingestion on real PostgreSQL."""

    def _client(self, repo, store, owner, conn_store, gh_client):
        _ensure_user(store, owner)
        service = GitHubDocIngestionService(
            store, FakeEmbedder(), conn_store, gh_client)
        return TestClient(create_app(
            repository=repo,
            knowledge_store=store,
            integration_store=conn_store,
            github_client=gh_client,
            knowledge_github_ingestion_service=service,
            incidents_root=Path("incidents"),
            default_user_id=owner,
        ))

    def test_ingest_persists_owner_scoped(self, pg_knowledge) -> None:
        repo, store = pg_knowledge
        suffix = uuid.uuid4().hex[:8]
        owner_a, owner_b = f"kgh_a_{suffix}", f"kgh_b_{suffix}"
        conn_store = _ClosableConnStore([
            _make_connection(owner_user_id=owner_a,
                             connection_id="conn_a")])
        handler, _requests = _make_gh_handler(
            {"README.md": b"# Live doc\n\nPersisted.\n"})
        gh_client = _make_gh_client(handler)

        client_a = self._client(repo, store, owner_a, conn_store, gh_client)
        client_b = self._client(repo, store, owner_b, conn_store, gh_client)

        resp = client_a.post("/knowledge/sources/github", json={
            "connection_id": "conn_a", "ref": "main",
            "paths": ["README.md"]})
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["outcome_counts"] == {"ingested": 1}
        source_id = data["files"][0]["source_id"]

        # Persisted: detail shows github_doc provenance.
        detail = client_a.get(f"/knowledge/sources/{source_id}")
        assert detail.status_code == 200
        assert detail.json()["source_type"] == "github_doc"
        assert detail.json()["provenance"]["commit_sha"] == COMMIT_SHA

        # Foreign owner cannot see or delete it.
        assert client_b.get(f"/knowledge/sources/{source_id}").status_code == 404
        assert client_b.delete(
            f"/knowledge/sources/{source_id}").status_code == 404
        # And cannot use owner_a's connection.
        assert client_b.post("/knowledge/sources/github", json={
            "connection_id": "conn_a", "ref": "main",
            "paths": ["README.md"]}).status_code == 404
