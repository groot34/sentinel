"""Controlled retrieval experiments for Sentinel knowledge evaluation.

Runs the real FastEmbed model + real PostgreSQL/pgvector once per dataset,
then evaluates retrieval *variants* offline against the stored candidates —
no re-ingestion per variant. Used for Work Package 2 calibration:

- semantic candidate-limit and score-distribution analysis
- keyword AND (``websearch_to_tsquery``) vs OR (``to_tsquery``) comparison
- RRF ``rrf_k`` / per-arm candidate-depth sweep via ``fuse_rankings``
- conservative similarity-threshold calibration on answerable vs
  expected-empty queries

This module is opt-in like ``knowledge_eval``: it never runs under pytest
collection and never downloads the model unless ``--allow-download``.
Experiment results are diagnostic — they do NOT change production defaults.

Usage::

    SENTINEL_DATABASE_URL=postgresql://... python -m eval.knowledge_experiments \
        --dataset v2
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from core.embeddings.base import BaseEmbeddingProvider
from core.knowledge.retriever import fuse_rankings
from core.persistence.knowledge_store import (
    KnowledgeSearchCandidate,
    PostgresKnowledgeStore,
    build_or_tsquery,
)

import eval.knowledge_eval as ke
from eval.knowledge.dataset import EvalDataset, load_dataset
from eval.retrieval_metrics import (
    dedupe_uris_by_source,
    query_metrics,
)

RESULTS_DIR = Path(__file__).resolve().parent / "knowledge" / "results"

_ANALYSIS_LIMIT = 200  # deep candidate pull for offline variant scoring


def _or_tsquery_terms(query: str) -> str:
    """OR-joined ``to_tsquery`` expression via the shared production builder
    (:func:`core.persistence.knowledge_store.build_or_tsquery`) so experiment
    variants measure exactly what production ``search_keyword`` does."""
    return build_or_tsquery(query)


def _search_keyword_or(
    store: PostgresKnowledgeStore,
    owner_user_id: str,
    query: str,
    limit: int,
) -> List[KnowledgeSearchCandidate]:
    """Keyword arm variant: OR-joined ``to_tsquery`` instead of AND-joined
    ``websearch_to_tsquery``. Same owner/status SQL scoping and ts_rank_cd
    scoring — only the query operator differs. Read-only experiment path.
    """
    tsq = _or_tsquery_terms(query)
    if not tsq:
        return []
    with store.pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                WITH q AS (
                    SELECT to_tsquery('english', %s) AS tsq
                )
                SELECT {", ".join(store._SEARCH_COLUMNS)},
                       ts_rank_cd(c.search, q.tsq, 32) AS score
                FROM q
                JOIN knowledge_chunks c ON c.search @@ q.tsq
                JOIN knowledge_sources s
                  ON s.source_id = c.source_id
                 AND s.owner_user_id = c.owner_user_id
                WHERE c.owner_user_id = %s
                  AND s.status = 'active'
                ORDER BY score DESC, c.chunk_id ASC
                LIMIT %s;
                """,
                (tsq, owner_user_id, limit),
            )
            return [
                store._row_to_candidate(row[:10], float(row[10]))
                for row in cur.fetchall()
            ]


def _uris(cands: Sequence[Any], prefix: str, k: int,
          source_level: bool = False) -> List[str]:
    seq = dedupe_uris_by_source(cands) if source_level else [c.uri for c in cands]
    return [ke.original_uri(u, prefix) for u in seq[:k]]


def _fused_uris(
    semantic: Sequence[KnowledgeSearchCandidate],
    keyword: Sequence[KnowledgeSearchCandidate],
    *,
    sem_limit: int,
    key_limit: int,
    rrf_k: int,
    k: int,
    source_level: bool,
) -> List[str]:
    fused = fuse_rankings(
        list(semantic[:sem_limit]),
        list(keyword[:key_limit]),
        rrf_k=rrf_k,
    )
    if source_level:
        seen = set()
        out = []
        for e in fused:
            key = e.candidate.source_id or e.candidate.chunk_id
            if key in seen:
                continue
            seen.add(key)
            out.append(e.candidate.uri)
            if len(out) >= k:
                break
        return out
    return [e.candidate.uri for e in fused[:k]]


