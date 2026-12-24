"""Unit tests for hybrid knowledge retrieval (Mission 29.4.1).

Fully offline: a fake store returns canned per-arm candidates and records
the arguments it was called with; a deterministic fake embedding provider
supplies 384-dim vectors. No PostgreSQL, no FastEmbed model, no network.
Live-SQL behaviour is covered in ``tests/test_knowledge_store.py``.
"""

from __future__ import annotations

from typing import List, Optional

import pytest
from pydantic import ValidationError

from core.domain.knowledge import (
    EMBEDDING_DIMENSIONS,
    KnowledgeSearchHit,
    KnowledgeSearchResponse,
)
from core.knowledge import (
    DEFAULT_RRF_K,
    KnowledgeInputError,
    KnowledgeRetriever,
    KnowledgeRetrievalError,
    fuse_rankings,
)
from core.persistence.knowledge_store import KnowledgeSearchCandidate

from tests.test_knowledge_ingest import FakeEmbedder


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeRetrievalStore:
    """Records search calls and returns canned candidate lists."""

    def __init__(self):
        self.semantic_calls: List[dict] = []
        self.keyword_calls: List[dict] = []
        self.semantic: List[KnowledgeSearchCandidate] = []
        self.keyword: List[KnowledgeSearchCandidate] = []
        self.semantic_error: Optional[Exception] = None
        self.keyword_error: Optional[Exception] = None

    def search_semantic(self, owner_user_id, embedding, limit=50):
        self.semantic_calls.append(
            {"owner": owner_user_id, "embedding": list(embedding), "limit": limit}
        )
        if self.semantic_error is not None:
            raise self.semantic_error
        return list(self.semantic[:limit])

    def search_keyword(self, owner_user_id, query, limit=50):
        self.keyword_calls.append(
            {"owner": owner_user_id, "query": query, "limit": limit}
        )
        if self.keyword_error is not None:
            raise self.keyword_error
        return list(self.keyword[:limit])


def _candidate(
    chunk_id: str,
    *,
    score: float = 0.1,
    content: str = "chunk text",
    owner: str = "user_a",
    source_id: Optional[str] = None,
    seq: int = 0,
    chunk_metadata: Optional[dict] = None,
    source_type: str = "runbook",
    uri: str = "runbooks/x.md",
    source_metadata: Optional[dict] = None,
) -> KnowledgeSearchCandidate:
    return KnowledgeSearchCandidate(
        chunk_id=chunk_id,
        source_id=source_id or f"src_{chunk_id}",
        owner_user_id=owner,
        seq=seq,
        content=content,
        token_count=3,
        chunk_metadata=chunk_metadata or {},
        source_type=source_type,
        uri=uri,
        source_metadata=source_metadata or {},
        score=score,
    )


@pytest.fixture
def store():
    return FakeRetrievalStore()


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def retriever(store, embedder):
    return KnowledgeRetriever(store, embedder)


def _search(retriever, **kw):
    args = dict(owner_user_id="user_a", query="how do I recover the database?")
    args.update(kw)
    return retriever.search(**args)


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["", "   ", "\n\t ", 123, None, b"bytes"])
def test_query_rejected(retriever, bad):
    with pytest.raises(KnowledgeInputError):
        _search(retriever, query=bad)


def test_query_length_limit(retriever):
    with pytest.raises(KnowledgeInputError):
        _search(retriever, query="x" * 4001)
    # Exactly at the limit is fine.
    res = _search(retriever, query="x" * 4000)
    assert res.hits == []


@pytest.mark.parametrize("bad_k", [0, -1, 21, 100, "5", 2.5, True, None])
def test_top_k_bounds(retriever, bad_k):
    with pytest.raises(KnowledgeInputError):
        _search(retriever, top_k=bad_k)


@pytest.mark.parametrize("good_k", [1, 5, 20])
def test_top_k_valid(retriever, good_k):
    res = _search(retriever, top_k=good_k)
    assert isinstance(res, KnowledgeSearchResponse)


def test_query_is_stripped(retriever, store):
    _search(retriever, query="  spaced query  ")
    assert store.keyword_calls[0]["query"] == "spaced query"
    assert store.semantic_calls[0]["embedding"]


def test_embedding_error_wrapped(retriever, store, embedder):
    embedder._fail_on_call = 1
    with pytest.raises(KnowledgeRetrievalError):
        _search(retriever)
    # No store calls when embedding fails.
    assert store.semantic_calls == [] and store.keyword_calls == []


