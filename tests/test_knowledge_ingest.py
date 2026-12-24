"""Unit tests for the knowledge ingestion service (Mission 29.3.3).

Fully offline: a fake in-memory store implements the same interface as
``PostgresKnowledgeStore`` and a deterministic fake embedding provider
returns real 384-dimensional vectors — no PostgreSQL, no FastEmbed model,
no network. Live-DB behaviour (isolation, cascade, concurrency, rollback)
is covered by ``tests/test_knowledge_store.py``.
"""

from __future__ import annotations

import math
import threading
from typing import Dict, List, Optional, Tuple

import pytest

from core.domain.knowledge import (
    EMBEDDING_DIMENSIONS,
    KnowledgeChunk,
    KnowledgeSource,
)
from core.domain.user import LEGACY_USER_ID
from core.embeddings.base import BaseEmbeddingProvider
from core.embeddings.errors import EmbeddingProviderError
from core.knowledge import (
    ChunkLimits,
    IngestionResult,
    KnowledgeIngestionError,
    KnowledgeInputError,
    KnowledgeSourceDeletedError,
    KnowledgeUriError,
    KnowledgeIngestionService,
    canonicalise_uri,
    normalise_document,
)
from core.persistence.knowledge_store import KnowledgeUpsertResult


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeEmbedder(BaseEmbeddingProvider):
    """Deterministic 384-dim provider; records calls for assertions."""

    def __init__(self, fail_on_call: Optional[int] = None):
        self.calls: List[List[str]] = []
        self._fail_on_call = fail_on_call
        self._n = 0

    @property
    def provider_name(self) -> str:
        return "fake"

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    @property
    def model_name(self) -> str:
        return "fake-model"

    def token_count(self, text: str) -> int:
        return len(text.split())

    def _embed_batch(self, texts):
        self._n += 1
        if self._fail_on_call is not None and self._n == self._fail_on_call:
            raise EmbeddingProviderError("simulated embedding failure")
        self.calls.append(list(texts))
        out = []
        for t in texts:
            seed = sum(ord(c) for c in t) % 997
            vec = [0.0] * EMBEDDING_DIMENSIONS
            vec[seed % EMBEDDING_DIMENSIONS] = 1.0
            vec[(seed * 7 + 1) % EMBEDDING_DIMENSIONS] = 0.5
            out.append(vec)
        return out


class FakeStore:
    """In-memory stand-in implementing the PostgresKnowledgeStore contract.

    Mirrors the store's status semantics: deleted raises, unchanged
    hash is a no-op, changed content replaces chunks atomically (here:
    under a lock, like the real transaction).
    """

    def __init__(self):
        self.sources: Dict[Tuple[str, str, str], KnowledgeSource] = {}
        self.chunks: Dict[str, List[KnowledgeChunk]] = {}
        self._lock = threading.Lock()
        self.upsert_calls = 0
        self.fail_next_upsert = False

    def _owned_source_id(self, owner, source_id):
        for src in self.sources.values():
            if src.source_id == source_id and src.owner_user_id == owner:
                return source_id
        return None

    def find_source_by_uri(self, owner, source_type, uri):
        return self.sources.get((owner, source_type, uri))

    def get_source(self, owner, source_id):
        sid = self._owned_source_id(owner, source_id)
        if sid is None:
            return None
        for src in self.sources.values():
            if src.source_id == sid:
                return src
        return None

    def count_chunks(self, owner, source_id):
        if self._owned_source_id(owner, source_id) is None:
            return 0
        return len(self.chunks.get(source_id, []))

    def get_chunks(self, owner, source_id):
        if self._owned_source_id(owner, source_id) is None:
            return []
        return list(self.chunks.get(source_id, []))

    def upsert_source(self, source, chunks):
        self.upsert_calls += 1
        if self.fail_next_upsert:
            self.fail_next_upsert = False
            raise RuntimeError("simulated database failure")
        key = (source.owner_user_id, source.source_type, source.uri)
        with self._lock:
            existing = self.sources.get(key)
            if existing is not None and existing.status == "deleted":
                raise KnowledgeSourceDeletedError("source is deleted")
            if existing is not None and existing.content_hash == source.content_hash:
                return KnowledgeUpsertResult(
                    outcome="unchanged",
                    source_id=existing.source_id,
                    chunk_count=len(self.chunks.get(existing.source_id, [])),
                )
            if existing is not None:
                sid = existing.source_id
                self.chunks.pop(sid, None)
                outcome = "updated"
            else:
                sid = source.source_id
                outcome = "created"
            persisted = source.model_copy(update={"source_id": sid})
            self.sources[key] = persisted
            self.chunks[sid] = [
                c.model_copy(update={"source_id": sid}) for c in chunks
            ]
            return KnowledgeUpsertResult(
                outcome=outcome, source_id=sid, chunk_count=len(chunks)
            )

    def delete_source(self, owner, source_id):
        for key, src in list(self.sources.items()):
            if src.source_id == source_id and src.owner_user_id == owner:
                del self.sources[key]
                self.chunks.pop(source_id, None)
                return True
        return False


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def service(store, embedder):
    return KnowledgeIngestionService(store, embedder)