def _aggregate(rows: List[Dict[str, float]]) -> Dict[str, float]:
    if not rows:
        return {}
    return {m: sum(r[m] for r in rows) / len(rows) for m in rows[0]}


def run_experiments(
    store: PostgresKnowledgeStore,
    embedder: BaseEmbeddingProvider,
    owners: Dict[str, str],
    dataset: EvalDataset,
    *,
    uri_prefix: str,
    k: int = ke.DEFAULT_TOP_K,
) -> Dict[str, Any]:
    """Deep-pull candidates once, then score every variant offline."""
    query_owner = owners["user_a"]

    # -- Deep candidate pull (one embedding + three searches per query) ----
    per_query_raw = []
    for query in dataset.queries:
        t0 = time.perf_counter()
        vector = embedder.embed_text(query.text)
        embed_ms = (time.perf_counter() - t0) * 1000
        sem = store.search_semantic(query_owner, vector, limit=_ANALYSIS_LIMIT)
        key_and = store.search_keyword(query_owner, query.text,
                                       limit=_ANALYSIS_LIMIT)
        key_or = _search_keyword_or(store, query_owner, query.text,
                                    limit=_ANALYSIS_LIMIT)
        per_query_raw.append({
            "query": query,
            "vector": vector,
            "semantic": sem,
            "keyword_and": key_and,
            "keyword_or": key_or,
            "embed_ms": round(embed_ms, 3),
        })

    # -- Score-distribution capture ----------------------------------------
    # similarity = 1 - cosine_distance for every semantic candidate.
    dist_rows = []
    for item in per_query_raw:
        q = item["query"]
        rel = q.qrels
        for rank, cand in enumerate(item["semantic"], start=1):
            uri = ke.original_uri(cand.uri, uri_prefix)
            dist_rows.append({
                "query_id": q.query_id,
                "expected_empty": q.expected_empty,
                "rank": rank,
                "uri": uri,
                "grade": rel.get(uri, 0),
                "similarity": round(1.0 - float(cand.score), 6),
            })

    def _dist_summary(rows, pred):
        sims = [r["similarity"] for r in rows if pred(r)]
        return {
            "n": len(sims),
            "min": min(sims) if sims else None,
            "max": max(sims) if sims else None,
            "mean": round(sum(sims) / len(sims), 6) if sims else None,
        }

    # -- Variant grid -------------------------------------------------------
    variants = []
    rrf_ks = [20, 60, 120]
    key_modes = ["and", "or"]

    # Single-arm baselines at full depth.
    for mode in key_modes:
        for lvl in ("chunk", "src"):
            rows = []
            for item in per_query_raw:
                q = item["query"]
                # semantic arm is mode-independent; keyword arm uses mode.
                if mode == "and":
                    arm = item["keyword_and"]
                else:
                    arm = item["keyword_or"]
                uris = _uris(arm, uri_prefix, k, source_level=(lvl == "src"))
                rows.append(query_metrics(uris, q.qrels, k))
            variants.append({
                "name": f"keyword_{mode}_{lvl}",
                "config": {"keyword_mode": mode, "dedupe": lvl == "src"},
                "aggregate": _aggregate(rows),
            })

    # Semantic arm at several limits (limit only matters vs analysis depth).
    for lvl in ("chunk", "src"):
        rows = []
        for item in per_query_raw:
            q = item["query"]
            uris = _uris(item["semantic"], uri_prefix, k,
                         source_level=(lvl == "src"))
            rows.append(query_metrics(uris, q.qrels, k))
        variants.append({
            "name": f"semantic_{lvl}",
            "config": {"dedupe": lvl == "src"},
            "aggregate": _aggregate(rows),
        })

    # Hybrid grid: keyword mode × rrf_k × dedupe (limits fixed at 50 first,
    # then a small limit sweep at the best rrf_k).
    for mode in key_modes:
        for rrf_k in rrf_ks:
            for lvl in ("chunk", "src"):
                rows = []
                for item in per_query_raw:
                    q = item["query"]
                    key = item["keyword_and"] if mode == "and" else item["keyword_or"]
                    uris = [
                        ke.original_uri(u, uri_prefix)
                        for u in _fused_uris(
                            item["semantic"], key,
                            sem_limit=50, key_limit=50, rrf_k=rrf_k, k=k,
                            source_level=(lvl == "src"),
                        )
                    ]
                    rows.append(query_metrics(uris, q.qrels, k))
                variants.append({
                    "name": f"hybrid_{mode}_rrf{rrf_k}_{lvl}",
                    "config": {
                        "keyword_mode": mode, "rrf_k": rrf_k,
                        "sem_limit": 50, "key_limit": 50,
                        "dedupe": lvl == "src",
                    },
                    "aggregate": _aggregate(rows),
                })

    # Limit sweep at rrf_k=60 for the stronger keyword mode.
    for sem_lim in (20, 200):
        for key_lim in (20, 200):
            for lvl in ("src",):
                rows = []
                for item in per_query_raw:
                    q = item["query"]
                    uris = [
                        ke.original_uri(u, uri_prefix)
                        for u in _fused_uris(
                            item["semantic"], item["keyword_or"],
                            sem_limit=sem_lim, key_limit=key_lim,
                            rrf_k=60, k=k, source_level=(lvl == "src"),
                        )
                    ]
                    rows.append(query_metrics(uris, q.qrels, k))
                variants.append({
                    "name": f"hybrid_or_sem{sem_lim}_key{key_lim}_{lvl}",
                    "config": {
                        "keyword_mode": "or", "rrf_k": 60,
                        "sem_limit": sem_lim, "key_limit": key_lim,
                        "dedupe": lvl == "src",
                    },
                    "aggregate": _aggregate(rows),
                })

    # -- Threshold calibration ----------------------------------------------
    # Apply a minimum semantic similarity post-filter to the semantic arm
    # and to hybrid fusion (drop fused entries whose best semantic
    # similarity is below t). similarity = 1 - cosine distance.
    thresholds = [None, 0.50, 0.55, 0.60, 0.65, 0.70]
    threshold_rows = []
    for t in thresholds:
        sem_rows, hyb_rows, empty_hits = [], [], {"sem": 0, "hyb": 0}
        n_empty = 0
        for item in per_query_raw:
            q = item["query"]
            rel = q.qrels
            sem = item["semantic"]
            if t is not None:
                sem = [c for c in sem if (1.0 - float(c.score)) >= t]
            sem_uris = [
                ke.original_uri(u, uri_prefix)
                for u in dedupe_uris_by_source(sem)[:k]
            ]
            sem_rows.append(query_metrics(sem_uris, rel, k))

            # Hybrid: fuse then drop entries below threshold on semantic
            # similarity (keyword-only entries have no semantic score —
            # keep them only if they also appear in semantic arm? For the
            # experiment, drop fused entries lacking semantic similarity).
            key = item["keyword_and"]
            fused = fuse_rankings(sem[:50], key[:50], rrf_k=60)
            sem_sim = {c.chunk_id: 1.0 - float(c.score) for c in item["semantic"]}
            if t is not None:
                fused = [
                    e for e in fused
                    if sem_sim.get(e.candidate.chunk_id, -1.0) >= t
                ]
            seen = set()
            hyb_uris = []
            for e in fused:
                cid = e.candidate.source_id or e.candidate.chunk_id
                if cid in seen:
                    continue
                seen.add(cid)
                hyb_uris.append(ke.original_uri(e.candidate.uri, uri_prefix))
                if len(hyb_uris) >= k:
                    break
            hyb_rows.append(query_metrics(hyb_uris, rel, k))
            if q.expected_empty:
                n_empty += 1
                if sem_uris:
                    empty_hits["sem"] += 1
                if hyb_uris:
                    empty_hits["hyb"] += 1
        threshold_rows.append({
            "threshold": t,
            "semantic": _aggregate(sem_rows),
            "hybrid_src": _aggregate(hyb_rows),
            "expected_empty_queries": n_empty,
            "empty_semantic_nonempty": empty_hits["sem"],
            "empty_hybrid_nonempty": empty_hits["hyb"],
        })

    return {
        "dataset": dataset.name,
        "dataset_version": dataset.version,
        "k": k,
        "analysis_limit": _ANALYSIS_LIMIT,
        "queries": len(dataset.queries),
        "score_distributions": {
            "relevant_semantic_similarity": _dist_summary(
                dist_rows, lambda r: r["grade"] > 0
            ),
            "irrelevant_semantic_similarity": _dist_summary(
                dist_rows, lambda r: r["grade"] == 0
            ),
            "expected_empty_topk_semantic_similarity": _dist_summary(
                dist_rows,
                lambda r: r["expected_empty"] and r["rank"] <= k,
            ),
            "answerable_topk_semantic_similarity": _dist_summary(
                dist_rows,
                lambda r: not r["expected_empty"] and r["rank"] <= k,
            ),
        },
        "distance_rows": dist_rows,
        "variants": variants,
        "thresholds": threshold_rows,
        "embed_ms_total": round(
            sum(i["embed_ms"] for i in per_query_raw), 3
        ),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.knowledge_experiments",
        description="Controlled retrieval experiments (diagnostic only).",
    )
    parser.add_argument("--dataset", default="v2", choices=["v1", "v2"])
    parser.add_argument("--db-env-var", default="SENTINEL_DATABASE_URL")
    parser.add_argument("--owner", default=ke.DEFAULT_EVAL_OWNER)
    parser.add_argument("--output", default=None)
    parser.add_argument("--allow-download", action="store_true")
    args = parser.parse_args(argv)

    try:
        embedder = ke._build_embedder(args.allow_download)
        store = ke._store_from_env(args.db_env_var)
        dataset = load_dataset(args.dataset)
    except Exception as exc:
        print(f"knowledge_experiments: {exc}", file=sys.stderr)
        return 2

    owners = ke._eval_owners(args.owner)
    uri_prefix = ke.DATASET_URI_PREFIXES[args.dataset]
    owner_created: Dict[str, bool] = {}
    eval_sources: Dict[str, Dict[str, str]] = {}
    try:
        for oid in owners.values():
            owner_created[oid] = ke._prepare_owner(store, oid)
        eval_sources, _ingest_ms, _embed_ms = ke.ingest_dataset(
            store, embedder, owners, dataset,
            uri_prefix=uri_prefix, set_status=ke._pg_set_status(store),
        )
        result = run_experiments(
            store, embedder, owners, dataset, uri_prefix=uri_prefix
        )
        result["run_at"] = datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        )
        result["model"] = {
            "provider": embedder.provider_name,
            "model_name": embedder.model_name,
            "device": getattr(embedder, "device", None),
        }
        result["real_fastembed"] = ke._is_real_fastembed(embedder)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        out = Path(args.output) if args.output else RESULTS_DIR / (
            f"experiments_{args.dataset}_{stamp}_{__import__('uuid').uuid4().hex[:6]}.json"
        )
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")

        # Console digest: top variants by hybrid nDCG.
        hyb = [v for v in result["variants"] if v["name"].startswith("hybrid")]
        hyb.sort(key=lambda v: v["aggregate"].get("ndcg@k", 0), reverse=True)
        print(f"knowledge_experiments: wrote {out}")
        print("  top hybrid variants (src-level):")
        for v in hyb[:8]:
            m = v["aggregate"]
            print(f"    {v['name']:38s} nDCG={m['ndcg@k']:.3f} "
                  f"P@5={m['p@k']:.3f} MRR={m['mrr']:.3f}")
        print("  thresholds:")
        for t in result["thresholds"]:
            print(f"    t={t['threshold']}: sem nDCG={t['semantic'].get('ndcg@k', 0):.3f} "
                  f"hyb nDCG={t['hybrid_src'].get('ndcg@k', 0):.3f} "
                  f"empty sem/hyb nonempty={t['empty_semantic_nonempty']}/{t['empty_hybrid_nonempty']}/{t['expected_empty_queries']}")
        return 0
    except ke.KnowledgeEvalError as exc:
        print(f"knowledge_experiments: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"knowledge_experiments: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    finally:
        try:
            ke._cleanup(store, eval_sources, owner_created)
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()


if __name__ == "__main__":
    raise SystemExit(main())
