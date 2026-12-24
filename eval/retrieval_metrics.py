"""Shared retrieval metrics for Sentinel knowledge evaluation.

Single implementation used by both the offline synthetic benchmark
(``tests/test_knowledge_retrieval_eval.py``) and the real-model runner
(``eval/knowledge_eval.py``) so metric semantics can never drift between
the two. Behaviour is identical to the original private helpers that lived
in the test module (Mission 29.7.2 refactor — parity verified by the
existing suite).
"""

from __future__ import annotations

import math
from typing import Dict, List


def dcg(gains: List[int]) -> float:
    """Discounted cumulative gain over graded relevance gains."""
    return sum(g / math.log2(i + 2) for i, g in enumerate(gains))


def ndcg(ranked_uris: List[str], rel: Dict[str, int], k: int) -> float:
    """nDCG@k of ``ranked_uris`` against graded judgements ``rel``."""
    gains = [rel.get(u, 0) for u in ranked_uris[:k]]
    ideal = sorted(rel.values(), reverse=True)[:k]
    idcg = dcg(ideal)
    return dcg(gains) / idcg if idcg > 0 else 0.0


def query_metrics(ranked_uris: List[str], rel: Dict[str, int], k: int) -> dict:
    """Precision@k, Recall@k, MRR and nDCG@k for one ranked result list.

    ``rel`` maps URI -> grade (2 strong, 1 partial, 0/absent irrelevant).
    Recall denominator counts only positively-judged URIs; queries with no
    positive judgements score 0.0 on all metrics by construction.
    """
    top = ranked_uris[:k]
    hits = sum(1 for u in top if rel.get(u, 0) > 0)
    rel_total = sum(1 for g in rel.values() if g > 0)
    first = next((i for i, u in enumerate(top) if rel.get(u, 0) > 0), None)
    return {
        "p@k": hits / k,
        "r@k": hits / rel_total if rel_total else 0.0,
        "mrr": 1.0 / (first + 1) if first is not None else 0.0,
        "ndcg@k": ndcg(top, rel, k),
    }


def dedupe_ranked_by_key(items, key):
    """Deduplicate a ranked sequence by ``key``, keeping first occurrence.

    Used for source-level metrics: multiple chunks from the same source
    must not occupy multiple top-k slots. ``items`` may be any sequence;
    ``key(item)`` returns the dedup identity (e.g. ``source_id``). Order is
    preserved — the highest-ranked chunk for each source wins. Ties are
    impossible by construction (first occurrence kept deterministically).
    """
    seen = set()
    out = []
    for item in items:
        k = key(item)
        if k is None:
            # Missing identity: keep the item rather than silently dropping
            # evidence — callers relying on strict dedup should ensure keys.
            out.append(item)
            continue
        if k in seen:
            continue
        seen.add(k)
        out.append(item)
    return out


def dedupe_uris_by_source(candidates):
    """Deduplicate retrieval candidates by ``source_id``, returning the
    ``uri`` of each source's best-ranked chunk.

    ``candidates`` are objects with ``.source_id`` and ``.uri``
    (``KnowledgeSearchCandidate`` or ``KnowledgeSearchHit``). Falls back to
    ``uri`` as identity when ``source_id`` is absent/None.
    """
    deduped = dedupe_ranked_by_key(
        candidates,
        key=lambda c: getattr(c, "source_id", None) or getattr(c, "uri", None),
    )
    return [c.uri for c in deduped]


__all__ = ["dcg", "dedupe_ranked_by_key", "dedupe_uris_by_source", "ndcg", "query_metrics"]
