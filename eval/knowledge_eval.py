"""Real FastEmbed retrieval baseline runner (Mission 29.7.1).

Measures the *actual* retrieval quality of Sentinel's configured embedding
model against the labelled corpus in ``tests/test_knowledge_retrieval_eval.py``
— the same documents, queries, graded relevance judgements and metric
implementations — but with real ``FastEmbedProvider`` embeddings and a real
``PostgresKnowledgeStore``/pgvector backend instead of the synthetic
``GeometryEmbedder`` + in-memory store used by the offline suite.

This module is NEVER imported by pytest collection and NEVER runs during
ordinary test runs: the FastEmbed model is only constructed inside
:func:`main`. Unit tests for the runner mechanics inject fake providers and
stores and never touch the network, the model cache or PostgreSQL.

Usage::

    SENTINEL_DATABASE_URL=postgresql://... python -m eval.knowledge_eval
    SENTINEL_DATABASE_URL=postgresql://... python -m eval.knowledge_eval \
        --allow-download --output eval/knowledge/results/my_run.json

The model is loaded with ``local_files_only=True`` by default: if
``BAAI/bge-small-en-v1.5`` is not already in the fastembed cache the run
fails with an actionable message instead of silently downloading ~100 MB.
Pass ``--allow-download`` to permit a first-time download.

Data safety: the corpus has two owners (``user_a`` queried, ``user_b`` for
isolation checks). Each maps to a dedicated ``<owner>_a`` / ``<owner>_b``
evaluation user, documents are ingested under ``eval-29.7.1/``-prefixed
URIs, and cleanup deletes exactly those sources — plus the eval user rows,
only for users this run created. Existing user knowledge is never touched.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from core.domain.knowledge import KnowledgeSearchResponse
from core.embeddings.base import BaseEmbeddingProvider
from core.embeddings.errors import EmbeddingError
from core.knowledge import (
    KnowledgeIngestionService,
    KnowledgeRetriever,
)
from core.knowledge.errors import KnowledgeError
from core.persistence.knowledge_store import PostgresKnowledgeStore

from eval.knowledge.dataset import EvalDataset, load_dataset
from eval.retrieval_metrics import (
    dedupe_uris_by_source,
    query_metrics as _query_metrics,
)

#: Evaluation implementation version recorded in every artifact.
EVAL_VERSION = "29.7.1"

#: Default dedicated owner prefix; per-corpus-owner ids are ``<owner>_a``
#: and ``<owner>_b``. User rows are created if absent and removed again only
#: when this runner created them.
DEFAULT_EVAL_OWNER = "eval_knowledge_baseline"

#: URI prefix making every evaluation source identifiable and impossible to
#: collide with real user documents (canonicalise_uri-safe relative path).
DEFAULT_URI_PREFIX = "eval-29.7.1/"

#: Retrieval configuration mirrors production defaults (retriever.py).
SEMANTIC_CANDIDATES = 50
KEYWORD_CANDIDATES = 50
RRF_K = 60
DEFAULT_TOP_K = 5
MAX_TOP_K = 20

RESULTS_DIR = Path(__file__).resolve().parent / "knowledge" / "results"


class KnowledgeEvalError(Exception):
    """Raised for actionable evaluation-runner failures."""


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without PG or the real model)
# ---------------------------------------------------------------------------

def eval_uri(uri: str, prefix: str = DEFAULT_URI_PREFIX) -> str:
    """Map a corpus URI to its namespaced evaluation URI."""
    return f"{prefix}{uri}"


def original_uri(uri: str, prefix: str = DEFAULT_URI_PREFIX) -> str:
    """Strip the evaluation prefix; pass through foreign URIs unchanged."""
    return uri[len(prefix):] if uri.startswith(prefix) else uri


def aggregate_metrics(rows: Sequence[Dict[str, float]]) -> Dict[str, float]:
    """Mean of each metric across per-query rows."""
    if not rows:
        return {}
    return {m: sum(r[m] for r in rows) / len(rows) for m in rows[0]}


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 3)


def ingest_dataset(
    store: Any,
    embedder: BaseEmbeddingProvider,
    owners: Mapping[str, str],
    dataset: EvalDataset,
    *,
    uri_prefix: str = DEFAULT_URI_PREFIX,
    set_status: Optional[Callable[[str, str, str], None]] = None,
) -> Tuple[Dict[str, Dict[str, str]], List[float], List[float]]:
    """Ingest every dataset document through the real ingestion service.

    Returns ``(eval_sources, ingest_ms, embed_ms)`` where ``eval_sources``
    maps eval URI -> ``{"owner", "source_id"}`` for caller cleanup.
    Non-active documents are flipped via ``set_status`` after ingest.
    Embedding wall-time is captured separately from total ingest time.
    """
    service = KnowledgeIngestionService(
        store, embedder, source_types=["doc", "runbook", "github_doc"]
    )
    eval_sources: Dict[str, Dict[str, str]] = {}
    ingest_ms: List[float] = []
    embed_ms: List[float] = []

    # Time embedding separately from the rest of ingestion: the service
    # calls embedder.embed() once per document; embed_text() routes through
    # embed() too, so query embeddings are captured as well.
    real_embed = embedder.embed

    def timed_embed(texts, _real=real_embed, _sink=embed_ms):
        t0 = time.perf_counter()
        try:
            return _real(texts)
        finally:
            _sink.append(_ms(t0))

    embedder.embed = timed_embed  # type: ignore[method-assign]
    try:
        for doc in dataset.documents:
            owner = owners.get(doc.owner)
            if owner is None:
                raise KnowledgeEvalError(
                    f"No eval owner mapped for dataset owner {doc.owner!r}"
                )
            evald = eval_uri(doc.uri, uri_prefix)
            t0 = time.perf_counter()
            result = service.ingest_document(
                owner_user_id=owner,
                source_type=doc.source_type,
                uri=evald,
                content=doc.content.encode("utf-8"),
                metadata=dict(doc.metadata),
            )
            ingest_ms.append(_ms(t0))
            eval_sources[evald] = {
                "owner": owner,
                "source_id": result.source_id,
            }
            if doc.status != "active" and set_status is not None:
                set_status(owner, result.source_id, doc.status)
    finally:
        embedder.embed = real_embed  # type: ignore[method-assign]
    return eval_sources, ingest_ms, embed_ms


def run_eval(
    store: Any,
    embedder: BaseEmbeddingProvider,
    owners: Mapping[str, str],
    dataset: EvalDataset,
    *,
    uri_prefix: str = DEFAULT_URI_PREFIX,
    k: int = DEFAULT_TOP_K,
    set_status: Optional[Callable[[str, str, str], None]] = None,
) -> Dict[str, Any]:
    """Ingest the dataset corpus and evaluate all three retrieval arms.

    ``owners`` maps each dataset owner key (``user_a``/``user_b``) to the
    actual owner id used in the store, preserving two-owner isolation
    semantics. Queries run as ``owners["user_a"]``.

    Works against any store implementing the ingestion + search interface
    (``PostgresKnowledgeStore`` in production runs, the in-memory eval store
    in unit tests). Does NOT create or delete users — the caller owns
    lifecycle. Returns the artifact payload plus ``eval_sources`` (exact
    ``(owner, source_id)`` pairs ingested, for caller cleanup).

    Documents whose dataset ``status`` is not ``active`` are flipped via
    ``set_status(owner, source_id, status)`` after ingestion, matching how
    stale/deleted sources behave in production retrieval.
    """
    if "user_a" not in owners:
        raise KnowledgeEvalError("owners map must contain 'user_a'")
    query_owner = owners["user_a"]

    retriever = KnowledgeRetriever(
        store,
        embedder,
        semantic_limit=SEMANTIC_CANDIDATES,
        keyword_limit=KEYWORD_CANDIDATES,
        rrf_k=RRF_K,
        max_top_k=MAX_TOP_K,
    )

    eval_sources, ingest_ms, embed_ms = ingest_dataset(
        store, embedder, owners, dataset,
        uri_prefix=uri_prefix, set_status=set_status,
    )

    per_query: List[Dict[str, Any]] = []
    arm_rows: Dict[str, List[Dict[str, float]]] = {
        "semantic": [], "keyword": [], "hybrid": [],
        "semantic_src": [], "keyword_src": [], "hybrid_src": [],
    }
    expected_empty_rows: List[Dict[str, Any]] = []

    for query in dataset.queries:
        qtext = query.text
        rel = dict(query.qrels)

        # Semantic arm: embed query, then pgvector cosine search.
        # Chunk-level ranking uses the raw top-k candidates; source-level
        # deduplicates the FULL candidate list by source_id first, so a
        # multi-chunk source cannot occupy several top-k slots.
        t0 = time.perf_counter()
        vector = embedder.embed_text(qtext)
        embed_query_ms = _ms(t0)
        t0 = time.perf_counter()
        sem_cands = store.search_semantic(
            query_owner, vector, limit=SEMANTIC_CANDIDATES
        )
        sem_ms = _ms(t0)
        sem_uris = [
            original_uri(c.uri, uri_prefix) for c in sem_cands[:k]
        ]
        sem_src_uris = [
            original_uri(u, uri_prefix)
            for u in dedupe_uris_by_source(sem_cands)[:k]
        ]

        # Keyword arm: PostgreSQL FTS only.
        t0 = time.perf_counter()
        key_cands = store.search_keyword(
            query_owner, qtext, limit=KEYWORD_CANDIDATES
        )
        key_ms = _ms(t0)
        key_uris = [
            original_uri(c.uri, uri_prefix) for c in key_cands[:k]
        ]
        key_src_uris = [
            original_uri(u, uri_prefix)
            for u in dedupe_uris_by_source(key_cands)[:k]
        ]

        # Hybrid arm: production KnowledgeRetriever. Chunk-level uses the
        # default contract (dedupe_by_source=False — identical to the v1/v2
        # baselines); source-level passes dedupe_by_source=True.
        t0 = time.perf_counter()
        response: KnowledgeSearchResponse = retriever.search(
            owner_user_id=query_owner, query=qtext, top_k=k
        )
        hyb_ms = _ms(t0)
        hyb_uris = [original_uri(h.uri, uri_prefix) for h in response.hits]

        t0 = time.perf_counter()
        response_src: KnowledgeSearchResponse = retriever.search(
            owner_user_id=query_owner, query=qtext, top_k=k,
            dedupe_by_source=True,
        )
        hyb_src_ms = _ms(t0)
        hyb_src_uris = [
            original_uri(h.uri, uri_prefix) for h in response_src.hits
        ]

        row: Dict[str, Any] = {
            "query_id": query.query_id,
            "query": qtext,
            "expected_empty": query.expected_empty,
            "relevance": rel,
        }
        arm_uris = {
            "semantic": sem_uris, "keyword": key_uris, "hybrid": hyb_uris,
            "semantic_src": sem_src_uris, "keyword_src": key_src_uris,
            "hybrid_src": hyb_src_uris,
        }
        for arm, uris in arm_uris.items():
            m = _query_metrics(uris, rel, k)
            arm_rows[arm].append(m)
            row[f"{arm}_uris"] = uris
            row[f"{arm}_metrics"] = m
        row.update({
            "semantic_candidates": len(sem_cands),
            "keyword_candidates": len(key_cands),
            "hybrid_hits": len(response.hits),
            "hybrid_src_hits": len(response_src.hits),
            "hybrid_semantic_count": response.semantic_count,
            "hybrid_keyword_count": response.keyword_count,
            "embed_query_ms": embed_query_ms,
            "semantic_search_ms": sem_ms,
            "keyword_search_ms": key_ms,
            "hybrid_search_ms": hyb_ms,
            "hybrid_src_search_ms": hyb_src_ms,
        })
        per_query.append(row)
        if query.expected_empty:
            expected_empty_rows.append({
                "query_id": query.query_id,
                "semantic_hits": len(sem_uris),
                "keyword_hits": len(key_uris),
                "hybrid_hits": len(hyb_uris),
                "hybrid_src_hits": len(hyb_src_uris),
                "any_relevant_hit": any(
                    rel.get(u, 0) > 0 for u in hyb_src_uris
                ),
            })

    # No-answer behaviour summary: how often each arm returned *any*
    # candidate for expected-empty queries (the semantic arm has no
    # relevance threshold by design; this measures exposure, not pass/fail).
    empty_summary = {
        "queries": len(expected_empty_rows),
        "semantic_returned_candidates": sum(
            1 for r in expected_empty_rows if r["semantic_hits"] > 0
        ),
        "keyword_returned_candidates": sum(
            1 for r in expected_empty_rows if r["keyword_hits"] > 0
        ),
        "hybrid_returned_candidates": sum(
            1 for r in expected_empty_rows if r["hybrid_hits"] > 0
        ),
        "hybrid_src_returned_candidates": sum(
            1 for r in expected_empty_rows if r["hybrid_src_hits"] > 0
        ),
        "hybrid_returned_relevant": sum(
            1 for r in expected_empty_rows if r["any_relevant_hit"]
        ),
    }

    return {
        "dataset_info": {
            "name": dataset.name,
            "version": dataset.version,
            "documents": len(dataset.documents),
            "queries": len(dataset.queries),
            "expected_empty_queries": len(expected_empty_rows),
            "synthetic": dataset.synthetic,
            "review_status": dataset.review_status,
        },
        "per_query": per_query,
        "aggregate": {
            arm: aggregate_metrics(rows) for arm, rows in arm_rows.items()
        },
        "expected_empty": empty_summary,
        "latency": {
            "ingest_total_ms": round(sum(ingest_ms), 3),
            "ingest_per_doc_ms": ingest_ms,
            "embed_calls_ms": embed_ms,
            "embed_total_ms": round(sum(embed_ms), 3),
        },
        "counts": {
            "documents": len(dataset.documents),
            "queries": len(dataset.queries),
            "k": k,
            "sources_ingested": len(eval_sources),
        },
        "eval_sources": eval_sources,
    }


def _cached_model_revision(embedder: BaseEmbeddingProvider) -> Optional[str]:
    """Best-effort fastembed cache revision (snapshot hash) for the model.

    Returns None when the cache layout is unfamiliar — never invents a
    revision. Only meaningful for the real FastEmbed provider.
    """
    if embedder.provider_name != "fastembed":
        return None
    cache = os.getenv("FASTEMBED_CACHE_PATH") or str(
        Path(os.environ.get("TEMP", "/tmp")) / "fastembed_cache"
    )
    try:
        snaps = list(Path(cache).glob("models--*/snapshots/*"))
    except OSError:
        return None
    return snaps[0].name if snaps else None


def _is_real_fastembed(embedder: BaseEmbeddingProvider) -> bool:
    """True only for the genuine FastEmbedProvider class.

    An isinstance check against the concrete provider — a test double that
    merely imitates ``provider_name``/``model_name`` attributes cannot label
    an artifact as a real FastEmbed run.
    """
    try:
        from core.embeddings.fastembed_provider import FastEmbedProvider
    except Exception:
        return False
    return (
        isinstance(embedder, FastEmbedProvider)
        and embedder.provider_name == "fastembed"
    )


def build_artifact(
    eval_payload: Dict[str, Any],
    embedder: BaseEmbeddingProvider,
    *,
    store_description: str,
    dataset_tag: str = "v1",
    uri_prefix: str = DEFAULT_URI_PREFIX,
    eval_version: str = EVAL_VERSION,
    model_revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble the JSON artifact. ``real_fastembed`` is computed via
    isinstance against the concrete provider — never asserted, never
    spoofable by attribute imitation."""
    real = _is_real_fastembed(embedder)
    payload = dict(eval_payload)
    payload.pop("eval_sources", None)  # internal cleanup handles, not artifact
    return {
        "artifact": "sentinel-knowledge-retrieval-eval",
        "eval_version": eval_version,
        "dataset": dataset_tag,
        "run_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "evaluation_kind": "real-fastembed" if real else "non-production-embedder",
        "real_fastembed": real,
        "model": {
            "provider": embedder.provider_name,
            "model_name": embedder.model_name,
            "dimensions": embedder.dimensions,
            "device": getattr(embedder, "device", None),
            "local_files_only": getattr(embedder, "_local_files_only", None),
            "cache_revision": model_revision,
        },
        "store": {"backend": store_description},
        "retrieval_config": {
            "semantic_candidates": SEMANTIC_CANDIDATES,
            "keyword_candidates": KEYWORD_CANDIDATES,
            "rrf_k": RRF_K,
            "top_k": DEFAULT_TOP_K,
            "max_top_k": MAX_TOP_K,
        },
        "corpus": {
            "documents": payload["counts"]["documents"],
            "queries": payload["counts"]["queries"],
            "owners": sorted(set(payload.get("_owner_ids", []))),
            "uri_prefix": uri_prefix,
        },
        **{k: v for k, v in payload.items() if k not in ("counts", "_owner_ids")},
        # "dataset" tag intentionally set above; dataset_info carries the
        # loaded dataset's name/version/counts metadata.
        "counts": payload["counts"],
    }


