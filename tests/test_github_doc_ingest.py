"""Unit tests for GitHub documentation ingestion (Mission 29.3.4).

Fully offline: the real ``GitHubClient`` runs against ``httpx.MockTransport``
(same pattern as ``tests/test_github_client.py``), connections come from a
fake owner-scoped store, and persistence uses an in-memory fake implementing
the ``PostgresKnowledgeStore`` contract including metadata refresh. No real
GitHub token, no network, no PostgreSQL, no model download.

Live-DB coverage (metadata refresh preserving chunks/embeddings, concurrency,
owner isolation) lives in ``tests/test_knowledge_store.py``.
"""

from __future__ import annotations

import base64
from typing import Any, Dict, List, Optional

import httpx
import pytest

from core.domain.user import effective_owner_user_id
from core.integrations.github_client import GitHubClient
from core.integrations.repository_store import (
    STATUS_CONNECTED,
    STATUS_DISABLED,
    GitHubConnection,
)
from core.knowledge import (
    GITHUB_DOC_SOURCE_TYPE,
    MAX_GITHUB_DOC_FILES,
    GitHubDocIngestionService,
    KnowledgeIngestionError,
    KnowledgeInputError,
    KnowledgeSourceDeletedError,
    KnowledgeUriError,
)
from core.knowledge.github_ingest import (
    OUTCOME_FAILED,
    OUTCOME_INGESTED,
    OUTCOME_METADATA_REFRESHED,
    OUTCOME_SKIPPED_AGGREGATE_LIMIT,
    OUTCOME_SKIPPED_BINARY,
    OUTCOME_SKIPPED_MISSING,
    OUTCOME_SKIPPED_OVERSIZED,
    OUTCOME_UNCHANGED,
    OUTCOME_UPDATED,
)
from core.persistence.knowledge_store import KnowledgeStoreError, KnowledgeUpsertResult

from tests.test_knowledge_ingest import FakeEmbedder, FakeStore

COMMIT_SHA = "a" * 40
COMMIT_SHA_V2 = "b" * 40
OWNER = "octo"
REPO = "demo"
TOKEN = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"

DOC_A = b"# Architecture\n\nThe service uses a pool.\n"
DOC_B = b"# Runbook\n\nRestart the worker.\n"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeConnectionStore:
    """Owner-scoped stand-in for IntegrationStore."""

    def __init__(self, connections: List[GitHubConnection]):
        self._by_id = {c.connection_id: c for c in connections}

    def get(self, connection_id, owner_user_id=None):
        conn = self._by_id.get(connection_id)
        if conn is None:
            return None
        if owner_user_id is not None and effective_owner_user_id(
            conn.owner_user_id
        ) != effective_owner_user_id(owner_user_id):
            return None
        return conn


class FakeKnowledgeStore(FakeStore):
    """FakeStore + the metadata-refresh contract of PostgresKnowledgeStore."""

    def refresh_source_metadata(
        self,
        owner_user_id,
        source_type,
        uri,
        metadata,
        expected_content_hash=None,
    ):
        key = (owner_user_id, source_type, uri)
        src = self.sources.get(key)
        if src is None:
            return None
        if src.status == "deleted":
            raise KnowledgeSourceDeletedError("source is deleted")
        if (
            expected_content_hash is not None
            and src.content_hash != expected_content_hash
        ):
            return "conflict"
        if src.metadata == metadata:
            return "unchanged"
        self.sources[key] = src.model_copy(
            update={
                "metadata": dict(metadata),
                "updated_at": "2999-01-01T00:00:00+00:00",
            }
        )
        return "metadata_refreshed"

    def upsert_source(self, source, chunks):
        # Mirror the real store's metadata-refresh-on-same-hash semantics so
        # the fake cannot hide a regression in that path.
        key = (source.owner_user_id, source.source_type, source.uri)
        existing = self.sources.get(key)
        if (
            existing is not None
            and existing.status != "deleted"
            and existing.content_hash == source.content_hash
        ):
            if existing.metadata != source.metadata:
                self.sources[key] = existing.model_copy(
                    update={
                        "metadata": dict(source.metadata),
                        "updated_at": "2999-01-01T00:00:00+00:00",
                    }
                )
                return KnowledgeUpsertResult(
                    outcome="metadata_refreshed",
                    source_id=existing.source_id,
                    chunk_count=len(self.chunks.get(existing.source_id, [])),
                )
            return KnowledgeUpsertResult(
                outcome="unchanged",
                source_id=existing.source_id,
                chunk_count=len(self.chunks.get(existing.source_id, [])),
            )
        return super().upsert_source(source, chunks)


