"""Hybrid knowledge retrieval for the Sentinel RAG layer (Mission 29.4.1).

Combines the two retrieval arms already present in the schema — pgvector
cosine-distance semantic search and PostgreSQL full-text keyword search
(OR-joined ``to_tsquery`` terms built by
``core.persistence.knowledge_store.build_or_tsquery``) — and fuses their
rankings with Reciprocal Rank
Fusion::

    response = retriever.search(
        owner_user_id=owner_id,
        query="How do I recover the database after primary failure?",
        top_k=5,
    )

Synchronous, matching the rest of the codebase. All candidate filtering
(owner scope, ``active`` source status) happens inside SQL in the store —
this service never sees another owner's chunks.

Retrieved chunks are *untrusted reference documentation*: they carry no
``EV-*`` identifiers, never satisfy deterministic verification, and must be
labelled as such by any future agent integration.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence

from core.domain.knowledge import (
    KnowledgeSearchHit,
    KnowledgeSearchResponse,
)
from core.domain.user import effective_owner_user_id
from core.embeddings.base import BaseEmbeddingProvider
from core.embeddings.errors import EmbeddingError
from core.knowledge.errors import (
    KnowledgeError,
    KnowledgeInputError,
    KnowledgeRetrievalError,
)
from core.persistence.knowledge_store import (
    KnowledgeSearchCandidate,
    PostgresKnowledgeStore,
)

#: Candidates fetched per arm before fusion (Mission 29.4.1 policy).
DEFAULT_SEMANTIC_CANDIDATES = 50
DEFAULT_KEYWORD_CANDIDATES = 50

#: Reciprocal Rank Fusion constant (Cormack et al. standard value).
DEFAULT_RRF_K = 60

DEFAULT_TOP_K = 5
MAX_TOP_K = 20

#: Defensive bound on query length; embedding and FTS both degrade on
#: extremely long inputs. Generous — real queries are far shorter.
MAX_QUERY_LENGTH = 4000

#: GitHub provenance keys projected from source metadata into hits.
#: ``credential_ref`` and any other keys are deliberately never projected.
_PROVENANCE_KEYS = (
    "commit_sha",
    "repo_full_name",
    "blob_url",
    "path",
    "file_sha",
    "requested_ref",
    "connection_id",
)


@dataclass(frozen=True)
class _FusionEntry:
    """Accumulated per-chunk state during RRF fusion."""

    candidate: KnowledgeSearchCandidate
    rrf_score: float
    semantic_rank: Optional[int]
    semantic_distance: Optional[float]
    keyword_rank: Optional[int]
    keyword_score: Optional[float]


def _str_field(metadata: Dict[str, Any], key: str) -> Optional[str]:
    """Project a provenance field only when it is a non-empty string.

    Stored metadata is untrusted input: malformed values are dropped
    (returned as None), never coerced or allowed to crash retrieval.
    """
    value = metadata.get(key)
    if isinstance(value, str) and value.strip():
        return value
    return None


def _heading_path(metadata: Dict[str, Any]) -> Optional[List[str]]:
    value = metadata.get("heading_path")
    if isinstance(value, list) and all(isinstance(x, str) for x in value):
        return list(value)
    return None


def _line_field(metadata: Dict[str, Any], key: str) -> Optional[int]:
    value = metadata.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _candidate_to_hit(
    entry: _FusionEntry, rank: int
) -> KnowledgeSearchHit:
    cand = entry.candidate
    chunk_meta = cand.chunk_metadata if isinstance(cand.chunk_metadata, dict) else {}
    src_meta = cand.source_metadata if isinstance(cand.source_metadata, dict) else {}
    provenance = {k: _str_field(src_meta, k) for k in _PROVENANCE_KEYS}
    return KnowledgeSearchHit(
        chunk_id=cand.chunk_id,
        source_id=cand.source_id,
        owner_user_id=cand.owner_user_id,
        seq=cand.seq,
        content=cand.content,
        token_count=cand.token_count,
        rank=rank,
        rrf_score=entry.rrf_score,
        semantic_distance=entry.semantic_distance,
        semantic_rank=entry.semantic_rank,
        keyword_rank=entry.keyword_rank,
        keyword_score=entry.keyword_score,
        heading_path=_heading_path(chunk_meta),
        start_line=_line_field(chunk_meta, "start_line"),
        end_line=_line_field(chunk_meta, "end_line"),
        source_type=cand.source_type,
        uri=cand.uri,
        **provenance,
    )


def _dedupe_fused_by_source(
    entries: Sequence[_FusionEntry],
) -> List[_FusionEntry]:
    """Keep the first (highest-ranked) fused entry per ``source_id``.

    ``_FusionEntry.candidate.source_id`` is always populated by the store;
    a missing/empty id falls back to ``chunk_id`` so nothing is merged
    incorrectly.
    """
    seen = set()
    out = []
    for entry in entries:
        cand = entry.candidate
        key = cand.source_id or cand.chunk_id
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def fuse_rankings(
    semantic: Sequence[KnowledgeSearchCandidate],
    keyword: Sequence[KnowledgeSearchCandidate],
    *,
    rrf_k: int = DEFAULT_RRF_K,
) -> List[_FusionEntry]:
    """Fuse two ranked candidate lists with Reciprocal Rank Fusion.

    ``score(d) = Σ_arms 1 / (rrf_k + rank_arm(d))`` with 1-based ranks.
    ``chunk_id`` is the deduplication key — a chunk in both arms accumulates
    both contributions; similar *content* in different chunks is never
    merged.

    Deterministic total order: ``rrf_score`` desc, ``semantic_distance``
    asc (missing last), ``keyword_rank`` asc (missing last), ``chunk_id``
    asc.
    """
    if not isinstance(rrf_k, int) or isinstance(rrf_k, bool) or rrf_k < 1:
        raise KnowledgeInputError("rrf_k must be a positive integer")

    entries: Dict[str, Dict[str, Any]] = {}

    def _entry(chunk_id: str, candidate: KnowledgeSearchCandidate):
        e = entries.get(chunk_id)
        if e is None:
            e = {
                "candidate": candidate,
                "rrf_score": 0.0,
                "semantic_rank": None,
                "semantic_distance": None,
                "keyword_rank": None,
                "keyword_score": None,
            }
            entries[chunk_id] = e
        return e

    for rank, cand in enumerate(semantic, start=1):
        e = _entry(cand.chunk_id, cand)
        e["rrf_score"] += 1.0 / (rrf_k + rank)
        e["semantic_rank"] = rank
        e["semantic_distance"] = float(cand.score)

    for rank, cand in enumerate(keyword, start=1):
        e = _entry(cand.chunk_id, cand)
        e["rrf_score"] += 1.0 / (rrf_k + rank)
        e["keyword_rank"] = rank
        e["keyword_score"] = float(cand.score)

    def _sort_key(chunk_id: str):
        e = entries[chunk_id]
        return (
            -e["rrf_score"],
            e["semantic_distance"]
            if e["semantic_distance"] is not None
            else math.inf,
            e["keyword_rank"]
            if e["keyword_rank"] is not None
            else math.inf,
            chunk_id,
        )

    ordered = sorted(entries.keys(), key=_sort_key)
    return [
        _FusionEntry(
            candidate=entries[cid]["candidate"],
            rrf_score=entries[cid]["rrf_score"],
            semantic_rank=entries[cid]["semantic_rank"],
            semantic_distance=entries[cid]["semantic_distance"],
            keyword_rank=entries[cid]["keyword_rank"],
            keyword_score=entries[cid]["keyword_score"],
        )
        for cid in ordered
    ]


class KnowledgeRetriever:
    """Owner-scoped hybrid retrieval over the knowledge store.

    Args:
        store: ``PostgresKnowledgeStore`` (or compatible) providing
            ``search_semantic`` and ``search_keyword``.
        embedder: ``BaseEmbeddingProvider`` — the same provider/model used
            at ingestion time so query and document vectors share a space.
        semantic_limit / keyword_limit: Per-arm candidate depth.
        rrf_k: RRF constant.
        max_top_k: Hard ceiling for ``top_k``.
    """

    def __init__(
        self,
        store: PostgresKnowledgeStore,
        embedder: BaseEmbeddingProvider,
        semantic_limit: int = DEFAULT_SEMANTIC_CANDIDATES,
        keyword_limit: int = DEFAULT_KEYWORD_CANDIDATES,
        rrf_k: int = DEFAULT_RRF_K,
        max_top_k: int = MAX_TOP_K,
    ) -> None:
        required = ("search_semantic", "search_keyword")
        if not all(hasattr(store, name) for name in required):
            raise KnowledgeRetrievalError(
                "store must provide search_semantic() and search_keyword()"
            )
        if not isinstance(embedder, BaseEmbeddingProvider):
            raise KnowledgeRetrievalError(
                f"embedder must be a BaseEmbeddingProvider, "
                f"got {type(embedder).__name__}"
            )
        for name, value in (
            ("semantic_limit", semantic_limit),
            ("keyword_limit", keyword_limit),
        ):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise KnowledgeRetrievalError(f"{name} must be a positive integer")
        if not isinstance(rrf_k, int) or isinstance(rrf_k, bool) or rrf_k < 1:
            raise KnowledgeRetrievalError("rrf_k must be a positive integer")
        if (
            not isinstance(max_top_k, int)
            or isinstance(max_top_k, bool)
            or max_top_k < 1
        ):
            raise KnowledgeRetrievalError("max_top_k must be a positive integer")
        self._store = store
        self._embedder = embedder
        self._semantic_limit = semantic_limit
        self._keyword_limit = keyword_limit
        self._rrf_k = rrf_k
        self._max_top_k = max_top_k

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def search(
        self,
        *,
        owner_user_id: Optional[str],
        query: str,
        top_k: int = DEFAULT_TOP_K,
        dedupe_by_source: bool = False,
    ) -> KnowledgeSearchResponse:
        """Run hybrid retrieval for ``query`` under ``owner_user_id``.

        ``dedupe_by_source=True`` collapses fused candidates to the
        highest-ranked chunk per ``source_id`` before ``top_k`` is applied,
        so several chunks of one document cannot crowd out distinct sources.
        Default ``False`` preserves the chunk-level contract.

        Raises:
            KnowledgeInputError: Blank/oversized query or invalid ``top_k``.
            KnowledgeRetrievalError: Query embedding failure or missing deps.
            PersistenceError: Database failure from the store.
        """
        owner = effective_owner_user_id(owner_user_id)
        query_text = self._validate_query(query)
        k = self._validate_top_k(top_k)

        vector = self._embed_query(query_text)

        semantic = self._store.search_semantic(
            owner, vector, limit=self._semantic_limit
        )
        keyword = self._store.search_keyword(
            owner, query_text, limit=self._keyword_limit
        )

        fused = fuse_rankings(semantic, keyword, rrf_k=self._rrf_k)
        if dedupe_by_source:
            fused = _dedupe_fused_by_source(fused)
        hits = [
            _candidate_to_hit(entry, rank=i + 1)
            for i, entry in enumerate(fused[:k])
        ]
        return KnowledgeSearchResponse(
            query=query_text,
            hits=hits,
            semantic_count=len(semantic),
            keyword_count=len(keyword),
        )

    # ------------------------------------------------------------------
    # Validation & embedding
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_query(query: Any) -> str:
        if not isinstance(query, str):
            raise KnowledgeInputError(
                f"query must be a string, got {type(query).__name__}"
            )
        stripped = query.strip()
        if not stripped:
            raise KnowledgeInputError("query cannot be empty or whitespace-only")
        if len(stripped) > MAX_QUERY_LENGTH:
            raise KnowledgeInputError(
                f"query exceeds {MAX_QUERY_LENGTH} characters "
                f"({len(stripped)} given)"
            )
        return stripped

    def _validate_top_k(self, top_k: Any) -> int:
        if (
            not isinstance(top_k, int)
            or isinstance(top_k, bool)
            or top_k < 1
            or top_k > self._max_top_k
        ):
            raise KnowledgeInputError(
                f"top_k must be an integer between 1 and {self._max_top_k}"
            )
        return top_k

    def _embed_query(self, query_text: str) -> List[float]:
        """Embed the query with the shared provider.

        No keyword-only fallback: an embedding failure is a retrieval
        failure, surfaced as :class:`KnowledgeRetrievalError`.
        """
        try:
            return self._embedder.embed_text(query_text)
        except EmbeddingError as exc:
            raise KnowledgeRetrievalError(
                f"Query embedding failed: {exc}"
            ) from exc
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeRetrievalError(
                f"Query embedding failed: {exc}"
            ) from exc


__all__ = [
    "DEFAULT_KEYWORD_CANDIDATES",
    "DEFAULT_RRF_K",
    "DEFAULT_SEMANTIC_CANDIDATES",
    "DEFAULT_TOP_K",
    "KnowledgeRetriever",
    "MAX_QUERY_LENGTH",
    "MAX_TOP_K",
    "fuse_rankings",
]