def artifact_path(output: Optional[str] = None, dataset: str = "v1") -> Path:
    """Timestamped+unique default path; never overwrites a previous run."""
    if output:
        return Path(output)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return RESULTS_DIR / (
        f"fastembed_baseline_{dataset}_{stamp}_{uuid.uuid4().hex[:6]}.json"
    )


def write_artifact(
    path: Path, artifact: Dict[str, Any], *, overwrite: bool = False
) -> Path:
    """Write the JSON artifact, refusing to clobber an existing file unless
    ``overwrite`` was explicitly requested."""
    path = Path(path)
    if path.exists() and not overwrite:
        raise KnowledgeEvalError(
            f"Refusing to overwrite existing artifact {path}; pass an "
            "explicit --output with --overwrite, or omit --output for a "
            "timestamped filename."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------------------
# PostgreSQL lifecycle (production path only)
# ---------------------------------------------------------------------------

def _store_from_env(env_var: str) -> PostgresKnowledgeStore:
    conninfo = os.getenv(env_var, "").strip()
    if not conninfo:
        raise KnowledgeEvalError(
            f"{env_var} is not set. Point it at the Sentinel PostgreSQL "
            "instance (e.g. postgresql://user:pass@127.0.0.1:5433/sentinel_db) "
            "and re-run."
        )
    try:
        store = PostgresKnowledgeStore(conninfo)
        with store.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return store
    except Exception as exc:
        raise KnowledgeEvalError(
            f"Cannot connect to PostgreSQL via {env_var}: "
            f"{type(exc).__name__}. Start the Sentinel postgres container "
            "(docker compose up -d postgres) and check the URL."
        ) from exc


def _pg_set_status(store: PostgresKnowledgeStore):
    def _set(owner: str, source_id: str, status: str) -> None:
        with store.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE knowledge_sources SET status = %s "
                    "WHERE source_id = %s AND owner_user_id = %s",
                    (status, source_id, owner),
                )
    return _set