def test_store_error_propagates(store, embedder):
    store.semantic_error = RuntimeError("db down")
    retriever = KnowledgeRetriever(store, embedder)
    with pytest.raises(RuntimeError):
        _search(retriever)


def test_retriever_requires_store_methods(embedder):
    class Empty:
        pass

    with pytest.raises(KnowledgeRetrievalError):
        KnowledgeRetriever(Empty(), embedder)


def test_retriever_rejects_bad_embedder(store):
    with pytest.raises(KnowledgeRetrievalError):
        KnowledgeRetriever(store, object())


# ---------------------------------------------------------------------------
# Arm invocation
# ---------------------------------------------------------------------------

def test_semantic_receives_query_vector_and_limit(store, embedder, retriever):
    res = _search(retriever)
    assert len(store.semantic_calls) == 1
    call = store.semantic_calls[0]
    assert call["owner"] == "user_a"
    assert call["limit"] == 50
    expected = embedder.embed_text("how do I recover the database?")
    assert call["embedding"] == expected
    assert len(call["embedding"]) == EMBEDDING_DIMENSIONS
    assert res.semantic_count == 0 and res.keyword_count == 0
    assert res.query == "how do I recover the database?"


def test_custom_candidate_limits(store, embedder):
    retriever = KnowledgeRetriever(
        store, embedder, semantic_limit=10, keyword_limit=7
    )
    _search(retriever)
    assert store.semantic_calls[0]["limit"] == 10
    assert store.keyword_calls[0]["limit"] == 7


def test_keyword_receives_raw_query(store, retriever):
    _search(retriever, query='postgres "connection pool" -redis')
    assert store.keyword_calls[0]["query"] == 'postgres "connection pool" -redis'


# ---------------------------------------------------------------------------
# Fusion
# ---------------------------------------------------------------------------

def _fuse_entries(semantic, keyword, k=DEFAULT_RRF_K):
    return fuse_rankings(semantic, keyword, rrf_k=k)


def test_rrf_both_arms_accumulate():
    a = _candidate("chk_a", score=0.2)
    b = _candidate("chk_b", score=0.5)
    entries = _fuse_entries([a, b], [b])
    by_id = {e.candidate.chunk_id: e for e in entries}
    # a: 1/(60+1); b: 1/(60+2) + 1/(60+1)
    assert by_id["chk_a"].rrf_score == pytest.approx(1 / 61)
    assert by_id["chk_b"].rrf_score == pytest.approx(1 / 62 + 1 / 61)
    assert by_id["chk_b"].semantic_rank == 2
    assert by_id["chk_b"].keyword_rank == 1
    assert by_id["chk_b"].semantic_distance == 0.5
    assert by_id["chk_a"].keyword_rank is None
    # b outranks a despite worse semantic distance.
    assert entries[0].candidate.chunk_id == "chk_b"


def test_rrf_single_arm_chunks_present():
    s_only = _candidate("chk_s", score=0.1)
    k_only = _candidate("chk_k", score=0.9)
    entries = _fuse_entries([s_only], [k_only])
    ids = {e.candidate.chunk_id for e in entries}
    assert ids == {"chk_s", "chk_k"}
    by_id = {e.candidate.chunk_id: e for e in entries}
    assert by_id["chk_s"].keyword_rank is None
    assert by_id["chk_k"].semantic_rank is None


def test_rrf_deterministic_tie_break():
    # Equal RRF via mirrored arms: A = sem1+kw2, B = sem2+kw1 -> both
    # 1/61 + 1/62. Give equal distances so keyword_rank decides: B's
    # keyword rank (1) beats A's (2).
    a = _candidate("chk_a", score=0.1)
    b = _candidate("chk_b", score=0.1)
    entries = _fuse_entries([a, b], [b, a])
    # sem: a=1,b=2 ; kw: b=1,a=2 -> rrf equal; distances equal (0.1);
    # keyword_rank asc -> b (kw rank1) before a (kw rank2).
    assert [e.candidate.chunk_id for e in entries] == ["chk_b", "chk_a"]
    by_id = {e.candidate.chunk_id: e for e in entries}
    assert by_id["chk_a"].keyword_rank == 2
    assert by_id["chk_b"].keyword_rank == 1

    # Missing-arm values sort last: X semantic-only rank1 (1/61) ties with
    # Y keyword-only rank1 (1/61); X has a distance, Y does not -> X first.
    x = _candidate("chk_x", score=0.3)
    y = _candidate("chk_y", score=0.8)
    entries2 = _fuse_entries([x], [y])
    assert [e.candidate.chunk_id for e in entries2] == ["chk_x", "chk_y"]


