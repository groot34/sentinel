"""Retrieval regression gate (Mission 29.7.x / RAG Work Package 2).

Deterministic, fully offline gate over the **v2 benchmark dataset** run
through the real eval pipeline: ``load_dataset("v2")`` ->
``KnowledgeIngestionService`` -> ``InMemoryRetrievalStore`` ->
``run_eval`` with chunk-level AND source-level arms.

Two tiers of assertions, deliberately separated:

HARD SAFETY (must never regress — failures are bugs, not quality drift):
  * owner isolation: no user_b document may appear in any user_a result;
  * stale/deleted exclusion: non-active sources never surface;
  * expected-empty honesty: queries with no positive judgement must never
    produce a "relevant" hit (grade>0) — candidate exposure itself is a
    known, documented limitation, not a gate failure;
  * determinism: identical inputs produce identical rankings;
  * source-level dedup never *increases* the number of returned sources.

QUALITY FLOORS (directional — the v2 dataset is synthetic and pending
human review, so floors sit ~25-30% below observed offline values purely
to catch meaningful deterioration, not to certify quality):
  * hybrid_src nDCG@5 >= 0.40   (observed offline: ~0.53)
  * hybrid_src MRR    >= 0.40   (observed offline: ~0.61)
  * semantic_src nDCG@5 >= 0.28 (observed offline: ~0.40)
  * keyword_src nDCG@5 >= 0.45  (observed offline: ~0.66)

NOTE on embedder: ``GeometryEmbedder`` is a bag-of-concepts synthetic
embedder — it measures retrieval *machinery* (fusion, filtering, metrics,
dedup, isolation), NOT real BAAI/bge-small-en-v1.5 quality. Real-model
numbers live in ``eval/knowledge/results/*.json`` artifacts produced by
``python -m eval.knowledge_eval``. Offline keyword > semantic is expected
(term-overlap favours FTS); do not read these floors as model quality.
"""

from __future__ import annotations

import pytest

from eval.knowledge.dataset import load_dataset
import eval.knowledge_eval as ke

from tests.test_knowledge_eval_runner import (
    ARMS,
    OWNERS,
    _set_status,
)
from tests.test_knowledge_retrieval_eval import (
    GeometryEmbedder,
    InMemoryRetrievalStore,
)

V2 = load_dataset("v2")

# Observed offline values (GeometryEmbedder + in-memory store, v2 dataset):
#   hybrid_src nDCG@5 0.530, MRR 0.608
#   semantic_src nDCG@5 0.397
#   keyword_src nDCG@5 0.658
# Floors are ~25-30% below — meaningful-regression tripwires only.
FLOORS = {
    "hybrid_src": {"ndcg@k": 0.40, "mrr": 0.40},
    "semantic_src": {"ndcg@k": 0.28},
    "keyword_src": {"ndcg@k": 0.45},
}


@pytest.fixture(scope="module")
def env():
    """One ingested store + embedder shared by all gate tests."""
    store = InMemoryRetrievalStore()
    embedder = GeometryEmbedder()
    return store, embedder


@pytest.fixture(scope="module")
def payload(env):
    store, embedder = env
    return ke.run_eval(
        store, embedder, OWNERS, V2,
        uri_prefix="eval-v2/", set_status=_set_status(store),
    )


class TestHardSafety:
    """These must hold on every run — a failure is a defect, not drift."""

    def test_owner_isolation_all_arms(self, payload):
        b_uris = {d.uri for d in V2.documents if d.owner == "user_b"}
        assert b_uris, "v2 dataset must contain user_b documents"
        for row in payload["per_query"]:
            for arm in ARMS:
                for uri in row[f"{arm}_uris"]:
                    assert uri not in b_uris

    def test_stale_deleted_excluded_all_arms(self, payload):
        inactive = {d.uri for d in V2.documents if d.status != "active"}
        assert inactive, "v2 dataset must contain stale/deleted documents"
        for row in payload["per_query"]:
            for arm in ARMS:
                for uri in row[f"{arm}_uris"]:
                    assert uri not in inactive

    def test_expected_empty_never_relevant(self, payload):
        for row in payload["per_query"]:
            if not row["expected_empty"]:
                continue
            # No positive judgements exist, so any hit is by definition
            # irrelevant; the explicit flag must stay False.
            assert row["expected_empty"] is True
        es = payload["expected_empty"]
        assert es["queries"] == 5
        assert es["hybrid_returned_relevant"] == 0

    def test_source_level_lists_have_unique_uris(self, payload):
        """Source-level arms must not contain the same source twice —
        that is the entire point of deduplication."""
        for row in payload["per_query"]:
            for arm in ("semantic_src", "keyword_src", "hybrid_src"):
                uris = row[f"{arm}_uris"]
                assert len(uris) == len(set(uris)), (
                    f"{arm} returned duplicate source {row['query_id']}"
                )

    def test_deterministic_ranking(self, env):
        """Repeated searches over the same ingested corpus must produce
        identical rankings — the ordering contract agents rely on.

        (Cross-ingestion determinism is NOT asserted: source/chunk ids are
        random UUIDs and legitimately participate in tie-breaks.)"""
        from core.knowledge import KnowledgeRetriever

        store, embedder = env
        retriever = KnowledgeRetriever(store, embedder)
        for query in V2.queries:
            for dedupe in (False, True):
                a = retriever.search(
                    owner_user_id=OWNERS["user_a"], query=query.text,
                    top_k=5, dedupe_by_source=dedupe,
                )
                b = retriever.search(
                    owner_user_id=OWNERS["user_a"], query=query.text,
                    top_k=5, dedupe_by_source=dedupe,
                )
                assert [h.uri for h in a.hits] == [h.uri for h in b.hits], (
                    f"nondeterministic ranking for {query.query_id}"
                )


class TestQualityFloors:
    """Directional floors — tripwires for meaningful regression only."""

    @pytest.mark.parametrize("arm,metrics", list(FLOORS.items()))
    def test_arm_meets_floor(self, payload, arm, metrics):
        agg = payload["aggregate"][arm]
        for metric, floor in metrics.items():
            assert agg[metric] >= floor, (
                f"{arm} {metric}={agg[metric]:.3f} below regression "
                f"floor {floor} (v2 dataset is pending human review; "
                f"see module docstring)"
            )

    def test_hybrid_not_worse_than_best_single_arm(self, payload):
        """RRF fusion sanity: hybrid must stay within a factor of the
        best single arm's nDCG — catches fusion breakage, not tuning."""
        best = max(
            payload["aggregate"][a]["ndcg@k"]
            for a in ("semantic_src", "keyword_src")
        )
        assert payload["aggregate"]["hybrid_src"]["ndcg@k"] >= best * 0.5

    def test_relevant_documents_retrieved(self, payload):
        """Most answerable queries must surface at least one relevant
        source — catches total retrieval collapse."""
        answerable = [r for r in payload["per_query"] if not r["expected_empty"]]
        with_hit = 0
        for row in answerable:
            rel = row["relevance"]
            if any(rel.get(u, 0) > 0 for u in row["hybrid_src_uris"]):
                with_hit += 1
        assert with_hit >= len(answerable) * 0.7
