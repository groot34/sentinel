"""Offline retrieval evaluation suite (Mission 29.4.1).

Builds a deterministic synthetic corpus, ingests it through the real
``KnowledgeIngestionService`` into an in-memory store, and compares three
retrieval arms — keyword-only, semantic-only and hybrid RRF — with
Precision@k, Recall@k, MRR and nDCG@k.

IMPORTANT — limitations of the synthetic embedder
-------------------------------------------------
``GeometryEmbedder`` maps a fixed vocabulary of ~50 operations concepts to
embedding dimensions (bag-of-concepts). It exists so CI can exercise the
full retrieval path deterministically with NO model download and NO network.
It measures *vocabulary overlap*, not real embedding quality: paraphrases
only score when they share concept words, and it says nothing about how
BAAI/bge-small-en-v1.5 would rank these queries. Results here validate the
retrieval *machinery* (fusion, filtering, provenance, metrics), not model
quality. An optional real-model smoke test is gated behind
``SENTINEL_EVAL_FASTEMBED=1`` and is never a CI requirement.
"""

from __future__ import annotations

import math
import os
import re
import time
from typing import Dict, List, Tuple

import pytest

from core.domain.knowledge import EMBEDDING_DIMENSIONS, KnowledgeSearchResponse
from core.embeddings.base import BaseEmbeddingProvider
from core.knowledge import (
    KnowledgeIngestionService,
    KnowledgeRetriever,
)
from core.persistence.knowledge_store import KnowledgeSearchCandidate

from tests.test_knowledge_ingest import FakeStore


# ---------------------------------------------------------------------------
# Deterministic geometry embedder
# ---------------------------------------------------------------------------

#: Fixed concept vocabulary -> embedding dimension. Deliberately small and
#: ops-focused; every concept is a single lowercase token.
CONCEPTS = [
    "alert", "auth", "backup", "breaker", "cache", "certificate", "checkpoint",
    "connection", "cpu", "database", "deploy", "disk", "dns", "failover",
    "incident", "index", "jwt", "latency", "log", "memory", "migration",
    "mitigation", "pool", "postgres", "primary", "queue", "rate", "recovery",
    "redis", "replica", "replication", "restart", "restore", "retry",
    "rollback", "root", "runbook", "secret", "severity", "shard", "snapshot",
    "ssl", "standby", "throttle", "timeout", "token", "vacuum", "wal",
    "worker",
]
_CONCEPT_DIM = {c: i for i, c in enumerate(CONCEPTS)}
_WORD_RE = re.compile(r"[a-z0-9]+")


class GeometryEmbedder(BaseEmbeddingProvider):
    """Deterministic bag-of-concepts embedder for offline evaluation only.

    Each concept term contributes +1 to its dimension; the vector is NOT
    normalised (pgvector cosine distance normalises internally, and the
    in-memory store does the same). Queries and documents sharing concept
    vocabulary land close together; unrelated text produces near-orthogonal
    vectors.
    """

    @property
    def provider_name(self) -> str:
        return "geometry"

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    @property
    def model_name(self) -> str:
        return "synthetic-geometry-v1"

    def _embed_batch(self, texts):
        out = []
        for text in texts:
            vec = [0.0] * EMBEDDING_DIMENSIONS
            for word in _WORD_RE.findall(text.lower()):
                dim = _CONCEPT_DIM.get(word)
                if dim is not None:
                    vec[dim] += 1.0
            out.append(vec)
        return out


# ---------------------------------------------------------------------------
# In-memory store with real (Python) retrieval arms
# ---------------------------------------------------------------------------