def test_rrf_chunk_id_final_tiebreak():
    # rrf differs (1/61 vs 1/62) -> higher score wins regardless of chunk_id.
    entries = _fuse_entries(
        [_candidate("chk_b", score=0.1), _candidate("chk_a", score=0.2)],
        [],
    )
    assert entries[0].candidate.chunk_id == "chk_b"


def test_no_content_based_dedup():
    a = _candidate("chk_a", content="identical text")
    b = _candidate("chk_b", content="identical text")
    entries = _fuse_entries([a], [b])
    assert len(entries) == 2


def test_top_k_truncation(store, embedder):
    store.semantic = [
        _candidate(f"chk_{i:02d}", score=0.01 * i) for i in range(10)
    ]
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever, top_k=3)
    assert len(res.hits) == 3
    assert [h.rank for h in res.hits] == [1, 2, 3]
    # RRF order preserved: rank1 = semantic rank1.
    assert res.hits[0].semantic_rank == 1
    assert res.semantic_count == 10


def test_empty_arms_return_empty(store, embedder):
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever)
    assert res.hits == []
    assert res.semantic_count == 0 and res.keyword_count == 0


# ---------------------------------------------------------------------------
# Result mapping
# ---------------------------------------------------------------------------

def test_hit_maps_all_fields(store, embedder):
    cand = _candidate(
        "chk_1",
        score=0.25,
        content="restart the pool",
        seq=4,
        chunk_metadata={
            "heading_path": ["Runbook", "Recovery"],
            "start_line": 10,
            "end_line": 20,
            "chunker_version": 1,
        },
        source_type="github_doc",
        uri="github/octo/demo/docs/recovery.md",
        source_metadata={
            "commit_sha": "abc123",
            "repo_full_name": "octo/demo",
            "blob_url": "https://github.com/octo/demo/blob/abc123/x",
            "path": "docs/recovery.md",
            "file_sha": "fsha",
            "requested_ref": "main",
            "connection_id": "conn_1",
            "credential_ref": "env:SHOULD_NOT_LEAK",
            "other": "ignored",
        },
    )
    store.semantic = [cand]
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever)
    hit = res.hits[0]
    assert hit.chunk_id == "chk_1"
    assert hit.source_id == "src_chk_1"
    assert hit.owner_user_id == "user_a"
    assert hit.seq == 4
    assert hit.content == "restart the pool"
    assert hit.token_count == 3
    assert hit.rank == 1
    assert hit.rrf_score == pytest.approx(1 / 61)
    assert hit.semantic_distance == 0.25
    assert hit.semantic_rank == 1
    assert hit.keyword_rank is None
    assert hit.keyword_score is None
    assert hit.heading_path == ["Runbook", "Recovery"]
    assert hit.start_line == 10 and hit.end_line == 20
    assert hit.source_type == "github_doc"
    assert hit.uri == "github/octo/demo/docs/recovery.md"
    assert hit.commit_sha == "abc123"
    assert hit.repo_full_name == "octo/demo"
    assert hit.blob_url.endswith("/x")
    assert hit.path == "docs/recovery.md"
    assert hit.file_sha == "fsha"
    assert hit.requested_ref == "main"
    assert hit.connection_id == "conn_1"
    # credential_ref and unknown keys are never projected.
    assert not hasattr(hit, "credential_ref")
    assert "SHOULD_NOT_LEAK" not in hit.model_dump_json()


def test_malformed_metadata_does_not_crash(store, embedder):
    cand = _candidate(
        "chk_bad",
        chunk_metadata={
            "heading_path": "not-a-list",
            "start_line": "ten",
            "end_line": -5,
        },
        source_metadata={
            "commit_sha": 12345,
            "repo_full_name": ["bad"],
            "blob_url": None,
        },
    )
    store.keyword = [cand]
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever)
    hit = res.hits[0]
    assert hit.heading_path is None
    assert hit.start_line is None and hit.end_line is None
    assert hit.commit_sha is None
    assert hit.repo_full_name is None
    assert hit.blob_url is None
    assert hit.keyword_rank == 1