# ---------------------------------------------------------------------------
# GitHub MockTransport
# ---------------------------------------------------------------------------

def _file_payload(raw: bytes, path: str, declared_size: Optional[int] = None):
    encoded = base64.b64encode(raw).decode("ascii")
    return {
        "type": "file",
        "encoding": "base64",
        "size": len(raw) if declared_size is None else declared_size,
        "content": encoded,
        "sha": f"blobsha_{path}",
        "path": path,
        "name": path.rsplit("/", 1)[-1],
    }


def make_github_handler(
    files: Dict[str, Any],
    *,
    sha: str = COMMIT_SHA,
    commit_status: int = 200,
    commit_error: Optional[dict] = None,
):
    """Build a MockTransport handler + request log.

    ``files`` maps repo-relative path -> bytes payload, ``None`` (404), or
    ``{"raw": bytes, "declared_size": int}`` for oversized declarations.
    """
    requests: List[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if "/commits/" in path:
            if commit_status != 200:
                return httpx.Response(
                    commit_status, json=commit_error or {"message": "error"}
                )
            return httpx.Response(
                200,
                json={
                    "sha": sha,
                    "html_url": f"https://github.com/{OWNER}/{REPO}/commit/{sha}",
                    "commit": {"message": "docs", "author": {}},
                },
            )
        if "/contents/" in path:
            rel = path.split("/contents/", 1)[1]
            spec = files.get(rel, None)
            if spec is None:
                return httpx.Response(404, json={"message": "Not Found"})
            if isinstance(spec, dict):
                return httpx.Response(
                    200, json=_file_payload(spec["raw"], rel, spec.get("declared_size"))
                )
            return httpx.Response(200, json=_file_payload(spec, rel))
        return httpx.Response(404, json={"message": "Not Found"})

    return handler, requests


def make_client(handler) -> GitHubClient:
    return GitHubClient(token=TOKEN, transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def make_connection(
    owner_user_id: str = "user_a",
    *,
    connection_id: str = "conn_main",
    owner: str = OWNER,
    repo: str = REPO,
    status: str = STATUS_CONNECTED,
    default_branch: str = "main",
) -> GitHubConnection:
    return GitHubConnection(
        connection_id=connection_id,
        label="main repo",
        owner=owner,
        repo=repo,
        default_branch=default_branch,
        status=status,
        owner_user_id=owner_user_id,
    )


@pytest.fixture
def kstore():
    return FakeKnowledgeStore()


@pytest.fixture
def embedder():
    return FakeEmbedder()


def make_service(kstore, embedder, handler, connections=None):
    conns = connections if connections is not None else [make_connection()]
    return GitHubDocIngestionService(
        kstore,
        embedder,
        connection_store=FakeConnectionStore(conns),
        github_client=make_client(handler),
    )


def ingest(service, **kw):
    args = dict(
        owner_user_id="user_a",
        connection_id="conn_main",
        paths=["docs/architecture.md"],
    )
    args.update(kw)
    return service.ingest_documents(**args)


# ---------------------------------------------------------------------------
# Happy path & provenance
# ---------------------------------------------------------------------------

def test_ingest_single_file(kstore, embedder):
    handler, requests = make_github_handler({"docs/architecture.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc)

    assert res.connection_id == "conn_main"
    assert res.owner == OWNER and res.repo == REPO
    assert res.requested_ref == "main"
    assert res.commit_sha == COMMIT_SHA
    assert len(res.files) == 1
    f = res.files[0]
    assert f.outcome == OUTCOME_INGESTED
    assert f.path == "docs/architecture.md"
    assert f.source_id and f.content_hash

    src = kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/docs/architecture.md"
    )
    assert src is not None
    assert src.status == "active"
    meta = src.metadata
    assert meta["connection_id"] == "conn_main"
    assert meta["repo_full_name"] == "octo/demo"
    assert meta["commit_sha"] == COMMIT_SHA
    assert meta["requested_ref"] == "main"
    assert meta["path"] == "docs/architecture.md"
    assert meta["file_sha"] == "blobsha_docs/architecture.md"
    assert meta["blob_url"].endswith(f"/blob/{COMMIT_SHA}/docs/architecture.md")
    assert meta["ingestion"]["embedding_provider"] == "fake"


def test_commit_resolved_once_and_all_fetches_pinned(kstore, embedder):
    files = {"a.md": DOC_A, "docs/b.md": DOC_B, "c.md": DOC_A}
    handler, requests = make_github_handler(files)
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["a.md", "docs/b.md", "c.md"])

    commit_calls = [r for r in requests if "/commits/" in r.url.path]
    content_calls = [r for r in requests if "/contents/" in r.url.path]
    assert len(commit_calls) == 1
    assert len(content_calls) == 3
    for r in content_calls:
        assert r.url.params.get("ref") == COMMIT_SHA
    assert {f.outcome for f in res.files} == {OUTCOME_INGESTED}


def test_explicit_ref_is_used(kstore, embedder):
    handler, requests = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["a.md"], ref="release/v1")
    assert res.requested_ref == "release/v1"
    commit_call = [r for r in requests if "/commits/" in r.url.path][0]
    assert commit_call.url.path.endswith("/commits/release%2Fv1") or (
        "release" in commit_call.url.path
    )


def test_owner_repo_come_from_connection(kstore, embedder):
    """Caller supplies only connection_id; API paths use stored owner/repo."""
    handler, requests = make_github_handler({"a.md": DOC_A})
    conn = make_connection(owner="other-owner", repo="other-repo")
    svc = make_service(kstore, embedder, handler, connections=[conn])
    res = ingest(svc, paths=["a.md"])
    assert res.owner == "other-owner" and res.repo == "other-repo"
    for r in requests:
        assert "/repos/other-owner/other-repo/" in r.url.path
    src = kstore.find_source_by_uri(
        "user_a",
        GITHUB_DOC_SOURCE_TYPE,
        "github/other-owner/other-repo/a.md",
    )
    assert src is not None


def test_user_metadata_merged_but_provenance_wins(kstore, embedder):
    handler, _ = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    ingest(
        svc,
        paths=["a.md"],
        metadata={"team": "docs", "commit_sha": "spoofed", "custom": 1},
    )
    src = kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/a.md"
    )
    assert src.metadata["team"] == "docs"
    assert src.metadata["custom"] == 1
    assert src.metadata["commit_sha"] == COMMIT_SHA  # provenance not spoofable