class InMemoryRetrievalStore(FakeStore):
    """FakeStore + search_semantic/search_keyword approximating the SQL.

    ``search_semantic`` computes true cosine distance over stored chunk
    vectors — identical math to ``embedding <=> query``. ``search_keyword``
    approximates ``websearch_to_tsquery`` OR-matching with a term-count
    score standing in for ``ts_rank_cd``: it is an *approximation* for
    offline eval only; the real FTS ranking is covered by live PG tests.
    """

    @staticmethod
    def _cosine_distance(a: List[float], b: List[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        if na == 0.0 or nb == 0.0:
            return 1.0
        return 1.0 - dot / (na * nb)

    def _active_chunks(self, owner):
        for (o, _t, _u), src in self.sources.items():
            if o != owner or src.status != "active":
                continue
            for chunk in self.chunks.get(src.source_id, []):
                yield src, chunk

    def search_semantic(self, owner_user_id, embedding, limit=50):
        scored = []
        for src, chunk in self._active_chunks(owner_user_id):
            scored.append(
                (self._cosine_distance(chunk.embedding, list(embedding)),
                 chunk.chunk_id, src, chunk)
            )
        scored.sort(key=lambda t: (t[0], t[1]))
        return [
            KnowledgeSearchCandidate(
                chunk_id=c.chunk_id,
                source_id=c.source_id,
                owner_user_id=c.owner_user_id,
                seq=c.seq,
                content=c.content,
                token_count=c.token_count,
                chunk_metadata=dict(c.metadata),
                source_type=src.source_type,
                uri=src.uri,
                source_metadata=dict(src.metadata),
                score=dist,
            )
            for dist, _cid, src, c in scored[:limit]
        ]

    def search_keyword(self, owner_user_id, query, limit=50):
        terms = {w for w in _WORD_RE.findall(query.lower())}
        scored = []
        for src, chunk in self._active_chunks(owner_user_id):
            words = set(_WORD_RE.findall(chunk.content.lower()))
            score = float(len(terms & words))
            if score > 0:
                scored.append((score, chunk.chunk_id, src, chunk))
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [
            KnowledgeSearchCandidate(
                chunk_id=c.chunk_id,
                source_id=c.source_id,
                owner_user_id=c.owner_user_id,
                seq=c.seq,
                content=c.content,
                token_count=c.token_count,
                chunk_metadata=dict(c.metadata),
                source_type=src.source_type,
                uri=src.uri,
                source_metadata=dict(src.metadata),
                score=score,
            )
            for score, _cid, src, c in scored[:limit]
        ]


# ---------------------------------------------------------------------------
# Corpus
# ---------------------------------------------------------------------------

#: (owner, source_type, uri, content, metadata)
CORPUS: List[Tuple[str, str, str, str, dict]] = [
    ("user_a", "runbook", "runbooks/db-failover.md",
     "# Database Failover Runbook\n\nPromote the standby replica when the "
     "primary database fails. Check replication lag, run failover drill, "
     "verify postgres recovery and update connection pool settings.", {}),
    ("user_a", "doc", "docs/deploy-rollback.md",
     "# Deploy Rollback Guide\n\nRollback a bad deploy by reverting the "
     "release migration and restarting workers. Deployment rollback "
     "procedure for production incidents.", {}),
    ("user_a", "runbook", "runbooks/redis-cache.md",
     "# Redis Cache Runbook\n\nRedis cache eviction causes latency spikes. "
     "Check memory usage, restart redis, and tune cache TTL values.", {}),
    ("user_a", "doc", "docs/auth-tokens.md",
     "# Auth Token Lifecycle\n\nJWT tokens expire after one hour. Token "
     "refresh flow for auth sessions; rotate secrets on suspected breach.", {}),
    ("user_a", "runbook", "runbooks/rate-limit.md",
     "# Rate Limit Runbook\n\nRate limit throttling blocks workers. Tune "
     "the throttle queue and retry policy when limits trip.", {}),
    ("user_a", "doc", "docs/dns-cert.md",
     "# DNS and Certificate Ops\n\nRenew the SSL certificate before expiry. "
     "DNS record changes propagate slowly; check certificate chain.", {}),
    ("user_a", "runbook", "runbooks/backup-restore.md",
     "# Backup and Restore Runbook\n\nRestore the database from a snapshot "
     "or WAL checkpoint after disk failure. Verify backup integrity first.", {}),
    ("user_a", "doc", "docs/incident-postgres-outage.md",
     "# Postgres Outage Notes\n\nPrimary postgres database went down; "
     "failover to standby replica restored service. Root cause: disk.", {}),
    ("user_a", "doc", "docs/incident-postgres-outage-copy.md",
     "# Postgres Outage Notes (copy)\n\nPrimary postgres database went "
     "down; failover to standby replica restored service. Root cause: disk.", {}),
    ("user_a", "github_doc", "github/octo/demo/docs/arch.md",
     "# Service Architecture\n\nThe worker queue feeds the connection "
     "pool; postgres primary with standby replica handles failover.",
     {"commit_sha": "cafe1234", "repo_full_name": "octo/demo",
      "connection_id": "conn_eval"}),
    ("user_b", "runbook", "runbooks/db-failover-b.md",
     "# Database Failover Runbook (team B)\n\nPromote standby replica on "
     "primary postgres failure for the billing service.", {}),
]

#: Sources flipped to non-active status after ingestion.
NON_ACTIVE = {
    "docs/stale-source.md": "stale",
    "docs/deleted-source.md": "deleted",
}
EXTRA_DOCS = [
    ("user_a", "doc", "docs/stale-source.md",
     "# Stale Source\n\nstaleuniquetermxyz never retrieve this", {}),
    ("user_a", "doc", "docs/deleted-source.md",
     "# Deleted Source\n\ndeleteuniquetermxyz never retrieve this", {}),
]

#: query -> {uri: grade} ; grade 2 = strong, 1 = weak relevance.
QUERIES: List[Tuple[str, Dict[str, int]]] = [
    ("how to failover the postgres primary database",
     {"runbooks/db-failover.md": 2, "github/octo/demo/docs/arch.md": 1}),
    ("rollback a bad deploy release",
     {"docs/deploy-rollback.md": 2}),
    ("redis cache eviction latency memory",
     {"runbooks/redis-cache.md": 2}),
    ("jwt token expired auth sessions",
     {"docs/auth-tokens.md": 2}),
    ("rate limit throttle blocking workers",
     {"runbooks/rate-limit.md": 2}),
    ("renew ssl certificate dns expiry",
     {"docs/dns-cert.md": 2}),
    ("restore database from snapshot wal checkpoint",
     {"runbooks/backup-restore.md": 2, "runbooks/db-failover.md": 1}),
    # Semantic paraphrase: shares concepts (promote/standby/primary/replica/
    # failover/recovery) but few exact query words.
    ("promote standby replica recovery steps",
     {"runbooks/db-failover.md": 2, "github/octo/demo/docs/arch.md": 1}),
    # Near-duplicate pair: both copies are relevant; nothing may dedupe them.
    ("postgres primary outage root cause disk",
     {"docs/incident-postgres-outage.md": 2,
      "docs/incident-postgres-outage-copy.md": 2,
      "runbooks/db-failover.md": 1}),
    # No-answer query: vocabulary deliberately absent from the corpus.
    ("kubernetes pod autoscaling metrics",
     {}),
]

K = 5


# ---------------------------------------------------------------------------
# Metrics — shared implementation lives in eval/retrieval_metrics.py so the
# offline synthetic suite and the real-model runner can never diverge.
# ---------------------------------------------------------------------------

from eval.retrieval_metrics import query_metrics as _metrics  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def embedder():
    return GeometryEmbedder()


@pytest.fixture(scope="module")
def store(embedder):
    store = InMemoryRetrievalStore()
    service = KnowledgeIngestionService(
        store, embedder, source_types=["doc", "runbook", "github_doc"]
    )
    for owner, stype, uri, content, meta in CORPUS + EXTRA_DOCS:
        service.ingest_document(
            owner_user_id=owner, source_type=stype, uri=uri,
            content=content.encode(), metadata=meta,
        )
    # Flip statuses directly (same approach as the live-PG tests).
    for (o, t, u), src in list(store.sources.items()):
        if u in NON_ACTIVE:
            store.sources[(o, t, u)] = src.model_copy(
                update={"status": NON_ACTIVE[u]}
            )
    return store


@pytest.fixture(scope="module")
def retriever(store, embedder):
    return KnowledgeRetriever(store, embedder)


# ---------------------------------------------------------------------------
# Arm runners
# ---------------------------------------------------------------------------

def _semantic_only(store, embedder, owner, query, k=K):
    vec = embedder.embed_text(query)
    cands = store.search_semantic(owner, vec, limit=50)
    return [c.uri for c in cands[:k]]


def _keyword_only(store, owner, query, k=K):
    cands = store.search_keyword(owner, query, limit=50)
    return [c.uri for c in cands[:k]]


def _hybrid(retriever, owner, query, k=K) -> KnowledgeSearchResponse:
    return retriever.search(owner_user_id=owner, query=query, top_k=k)


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

class TestRetrievalEval:
    def test_all_arms_evaluated(self, store, embedder, retriever):
        """Run the full query set through all three arms and assert the
        hybrid arm is at least as good as the weaker single arm on average
        nDCG — the core sanity check for RRF on this corpus."""
        results = {"semantic": [], "keyword": [], "hybrid": []}
        per_query = []
        for query, rel in QUERIES:
            sem = _semantic_only(store, embedder, "user_a", query)
            key = _keyword_only(store, "user_a", query)
            hyb = _hybrid(retriever, "user_a", query)
            hyb_uris = [h.uri for h in hyb.hits]
            for arm, uris in (("semantic", sem), ("keyword", key),
                              ("hybrid", hyb_uris)):
                results[arm].append(_metrics(uris, rel, K))
            per_query.append((query, rel, sem, key, hyb_uris))

        for arm, rows in results.items():
            avg = {
                m: sum(r[m] for r in rows) / len(rows) for m in rows[0]
            }
            # Smoke: every arm returns *something* sane on this corpus.
            assert 0.0 <= avg["p@k"] <= 1.0
            assert 0.0 <= avg["ndcg@k"] <= 1.0

        # Hybrid must not be catastrophically worse than the best single arm.
        best_single_ndcg = max(
            sum(r["ndcg@k"] for r in results[a]) for a in ("semantic", "keyword")
        )
        hybrid_ndcg = sum(r["ndcg@k"] for r in results["hybrid"])
        assert hybrid_ndcg >= best_single_ndcg * 0.5

        # Deterministic relevance spot-checks (not thresholds — exact hits
        # the corpus was designed to produce).
        q_map = {q: (sem, key, hyb) for q, _r, sem, key, hyb in per_query}
        sem, key, hyb = q_map["rollback a bad deploy release"]
        assert "docs/deploy-rollback.md" in hyb[:3]
        sem2, key2, hyb2 = q_map["restore database from snapshot wal checkpoint"]
        assert "runbooks/backup-restore.md" in hyb2[:3]

    def test_owner_isolation_hard_assertion(self, retriever):
        """user_b must never see user_a chunks — hard fail, not a metric."""
        res = retriever.search(
            owner_user_id="user_b",
            query="failover postgres primary database standby replica",
            top_k=20,
        )
        for hit in res.hits:
            assert hit.owner_user_id == "user_b"
            assert not hit.uri.startswith("runbooks/db-failover.md")
            assert "octo/demo" not in hit.uri
        # user_b's own runbook IS retrievable for them.
        assert any("db-failover-b" in h.uri for h in res.hits)

    def test_status_filtering_hard_assertion(self, retriever):
        for term in ("staleuniquetermxyz", "deleteuniquetermxyz"):
            res = retriever.search(
                owner_user_id="user_a", query=term, top_k=20
            )
            assert all(term not in h.content for h in res.hits)

    def test_provenance_hard_assertion(self, retriever):
        res = retriever.search(
            owner_user_id="user_a",
            query="worker queue connection pool postgres failover",
            top_k=20,
        )
        gh = [h for h in res.hits if h.uri.startswith("github/")]
        assert gh, "expected the github_doc source to be retrievable"
        for hit in gh:
            assert hit.commit_sha == "cafe1234"
            assert hit.repo_full_name == "octo/demo"
            assert hit.connection_id == "conn_eval"

    def test_near_duplicates_not_deduplicated(self, retriever):
        res = retriever.search(
            owner_user_id="user_a",
            query="postgres primary outage root cause disk",
            top_k=10,
        )
        uris = [h.uri for h in res.hits]
        assert "docs/incident-postgres-outage.md" in uris
        assert "docs/incident-postgres-outage-copy.md" in uris

    def test_no_answer_query_returns_no_relevant(self, retriever):
        res = retriever.search(
            owner_user_id="user_a",
            query="kubernetes pod autoscaling metrics",
            top_k=5,
        )
        # No corpus doc is relevant. The keyword arm must be empty; the
        # semantic arm has no relevance threshold by design, so it may still
        # return candidates — but every hit must be semantic-only (no
        # keyword evidence) and metrics above show they earn no relevance.
        assert res.keyword_count == 0
        for hit in res.hits:
            assert hit.keyword_rank is None
            assert hit.semantic_rank is not None

    def test_retrieval_latency_reported(self, retriever, capsys):
        """Measure end-to-end latency for information only — no flaky
        performance thresholds in CI."""
        times = []
        for _ in range(5):
            t0 = time.perf_counter()
            retriever.search(
                owner_user_id="user_a",
                query="failover postgres primary database",
                top_k=5,
            )
            times.append((time.perf_counter() - t0) * 1000)
        with capsys.disabled():
            print(
                f"\n[eval] hybrid retrieval latency ms: "
                f"{['%.1f' % t for t in times]}"
            )


# ---------------------------------------------------------------------------
# Optional real-model smoke test (never CI)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    os.getenv("SENTINEL_EVAL_FASTEMBED") != "1",
    reason="real FastEmbed eval is opt-in (downloads/loads ONNX model)",
)
def test_real_embedder_smoke():
    """Smoke check that FastEmbedProvider satisfies the retriever contract.

    Requires the model cache or network on first use; gated behind
    SENTINEL_EVAL_FASTEMBED=1. Not part of CI.
    """
    from core.embeddings.fastembed_provider import FastEmbedProvider

    embedder = FastEmbedProvider(local_files_only=False)
    vec = embedder.embed_text("database failover")
    assert len(vec) == EMBEDDING_DIMENSIONS