def _prepare_owner(store: PostgresKnowledgeStore, owner: str) -> bool:
    """Create the eval user row; returns True if this run created it."""
    from core.domain.user import User
    from core.persistence.users import PostgresUserStore

    with PostgresUserStore(store.pool) as user_store:
        try:
            user_store.create_user(User(user_id=owner))
            return True
        except Exception:
            return False


def _cleanup(
    store: PostgresKnowledgeStore,
    eval_sources: Mapping[str, Mapping[str, str]],
    delete_users: Mapping[str, bool],
) -> None:
    """Delete exactly the evaluation-owned rows. Never touches other owners."""
    for ref in eval_sources.values():
        try:
            store.delete_source(ref["owner"], ref["source_id"])
        except Exception:
            pass
    for owner, created in delete_users.items():
        if not created:
            continue
        try:
            with store.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM users WHERE user_id = %s", (owner,))
        except Exception:
            pass


def _collect_source_ids(store: PostgresKnowledgeStore, owner: str,
                        prefix: str) -> List[str]:
    """Best-effort source_id discovery for cleanup when ingest failed early."""
    ids: List[str] = []
    try:
        items, _total = store.list_sources(owner_user_id=owner, limit=200)
        for it in items or []:
            uri = getattr(it, "uri", None) or (
                it.get("uri") if isinstance(it, dict) else None
            )
            sid = getattr(it, "source_id", None) or (
                it.get("source_id") if isinstance(it, dict) else None
            )
            if uri and sid and str(uri).startswith(prefix):
                ids.append(sid)
    except Exception:
        pass
    return ids


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_embedder(allow_download: bool) -> BaseEmbeddingProvider:
    from core.embeddings.fastembed_provider import FastEmbedProvider

    provider = FastEmbedProvider(local_files_only=not allow_download)
    # Probe once so a missing cache fails before any DB writes.
    try:
        provider.embed_text("sentinel embedding cache probe")
    except EmbeddingError as exc:
        hint = (
            "Model is not in the local fastembed cache. Run once with "
            "--allow-download to fetch it, or set FASTEMBED_CACHE_PATH."
            if not allow_download
            else ""
        )
        raise KnowledgeEvalError(
            f"FastEmbed model {provider.model_name!r} unavailable "
            f"(device={provider.device}): {exc}. {hint}"
        ) from exc
    return provider