# ---------------------------------------------------------------------------
# Ownership enforcement
# ---------------------------------------------------------------------------

def test_foreign_connection_rejected(kstore, embedder):
    handler, requests = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc, owner_user_id="user_b")
    assert requests == []  # no network access for foreign connections


def test_missing_connection_rejected(kstore, embedder):
    handler, requests = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc, connection_id="nope")
    assert requests == []


def test_disconnected_connection_rejected(kstore, embedder):
    handler, requests = make_github_handler({"a.md": DOC_A})
    conn = make_connection(status=STATUS_DISABLED)
    svc = make_service(kstore, embedder, handler, connections=[conn])
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc)
    assert requests == []


def test_connection_id_must_be_nonempty(kstore, embedder):
    handler, _ = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    for bad in ("", "   ", None, 123):
        with pytest.raises(KnowledgeInputError):
            ingest(svc, connection_id=bad)


# ---------------------------------------------------------------------------
# Path validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "   ",
        "/abs/path.md",
        "../escape.md",
        "docs/../../etc/passwd",
        "docs//double.md",
        "docs/./here.md",
        "docs\\win.md",
        "~/home.md",
        "bad\x00path.md",
        "trailing/",
        123,
        None,
    ],
)
def test_unsafe_paths_rejected_before_network(kstore, embedder, bad_path):
    handler, requests = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeUriError):
        ingest(svc, paths=[bad_path])
    assert requests == []


def test_paths_must_be_sequence(kstore, embedder):
    handler, requests = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    for bad in ("a.md", b"a.md", 42, None, {"a.md": 1}):
        with pytest.raises(KnowledgeInputError):
            ingest(svc, paths=bad)
    with pytest.raises(KnowledgeInputError):
        ingest(svc, paths=[])
    assert requests == []