def test_both_arms_hit_preserves_scores(store, embedder):
    cand_s = _candidate("chk_x", score=0.1, content="semi")
    cand_k = _candidate("chk_x", score=0.7, content="semi")
    store.semantic = [cand_s]
    store.keyword = [cand_k]
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever)
    assert len(res.hits) == 1
    hit = res.hits[0]
    assert hit.semantic_distance == 0.1
    assert hit.keyword_score == 0.7
    assert hit.semantic_rank == 1 and hit.keyword_rank == 1
    assert hit.rrf_score == pytest.approx(2 / 61)


# ---------------------------------------------------------------------------
# Source-level deduplication (opt-in)
# ---------------------------------------------------------------------------

def test_dedupe_by_source_collapses_multi_chunk_source(store, embedder):
    # Three chunks of src_a outrank everything; without dedup they would
    # fill top_k. With dedup, distinct sources get the slots.
    store.semantic = [
        _candidate("chk_a1", source_id="src_a", uri="docs/a.md", score=0.01),
        _candidate("chk_a2", source_id="src_a", uri="docs/a.md", score=0.02),
        _candidate("chk_a3", source_id="src_a", uri="docs/a.md", score=0.03),
        _candidate("chk_b1", source_id="src_b", uri="docs/b.md", score=0.5),
        _candidate("chk_c1", source_id="src_c", uri="docs/c.md", score=0.9),
    ]
    retriever = KnowledgeRetriever(store, embedder)

    chunk_res = _search(retriever, top_k=3)
    assert [h.uri for h in chunk_res.hits] == [
        "docs/a.md", "docs/a.md", "docs/a.md",
    ]

    src_res = _search(retriever, top_k=3, dedupe_by_source=True)
    assert [h.uri for h in src_res.hits] == [
        "docs/a.md", "docs/b.md", "docs/c.md",
    ]
    # Highest-ranked chunk of src_a is kept.
    assert src_res.hits[0].chunk_id == "chk_a1"
    assert [h.rank for h in src_res.hits] == [1, 2, 3]


def test_dedupe_by_source_default_off(store, embedder):
    store.semantic = [
        _candidate("chk_a1", source_id="src_a", uri="docs/a.md", score=0.01),
        _candidate("chk_a2", source_id="src_a", uri="docs/a.md", score=0.02),
    ]
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever, top_k=5)
    assert len(res.hits) == 2  # chunk-level contract preserved by default


def test_dedupe_by_source_across_arms(store, embedder):
    # Same source appears in both arms via different chunks; fusion merges
    # per chunk_id, so dedup must still collapse to one source entry.
    store.semantic = [
        _candidate("chk_a1", source_id="src_a", uri="docs/a.md", score=0.01),
    ]
    store.keyword = [
        _candidate("chk_a2", source_id="src_a", uri="docs/a.md", score=0.9),
        _candidate("chk_b1", source_id="src_b", uri="docs/b.md", score=0.8),
    ]
    retriever = KnowledgeRetriever(store, embedder)
    res = _search(retriever, top_k=5, dedupe_by_source=True)
    uris = [h.uri for h in res.hits]
    assert uris.count("docs/a.md") == 1
    assert "docs/b.md" in uris


# ---------------------------------------------------------------------------
# Domain model validation
# ---------------------------------------------------------------------------

def _hit(**kw):
    args = dict(
        chunk_id="chk_1",
        source_id="src_1",
        owner_user_id="user_a",
        seq=0,
        content="text",
        rank=1,
        rrf_score=0.03,
        source_type="doc",
        uri="docs/x.md",
    )
    args.update(kw)
    return KnowledgeSearchHit(**args)


@pytest.mark.parametrize("bad", [0, -1, "x", 1.5])
def test_hit_rank_validation(bad):
    with pytest.raises(ValidationError):
        _hit(rank=bad)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -0.1, "x"])
def test_hit_rrf_validation(bad):
    with pytest.raises(ValidationError):
        _hit(rrf_score=bad)


def test_hit_optional_arm_fields():
    hit = _hit(semantic_rank=None, keyword_rank=3, keyword_score=0.5)
    assert hit.semantic_distance is None
    assert hit.keyword_rank == 3


@pytest.mark.parametrize("bad", [0, -2, "x", 1.5])
def test_hit_arm_rank_validation(bad):
    with pytest.raises(ValidationError):
        _hit(semantic_rank=bad)


def test_hit_negative_distance_rejected():
    with pytest.raises(ValidationError):
        _hit(semantic_distance=-0.1)


def test_response_validation():
    with pytest.raises(ValidationError):
        KnowledgeSearchResponse(query="  ", hits=[])
    with pytest.raises(ValidationError):
        KnowledgeSearchResponse(query="q", semantic_count=-1)