def _eval_owners(base: str) -> Dict[str, str]:
    """Corpus owner -> dedicated eval owner id."""
    return {"user_a": f"{base}_a", "user_b": f"{base}_b"}


#: Per-dataset URI prefix so v1 and v2 evaluation sources can never collide.
DATASET_URI_PREFIXES = {
    "v1": "eval-29.7.1/",
    "v2": "eval-v2/",
}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.knowledge_eval",
        description="Real FastEmbed + PostgreSQL retrieval evaluation.",
    )
    parser.add_argument(
        "--dataset", default="v1", choices=["v1", "v2"],
        help="Evaluation dataset version (default %(default)s; v1 is the "
             "original 13-doc/10-query benchmark, v2 the expanded "
             "corpus.json/qrels.json benchmark).",
    )
    parser.add_argument(
        "--db-env-var", default="SENTINEL_DATABASE_URL",
        help="Env var holding the PostgreSQL conninfo "
             "(default SENTINEL_DATABASE_URL).",
    )
    parser.add_argument(
        "--owner", default=DEFAULT_EVAL_OWNER,
        help="Dedicated evaluation owner prefix; actual ids are "
             "<owner>_a and <owner>_b (default %(default)s).",
    )
    parser.add_argument(
        "--output", default=None,
        help="Artifact path; default is a unique timestamped file under "
             "eval/knowledge/results/.",
    )
    parser.add_argument(
        "--overwrite", action="store_true",
        help="Allow overwriting an existing --output file.",
    )
    parser.add_argument(
        "--allow-download", action="store_true",
        help="Permit fastembed to download the model if not cached "
             "(default: local files only, fail fast).",
    )
    args = parser.parse_args(argv)

    try:
        embedder = _build_embedder(args.allow_download)
        store = _store_from_env(args.db_env_var)
    except KnowledgeEvalError as exc:
        print(f"knowledge_eval: {exc}", file=sys.stderr)
        return 2

    owners = _eval_owners(args.owner)
    uri_prefix = DATASET_URI_PREFIXES[args.dataset]
    try:
        dataset = load_dataset(args.dataset)
    except Exception as exc:
        print(f"knowledge_eval: dataset {args.dataset!r} failed to load: {exc}",
              file=sys.stderr)
        return 2

    owner_created: Dict[str, bool] = {}
    eval_sources: Dict[str, Dict[str, str]] = {}
    try:
        for oid in owners.values():
            owner_created[oid] = _prepare_owner(store, oid)

        payload = run_eval(
            store, embedder, owners, dataset,
            uri_prefix=uri_prefix,
            set_status=_pg_set_status(store),
        )
        payload["_owner_ids"] = sorted(owners.values())
        eval_sources = payload.pop("eval_sources", {})

        artifact = build_artifact(
            payload, embedder,
            store_description="postgresql-pgvector",
            dataset_tag=args.dataset,
            uri_prefix=uri_prefix,
            model_revision=_cached_model_revision(embedder),
        )
        out = write_artifact(
            artifact_path(args.output, dataset=args.dataset),
            artifact,
            overwrite=args.overwrite,
        )
        agg = artifact["aggregate"]
        print(f"knowledge_eval: wrote {out}")
        print(
            f"  model={artifact['model']['model_name']} "
            f"device={artifact['model']['device']} "
            f"real_fastembed={artifact['real_fastembed']}"
        )
        for arm in ("semantic", "keyword", "hybrid"):
            m = agg.get(arm, {})
            print(
                f"  {arm:9s} P@5={m.get('p@k', 0):.3f} "
                f"R@5={m.get('r@k', 0):.3f} "
                f"MRR={m.get('mrr', 0):.3f} "
                f"nDCG@5={m.get('ndcg@k', 0):.3f}"
            )
        return 0
    except KnowledgeEvalError as exc:
        print(f"knowledge_eval: {exc}", file=sys.stderr)
        return 2
    except KnowledgeError as exc:
        print(f"knowledge_eval: ingestion/retrieval failed: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(
            f"knowledge_eval: unexpected failure: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    finally:
        try:
            if not eval_sources:
                # run_eval may have failed mid-ingest; recover what we can.
                for oid in owners.values():
                    for sid in _collect_source_ids(
                        store, oid, uri_prefix
                    ):
                        eval_sources[f"{oid}:{sid}"] = {
                            "owner": oid, "source_id": sid,
                        }
            _cleanup(store, eval_sources, owner_created)
        finally:
            close = getattr(store, "close", None)
            if callable(close):
                close()


if __name__ == "__main__":
    raise SystemExit(main())