def test_duplicate_paths_deduplicated(kstore, embedder):
    handler, requests = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["a.md", "a.md", " a.md ".strip()])
    # "a.md" appears twice; stripped variant dedupes to the same entry.
    content_calls = [r for r in requests if "/contents/" in r.url.path]
    assert len(content_calls) == 1
    assert len(res.files) == 1


def test_too_many_unique_paths_rejected(kstore, embedder):
    handler, requests = make_github_handler({})
    svc = make_service(kstore, embedder, handler)
    paths = [f"docs/f{i}.md" for i in range(MAX_GITHUB_DOC_FILES + 1)]
    with pytest.raises(KnowledgeInputError):
        ingest(svc, paths=paths)
    assert requests == []


def test_exactly_max_paths_allowed(kstore, embedder):
    files = {f"docs/f{i}.md": DOC_A for i in range(MAX_GITHUB_DOC_FILES)}
    handler, _ = make_github_handler(files)
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=list(files))
    assert len(res.files) == MAX_GITHUB_DOC_FILES
    assert all(f.outcome == OUTCOME_INGESTED for f in res.files)


# ---------------------------------------------------------------------------
# Per-file outcomes
# ---------------------------------------------------------------------------

def test_binary_file_skipped_others_ingest(kstore, embedder):
    bad_utf8 = b"\xff\xfe\x00\x01binary"
    handler, _ = make_github_handler(
        {"img.bin": bad_utf8, "docs/ok.md": DOC_B}
    )
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["img.bin", "docs/ok.md"])
    by_path = {f.path: f for f in res.files}
    assert by_path["img.bin"].outcome == OUTCOME_SKIPPED_BINARY
    assert by_path["docs/ok.md"].outcome == OUTCOME_INGESTED


def test_missing_file_skipped_others_ingest(kstore, embedder):
    handler, _ = make_github_handler({"docs/ok.md": DOC_B})
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["gone.md", "docs/ok.md"])
    by_path = {f.path: f for f in res.files}
    assert by_path["gone.md"].outcome == OUTCOME_SKIPPED_MISSING
    assert by_path["docs/ok.md"].outcome == OUTCOME_INGESTED


def test_oversized_declared_size_skipped(kstore, embedder):
    handler, _ = make_github_handler(
        {"big.md": {"raw": DOC_A, "declared_size": 5 * 1024 * 1024}}
    )
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["big.md"])
    assert res.files[0].outcome == OUTCOME_SKIPPED_OVERSIZED
    assert kstore.sources == {}