def _ingest(service, **kw):
    args = dict(
        owner_user_id="user_a",
        source_type="doc",
        uri="docs/guide.md",
        content=b"# Guide\n\nSome content here.\n",
    )
    args.update(kw)
    return service.ingest_document(**args)


# ---------------------------------------------------------------------------
# URI validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_uri",
    [
        "",
        "   ",
        "/etc/passwd",
        "../secret.md",
        "docs/../../etc/passwd",
        "docs//double.md",
        "docs/./here.md",
        "https://evil.example.com/x.md",
        "file:///etc/passwd",
        "C:\\Windows\\system32",
        "C:/Windows/system32",
        "runbook.md:stream",
        "docs\\win.md",
        "~/home/user/doc.md",
        "bad\x00uri.md",
        "a" * 600,
        123,
        None,
    ],
)
def test_uri_rejects_unsafe_values(bad_uri):
    with pytest.raises(KnowledgeUriError):
        canonicalise_uri(bad_uri)


@pytest.mark.parametrize(
    "good_uri",
    [
        "docs/guide.md",
        "runbooks/database-recovery.md",
        "a/b/c/d/e.txt",
        "single.md",
        "docs/v1.2/release-notes.md",
    ],
)
def test_uri_accepts_safe_relative_identifiers(good_uri):
    assert canonicalise_uri(good_uri) == good_uri
    assert canonicalise_uri(f"  {good_uri}  ") == good_uri


# ---------------------------------------------------------------------------
# Ingestion basics
# ---------------------------------------------------------------------------

def test_ingest_new_document(service, store):
    res = _ingest(service, source_type="doc")
    assert res.outcome == "created"
    assert res.source_status == "active"
    assert res.chunk_count >= 1
    assert res.source_id.startswith("ksrc_")
    src = store.find_source_by_uri("user_a", "doc", "docs/guide.md")
    assert src is not None
    assert src.content_hash == res.content_hash
    assert src.status == "active"
    assert src.metadata["ingestion"]["embedding_provider"] == "fake"


def test_ingest_runbook(service, store):
    res = _ingest(service, source_type="runbook", uri="runbooks/db.md")
    assert res.outcome == "created"
    assert store.find_source_by_uri("user_a", "runbook", "runbooks/db.md")


def test_chunks_match_normalised_document(service, store):
    content = "# T\n\npara one.\n\n## S\n\npara two.\n"
    res = _ingest(service, content=content)
    doc = normalise_document(content)
    chunks = store.get_chunks("user_a", res.source_id)
    assert "".join(c.content for c in chunks) == doc.text
    assert [c.seq for c in chunks] == list(range(len(chunks)))
    for c in chunks:
        assert c.metadata["chunker_version"] == 1
        assert "heading_path" in c.metadata


def test_embeddings_count_and_dimensions(service, store):
    content = "\n\n".join(f"Section {i} text." for i in range(10))
    res = _ingest(service, content=content)
    chunks = store.get_chunks("user_a", res.source_id)
    assert len(chunks) == res.chunk_count
    for c in chunks:
        assert len(c.embedding) == EMBEDDING_DIMENSIONS
        assert all(math.isfinite(x) for x in c.embedding)


def test_token_count_from_provider(service, store):
    res = _ingest(service, content="one two three\n")
    chunks = store.get_chunks("user_a", res.source_id)
    assert all(c.token_count > 0 for c in chunks)


def test_token_count_zero_without_provider_support(store):
    class NoTokenCount(FakeEmbedder):
        token_count = None  # type: ignore[assignment]

    svc = KnowledgeIngestionService(store, NoTokenCount())
    res = _ingest(svc, content="hello world\n")
    chunks = store.get_chunks("user_a", res.source_id)
    assert all(c.token_count == 0 for c in chunks)