def test_directory_path_fails_file_not_batch(kstore, embedder):
    """A path that resolves to a directory is a per-file failure."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/commits/" in path:
            return httpx.Response(200, json={"sha": COMMIT_SHA, "commit": {}})
        if "/contents/dir" in path:
            return httpx.Response(200, json=[{"name": "x"}])  # directory listing
        if "/contents/" in path:
            return httpx.Response(200, json=_file_payload(DOC_B, "ok.md"))
        return httpx.Response(404, json={})

    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["dir", "ok.md"])
    by_path = {f.path: f for f in res.files}
    assert by_path["dir"].outcome == OUTCOME_FAILED
    assert by_path["ok.md"].outcome == OUTCOME_INGESTED


def test_aggregate_byte_cap(kstore, embedder):
    """Once the 2 MiB aggregate decoded budget is spent, remaining files are
    skipped without fetching."""
    size = 150_000  # chars; ~125 chunks, under per-file and chunk limits
    files = {f"docs/f{i}.md": ("x" * size).encode() for i in range(14)}
    handler, requests = make_github_handler(files)
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=list(files))
    outcomes = [f.outcome for f in res.files]
    # 13 * 150000 = 1_950_000 < 2_097_152; the 14th would exceed. Its size is
    # only known after fetching, so it is fetched then skipped; any further
    # files would not be fetched at all.
    assert outcomes[-1] == OUTCOME_SKIPPED_AGGREGATE_LIMIT
    fetched = [
        r.url.path for r in requests if "/contents/" in r.url.path
    ]
    assert len(fetched) == 14


# ---------------------------------------------------------------------------
# Fatal vs non-fatal GitHub failures
# ---------------------------------------------------------------------------

def test_commit_resolution_failure_aborts(kstore, embedder):
    handler, _ = make_github_handler({"a.md": DOC_A}, commit_status=404)
    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc)
    assert kstore.sources == {}


def test_authentication_failure_aborts(kstore, embedder):
    handler, _ = make_github_handler(
        {"a.md": DOC_A},
        commit_status=401,
        commit_error={"message": "Bad credentials"},
    )
    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc)
    assert kstore.sources == {}


def test_rate_limit_aborts(kstore, embedder):
    handler, _ = make_github_handler(
        {"a.md": DOC_A},
        commit_status=403,
        commit_error={"message": "API rate limit exceeded"},
    )
    # 403 without Retry-After but rate-limit message may map to rate limit or
    # permission; either way it must abort, not produce per-file noise.
    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc)
    assert kstore.sources == {}


def test_fatal_error_mid_batch_aborts_remaining(kstore, embedder):
    """A permission failure on file 2 aborts the batch; file 1 stays valid."""
    state = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/commits/" in path:
            return httpx.Response(200, json={"sha": COMMIT_SHA, "commit": {}})
        if "/contents/" in path:
            state["n"] += 1
            if state["n"] == 2:
                return httpx.Response(403, json={"message": "Forbidden"})
            return httpx.Response(
                200, json=_file_payload(DOC_A, path.split("/contents/")[1])
            )
        return httpx.Response(404, json={})

    svc = make_service(kstore, embedder, handler)
    with pytest.raises(KnowledgeIngestionError):
        ingest(svc, paths=["one.md", "two.md", "three.md"])
    # First file persisted before the abort.
    assert kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/one.md"
    ) is not None


# ---------------------------------------------------------------------------
# Idempotency & provenance refresh
# ---------------------------------------------------------------------------

def test_reingest_same_commit_unchanged(kstore, embedder):
    handler, _ = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    r1 = ingest(svc, paths=["a.md"])
    calls = len(embedder.calls)
    upserts = kstore.upsert_calls
    r2 = ingest(svc, paths=["a.md"])
    f2 = r2.files[0]
    assert f2.outcome == OUTCOME_UNCHANGED
    assert f2.source_id == r1.files[0].source_id
    assert len(embedder.calls) == calls  # no re-embedding
    assert kstore.upsert_calls == upserts  # no write at all


def test_new_commit_same_content_refreshes_metadata(kstore, embedder):
    state = {"sha": COMMIT_SHA}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/commits/" in path:
            return httpx.Response(200, json={"sha": state["sha"], "commit": {}})
        if "/contents/" in path:
            return httpx.Response(
                200, json=_file_payload(DOC_A, path.split("/contents/")[1])
            )
        return httpx.Response(404, json={})

    svc = make_service(kstore, embedder, handler)
    r1 = ingest(svc, paths=["a.md"])
    src_id = r1.files[0].source_id
    chunks_before = kstore.get_chunks("user_a", src_id)
    calls = len(embedder.calls)

    state["sha"] = COMMIT_SHA_V2
    r2 = ingest(svc, paths=["a.md"])
    f2 = r2.files[0]
    assert f2.outcome == OUTCOME_METADATA_REFRESHED
    assert f2.source_id == src_id
    assert len(embedder.calls) == calls  # embeddings untouched

    src = kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/a.md"
    )
    assert src.metadata["commit_sha"] == COMMIT_SHA_V2
    assert src.metadata["requested_ref"] == "main"
    assert kstore.get_chunks("user_a", src_id) == chunks_before


def test_same_commit_same_provenance_stays_unchanged(kstore, embedder):
    """A second ingest at the same commit must not bump updated_at."""
    handler, _ = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    ingest(svc, paths=["a.md"])
    src = kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/a.md"
    )
    ts_before = src.updated_at
    res = ingest(svc, paths=["a.md"])
    assert res.files[0].outcome == OUTCOME_UNCHANGED
    src2 = kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/a.md"
    )
    assert src2.updated_at == ts_before


def test_changed_content_updates(kstore, embedder):
    state = {"content": DOC_A, "sha": COMMIT_SHA}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/commits/" in path:
            return httpx.Response(200, json={"sha": state["sha"], "commit": {}})
        if "/contents/" in path:
            return httpx.Response(
                200,
                json=_file_payload(state["content"], path.split("/contents/")[1]),
            )
        return httpx.Response(404, json={})

    svc = make_service(kstore, embedder, handler)
    r1 = ingest(svc, paths=["a.md"])
    src_id = r1.files[0].source_id
    old_chunks = kstore.get_chunks("user_a", src_id)

    state["content"] = b"# Architecture v2\n\nTotally different body.\n"
    state["sha"] = COMMIT_SHA_V2
    r2 = ingest(svc, paths=["a.md"])
    f2 = r2.files[0]
    assert f2.outcome == OUTCOME_UPDATED
    assert f2.source_id == src_id
    new_chunks = kstore.get_chunks("user_a", src_id)
    assert "".join(c.content for c in new_chunks) != "".join(
        c.content for c in old_chunks
    )
    src = kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/a.md"
    )
    assert src.metadata["commit_sha"] == COMMIT_SHA_V2
    assert src.content_hash == f2.content_hash


# ---------------------------------------------------------------------------
# Failure handling
# ---------------------------------------------------------------------------

def test_embedding_failure_marks_file_failed_others_ok(kstore, embedder):
    # fail_on_call=1 fails the first embed batch only.
    bad_embedder = FakeEmbedder(fail_on_call=1)
    handler, _ = make_github_handler({"one.md": DOC_A, "two.md": DOC_B})
    svc = make_service(kstore, bad_embedder, handler)
    res = ingest(svc, paths=["one.md", "two.md"])
    by_path = {f.path: f for f in res.files}
    assert by_path["one.md"].outcome == OUTCOME_FAILED
    assert by_path["two.md"].outcome == OUTCOME_INGESTED
    assert kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/one.md"
    ) is None
    assert kstore.find_source_by_uri(
        "user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/two.md"
    ) is not None


def test_store_failure_marks_file_failed(kstore, embedder):
    handler, _ = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)

    orig = kstore.upsert_source
    state = {"fail": True}

    def flaky(source, chunks):
        if state["fail"]:
            state["fail"] = False
            raise KnowledgeStoreError("simulated db failure")
        return orig(source, chunks)

    kstore.upsert_source = flaky  # type: ignore[assignment]
    res = ingest(svc, paths=["a.md"])
    assert res.files[0].outcome == OUTCOME_FAILED
    assert "simulated" in (res.files[0].detail or "")
    assert kstore.sources == {}


def test_deleted_source_not_resurrected(kstore, embedder):
    handler, _ = make_github_handler({"a.md": DOC_A})
    svc = make_service(kstore, embedder, handler)
    r1 = ingest(svc, paths=["a.md"])
    key = ("user_a", GITHUB_DOC_SOURCE_TYPE, "github/octo/demo/a.md")
    src = kstore.sources[key]
    kstore.sources[key] = src.model_copy(update={"status": "deleted"})
    res = ingest(svc, paths=["a.md"])
    assert res.files[0].outcome == OUTCOME_FAILED
    assert "deleted" in (res.files[0].detail or "")
    assert r1.files[0].source_id == res.files[0].source_id


def test_normalise_failure_marks_file_failed(kstore, embedder):
    """Content exceeding knowledge limits is a per-file failure."""
    huge = b"x" * 900_000  # > 800k normalised-char limit
    handler, _ = make_github_handler({"huge.md": huge, "ok.md": DOC_B})
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["huge.md", "ok.md"])
    by_path = {f.path: f for f in res.files}
    assert by_path["huge.md"].outcome == OUTCOME_FAILED
    assert by_path["ok.md"].outcome == OUTCOME_INGESTED


def test_outcome_counts(kstore, embedder):
    handler, _ = make_github_handler(
        {"ok.md": DOC_A, "bin.md": b"\xff\xfe bad", "gone.md": None}
    )
    svc = make_service(kstore, embedder, handler)
    res = ingest(svc, paths=["ok.md", "bin.md", "gone.md"])
    counts = res.outcome_counts()
    assert counts[OUTCOME_INGESTED] == 1
    assert counts[OUTCOME_SKIPPED_BINARY] == 1
    assert counts[OUTCOME_SKIPPED_MISSING] == 1