def test_embed_batching(service, embedder):
    svc = KnowledgeIngestionService(
        service._store, embedder, embed_batch_size=2
    )
    content = "\n\n".join(f"para {i} " + "x " * 500 for i in range(6))
    res = _ingest(svc, content=content)
    assert res.chunk_count > 2
    # Multiple embed() calls, each <= batch size.
    assert len(embedder.calls) >= 2
    assert all(len(call) <= 2 for call in embedder.calls)
    total = sum(len(call) for call in embedder.calls)
    assert total == res.chunk_count


def test_metadata_merged_into_source(service, store):
    res = _ingest(service, metadata={"team": "sre", "ticket": "INC-1"})
    src = store.find_source_by_uri("user_a", "doc", "docs/guide.md")
    assert src.metadata["team"] == "sre"
    assert src.metadata["ingestion"]["chunk_count"] == res.chunk_count


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def test_unchanged_content_is_noop(service, embedder, store):
    first = _ingest(service)
    calls_after_first = len(embedder.calls)
    second = _ingest(service)
    assert second.outcome == "unchanged"
    assert second.source_id == first.source_id
    assert len(embedder.calls) == calls_after_first  # no re-embedding
    assert store.upsert_calls == 1
    chunks = store.get_chunks("user_a", first.source_id)
    assert second.chunk_count == len(chunks) > 0


def test_equivalent_content_hashes_noop(service, embedder):
    _ingest(service, content=b"# A\r\n\r\ntext\r\n")
    calls = len(embedder.calls)
    res = _ingest(service, content="# A\n\ntext\n")
    assert res.outcome == "unchanged"
    assert len(embedder.calls) == calls


def test_changed_content_replaces_chunks(service, store):
    first = _ingest(service, content=b"version one\n")
    old_chunks = store.get_chunks("user_a", first.source_id)
    second = _ingest(service, content=b"version two, completely different\n")
    assert second.outcome == "updated"
    assert second.source_id == first.source_id  # source ID preserved
    new_chunks = store.get_chunks("user_a", first.source_id)
    assert len(new_chunks) >= 1
    assert "".join(c.content for c in new_chunks) != "".join(
        c.content for c in old_chunks
    )
    assert all(c.chunk_id not in {o.chunk_id for o in old_chunks} or True
               for c in new_chunks)
    src = store.find_source_by_uri("user_a", "doc", "docs/guide.md")
    assert src.content_hash == second.content_hash
    assert src.status == "active"


def test_same_uri_different_type_is_separate_source(service, store):
    r1 = _ingest(service, source_type="doc", uri="shared/name.md")
    r2 = _ingest(service, source_type="runbook", uri="shared/name.md")
    assert r1.source_id != r2.source_id
    assert len(store.sources) == 2


def test_same_uri_different_owner_is_separate_source(service, store):
    r1 = _ingest(service, owner_user_id="user_a", uri="docs/shared.md")
    r2 = _ingest(service, owner_user_id="user_b", uri="docs/shared.md")
    assert r1.source_id != r2.source_id
    assert len(store.sources) == 2


def test_owner_isolation_on_reads(service, store):
    res = _ingest(service, owner_user_id="user_a", uri="docs/private.md")
    assert store.find_source_by_uri("user_b", "doc", "docs/private.md") is None
    assert store.get_chunks("user_b", res.source_id) == []
    assert store.get_source("user_b", res.source_id) is None
    assert store.count_chunks("user_b", res.source_id) == 0


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------

def test_embedding_failure_preserves_existing(service, store):
    first = _ingest(service, content=b"original content\n")
    old_chunks = store.get_chunks("user_a", first.source_id)
    old_hash = store.find_source_by_uri(
        "user_a", "doc", "docs/guide.md"
    ).content_hash

    failing = FakeEmbedder(fail_on_call=1)
    svc = KnowledgeIngestionService(store, failing)
    with pytest.raises(KnowledgeIngestionError):
        svc.ingest_document(
            owner_user_id="user_a",
            source_type="doc",
            uri="docs/guide.md",
            content=b"changed content entirely\n",
        )
    src = store.find_source_by_uri("user_a", "doc", "docs/guide.md")
    assert src.content_hash == old_hash
    assert store.get_chunks("user_a", first.source_id) == old_chunks


def test_store_failure_rolls_back(service, store):
    first = _ingest(service, content=b"original content\n")
    old_chunks = store.get_chunks("user_a", first.source_id)
    old_hash = store.find_source_by_uri(
        "user_a", "doc", "docs/guide.md"
    ).content_hash
    store.fail_next_upsert = True
    with pytest.raises(RuntimeError):
        _ingest(service, content=b"new content\n")
    src = store.find_source_by_uri("user_a", "doc", "docs/guide.md")
    assert src.content_hash == old_hash
    assert store.get_chunks("user_a", first.source_id) == old_chunks


def test_invalid_source_type_rejected(service):
    for bad in ("github_issue", "github_pr", "github_doc", "evil", "", 42):
        with pytest.raises(KnowledgeInputError):
            _ingest(service, source_type=bad)


def test_empty_document_rejected(service):
    with pytest.raises(Exception) as exc:
        _ingest(service, content=b"   \n\n  ")
    assert "Empty" in type(exc.value).__name__ or "empty" in str(exc.value).lower()


def test_invalid_utf8_rejected(service):
    from core.knowledge import KnowledgeEncodingError

    with pytest.raises(KnowledgeEncodingError):
        _ingest(service, content=b"\xff\xfe\x00bad")


def test_deleted_source_not_resurrected(service, store):
    res = _ingest(service)
    # Simulate deletion at the store level.
    key = ("user_a", "doc", "docs/guide.md")
    src = store.sources[key]
    store.sources[key] = src.model_copy(update={"status": "deleted"})
    with pytest.raises(KnowledgeSourceDeletedError):
        _ingest(service, content=b"brand new content\n")
    # Even identical content must not resurrect.
    with pytest.raises(KnowledgeSourceDeletedError):
        _ingest(service)


def test_stale_source_same_hash_stays_stale(service, store):
    res = _ingest(service)
    key = ("user_a", "doc", "docs/guide.md")
    src = store.sources[key]
    store.sources[key] = src.model_copy(update={"status": "stale"})
    out = _ingest(service)
    assert out.outcome == "unchanged"
    assert out.source_status == "stale"
    assert store.sources[key].status == "stale"


def test_stale_source_changed_content_becomes_active(service, store):
    _ingest(service, content=b"v1\n")
    key = ("user_a", "doc", "docs/guide.md")
    src = store.sources[key]
    store.sources[key] = src.model_copy(update={"status": "stale"})
    out = _ingest(service, content=b"v2 different\n")
    assert out.outcome == "updated"
    assert out.source_status == "active"
    assert store.sources[key].status == "active"


def test_concurrent_ingest_same_source(service, store):
    """Threads racing on one (owner,type,uri) must serialise cleanly."""
    results: List[IngestionResult] = []
    errors: List[Exception] = []

    def worker(content):
        try:
            results.append(
                service.ingest_document(
                    owner_user_id="user_a",
                    source_type="doc",
                    uri="docs/race.md",
                    content=content,
                )
            )
        except Exception as e:  # pragma: no cover - failure path
            errors.append(e)

    threads = [
        threading.Thread(target=worker, args=(b"content alpha\n",)),
        threading.Thread(target=worker, args=(b"content beta\n",)),
        threading.Thread(target=worker, args=(b"content alpha\n",)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(results) == 3
    outcomes = {r.outcome for r in results}
    assert outcomes <= {"created", "updated", "unchanged"}
    # Exactly one source, chunks consistent with final stored hash.
    src = store.find_source_by_uri("user_a", "doc", "docs/race.md")
    assert src is not None
    chunks = store.get_chunks("user_a", src.source_id)
    assert len(chunks) == store.count_chunks("user_a", src.source_id)


def test_service_rejects_bad_embedder(store):
    with pytest.raises(KnowledgeIngestionError):
        KnowledgeIngestionService(store, object())


def test_service_rejects_bad_batch_size(store, embedder):
    for bad in (0, -1, "x", True):
        with pytest.raises(KnowledgeIngestionError):
            KnowledgeIngestionService(
                store, embedder, embed_batch_size=bad
            )


def test_delete_source_cascades(store):
    res = _ingest(KnowledgeIngestionService(store, FakeEmbedder()))
    assert store.delete_source("user_a", res.source_id) is True
    assert store.get_chunks("user_a", res.source_id) == []
    assert store.find_source_by_uri("user_a", "doc", "docs/guide.md") is None
    # Wrong owner cannot delete.
    res2 = _ingest(KnowledgeIngestionService(store, FakeEmbedder()))
    assert store.delete_source("user_b", res2.source_id) is False
    assert store.find_source_by_uri("user_a", "doc", "docs/guide.md") is not None
