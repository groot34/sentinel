"""Knowledge domain models for Sentinel RAG (Mission 29.1.1).

Data-only foundation for retrieval-augmented generation: a *source* is one
ingested knowledge artifact (runbook, documentation file, GitHub
issue/PR/doc); *chunks* are its embedded, searchable fragments. These models
describe the records persisted by migration 009 — no embedding generation,
chunking, ingestion or retrieval lives here.

Ownership rules mirror the rest of Sentinel: ``owner_user_id`` is required
and references the ``users`` table. The database additionally enforces via a
composite foreign key that a chunk's owner always equals its source's owner;
these models never relax that invariant.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import Field, field_validator

from core.domain.models import BaseDomainModel

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Source kinds accepted by the knowledge_sources.source_type CHECK
#: constraint (migration 009). Keep in sync with the SQL.
KNOWLEDGE_SOURCE_TYPES = frozenset(
    {"runbook", "doc", "github_issue", "github_pr", "github_doc"}
)

SOURCE_STATUS_ACTIVE = "active"
SOURCE_STATUS_STALE = "stale"
SOURCE_STATUS_DELETED = "deleted"
KNOWLEDGE_SOURCE_STATUSES = frozenset(
    {SOURCE_STATUS_ACTIVE, SOURCE_STATUS_STALE, SOURCE_STATUS_DELETED}
)

#: Embedding dimensionality fixed by migration 009 (BAAI/bge-small-en-v1.5).
EMBEDDING_DIMENSIONS = 384

_MAX_ID_LEN = 128
_MAX_URI_LEN = 2048
_MAX_CONTENT_HASH_LEN = 64
_MAX_METADATA_BYTES = 64 * 1024

_ID_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")
_SHA256_HEX_REGEX = re.compile(r"^[0-9a-f]{64}$")


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_id(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} cannot be empty")
    if len(stripped) > _MAX_ID_LEN or not _ID_REGEX.match(stripped):
        raise ValueError(
            f"Invalid {field_name} format: {value!r}. "
            "Must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$"
        )
    return stripped


def _validate_metadata(value: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("metadata must be a JSON object")
    import json
    import math

    def _check_json_compatible(obj: Any, path: str = "$") -> None:
        if obj is None or isinstance(obj, (str, bool, int)):
            return
        if isinstance(obj, float):
            if not math.isfinite(obj):
                raise ValueError(f"metadata contains non-finite number at {path}")
            return
        if isinstance(obj, list):
            for i, item in enumerate(obj):
                _check_json_compatible(item, f"{path}[{i}]")
            return
        if isinstance(obj, dict):
            for k, item in obj.items():
                if not isinstance(k, str):
                    raise ValueError(f"metadata object keys must be strings at {path}")
                _check_json_compatible(item, f"{path}.{k}")
            return
        raise ValueError(
            f"metadata contains non-JSON value {type(obj).__name__} at {path}"
        )

    _check_json_compatible(value)
    # Strict dumps (no default=str): the pre-validation above already rejects
    # non-JSON types, so any TypeError here indicates a genuine incompatibility.
    encoded = json.dumps(value)
    if len(encoded.encode("utf-8")) > _MAX_METADATA_BYTES:
        raise ValueError("metadata exceeds 64 KiB limit")
    return value


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class KnowledgeSource(BaseDomainModel):
    """One ingested knowledge source owned by a Sentinel user.

    Attributes:
        source_id: Stable identifier (primary key).
        owner_user_id: Owning Sentinel user; references ``users.user_id``.
        source_type: One of :data:`KNOWLEDGE_SOURCE_TYPES`.
        uri: Canonical locator (path, URL or GitHub ref).
        content_hash: SHA-256 hex digest of the normalised content.
        status: One of :data:`KNOWLEDGE_SOURCE_STATUSES`.
        metadata: Free-form JSON context (commit SHA, heading map, ...).
        created_at / updated_at: ISO-8601 timestamps.
    """

    source_id: str
    owner_user_id: str
    source_type: str
    uri: str
    content_hash: str
    status: str = SOURCE_STATUS_ACTIVE
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=_utcnow_iso)
    updated_at: str = Field(default_factory=_utcnow_iso)

    @field_validator("source_id", "owner_user_id")
    @classmethod
    def _check_ids(cls, v: str, info) -> str:
        return _validate_id(v, info.field_name)

    @field_validator("source_type")
    @classmethod
    def _check_source_type(cls, v: str) -> str:
        if v not in KNOWLEDGE_SOURCE_TYPES:
            raise ValueError(
                f"Invalid source_type {v!r}; expected one of {sorted(KNOWLEDGE_SOURCE_TYPES)}"
            )
        return v

    @field_validator("uri")
    @classmethod
    def _check_uri(cls, v: str) -> str:
        if not isinstance(v, str):
            raise ValueError("uri must be a string")
        stripped = v.strip()
        if not stripped:
            raise ValueError("uri cannot be empty")
        if len(stripped) > _MAX_URI_LEN:
            raise ValueError("uri must be at most 2048 characters")
        return stripped

    @field_validator("content_hash")
    @classmethod
    def _check_content_hash(cls, v: str) -> str:
        if not isinstance(v, str):
            raise ValueError("content_hash must be a string")
        stripped = v.strip()
        if not _SHA256_HEX_REGEX.match(stripped):
            raise ValueError("content_hash must be a 64-char lowercase hex SHA-256 digest")
        return stripped

    @field_validator("status")
    @classmethod
    def _check_status(cls, v: str) -> str:
        if v not in KNOWLEDGE_SOURCE_STATUSES:
            raise ValueError(
                f"Invalid status {v!r}; expected one of {sorted(KNOWLEDGE_SOURCE_STATUSES)}"
            )
        return v

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, v):
        return _validate_metadata(v)


class KnowledgeChunk(BaseDomainModel):
    """One embedded chunk of a :class:`KnowledgeSource`.

    ``owner_user_id`` duplicates the source's owner so retrieval can filter
    without a join; the database composite FK guarantees they never diverge.
    ``embedding`` is required: the persisted column is NOT NULL, so a chunk
    without a 384-dimensional finite vector is not a valid record.
    """

    chunk_id: str
    source_id: str
    owner_user_id: str
    seq: int
    content: str
    token_count: int = 0
    embedding: List[float]
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=_utcnow_iso)

    @field_validator("chunk_id", "source_id", "owner_user_id")
    @classmethod
    def _check_ids(cls, v: str, info) -> str:
        return _validate_id(v, info.field_name)

    @field_validator("seq", "token_count")
    @classmethod
    def _check_non_negative(cls, v: int) -> int:
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError("seq and token_count must be non-negative integers")
        return v

    @field_validator("content")
    @classmethod
    def _check_content(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("content cannot be empty")
        return v

    @field_validator("embedding")
    @classmethod
    def _check_embedding(cls, v: List[float]) -> List[float]:
        import math

        if not isinstance(v, list) or len(v) != EMBEDDING_DIMENSIONS:
            raise ValueError(
                f"embedding must be a list of exactly {EMBEDDING_DIMENSIONS} numbers"
            )
        for i, x in enumerate(v):
            if isinstance(x, bool) or not isinstance(x, (int, float)):
                raise ValueError(f"embedding[{i}] must be a number")
            if not math.isfinite(x):
                raise ValueError(f"embedding[{i}] must be finite")
        return [float(x) for x in v]

    @field_validator("metadata")
    @classmethod
    def _check_metadata(cls, v):
        return _validate_metadata(v)


# ---------------------------------------------------------------------------
# Retrieval result models (Mission 29.4.1)
# ---------------------------------------------------------------------------


def _validate_optional_rank(value: Optional[int], field_name: str) -> Optional[int]:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{field_name} must be a positive integer or None")
    return value


def _validate_finite_float(value: Optional[float], field_name: str) -> Optional[float]:
    if value is None:
        return None
    import math

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a finite number or None")
    fv = float(value)
    if not math.isfinite(fv):
        raise ValueError(f"{field_name} must be finite")
    return fv


class KnowledgeSearchHit(BaseDomainModel):
    """One fused retrieval result: a knowledge chunk plus its provenance.

    ``rank`` is the 1-based position in the fused result list;
    ``rrf_score`` is the Reciprocal Rank Fusion score. Per-arm fields are
    ``None`` when the chunk appeared in only one retrieval arm.

    ``semantic_distance`` is pgvector cosine distance (lower = closer);
    ``keyword_score`` is ``ts_rank_cd`` (higher = better). ``content`` is
    untrusted reference text — never incident evidence.
    """

    chunk_id: str
    source_id: str
    owner_user_id: str
    seq: int
    content: str
    token_count: int = 0
    rank: int
    rrf_score: float
    semantic_distance: Optional[float] = None
    semantic_rank: Optional[int] = None
    keyword_rank: Optional[int] = None
    keyword_score: Optional[float] = None
    heading_path: Optional[List[str]] = None
    start_line: Optional[int] = None
    end_line: Optional[int] = None
    source_type: str
    uri: str
    # GitHub provenance projected from source metadata (github_doc only).
    commit_sha: Optional[str] = None
    repo_full_name: Optional[str] = None
    blob_url: Optional[str] = None
    path: Optional[str] = None
    file_sha: Optional[str] = None
    requested_ref: Optional[str] = None
    connection_id: Optional[str] = None

    @field_validator("chunk_id", "source_id", "owner_user_id")
    @classmethod
    def _check_ids(cls, v: str, info) -> str:
        return _validate_id(v, info.field_name)

    @field_validator("seq", "token_count")
    @classmethod
    def _check_non_negative(cls, v: int) -> int:
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError("seq and token_count must be non-negative integers")
        return v

    @field_validator("content")
    @classmethod
    def _check_content(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("content cannot be empty")
        return v

    @field_validator("rank")
    @classmethod
    def _check_rank(cls, v: int) -> int:
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError("rank must be a positive integer")
        return v

    @field_validator("rrf_score")
    @classmethod
    def _check_rrf(cls, v):
        fv = _validate_finite_float(v, "rrf_score")
        if fv is None or fv < 0:
            raise ValueError("rrf_score must be a non-negative finite number")
        return fv

    @field_validator("semantic_distance")
    @classmethod
    def _check_semantic_distance(cls, v):
        fv = _validate_finite_float(v, "semantic_distance")
        if fv is not None and fv < 0:
            raise ValueError("semantic_distance cannot be negative")
        return fv

    @field_validator("keyword_score")
    @classmethod
    def _check_keyword_score(cls, v):
        return _validate_finite_float(v, "keyword_score")

    @field_validator("semantic_rank", "keyword_rank")
    @classmethod
    def _check_arm_ranks(cls, v, info):
        return _validate_optional_rank(v, info.field_name)

    @field_validator("heading_path")
    @classmethod
    def _check_heading_path(cls, v):
        if v is None:
            return None
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ValueError("heading_path must be a list of strings or None")
        return v

    @field_validator("start_line", "end_line")
    @classmethod
    def _check_lines(cls, v, info):
        if v is None:
            return None
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"{info.field_name} must be a non-negative integer or None")
        return v

    @field_validator("source_type")
    @classmethod
    def _check_source_type(cls, v: str) -> str:
        if v not in KNOWLEDGE_SOURCE_TYPES:
            raise ValueError(
                f"Invalid source_type {v!r}; expected one of {sorted(KNOWLEDGE_SOURCE_TYPES)}"
            )
        return v

    @field_validator("uri")
    @classmethod
    def _check_uri(cls, v: str) -> str:
        if not isinstance(v, str):
            raise ValueError("uri must be a string")
        stripped = v.strip()
        if not stripped:
            raise ValueError("uri cannot be empty")
        if len(stripped) > _MAX_URI_LEN:
            raise ValueError("uri must be at most 2048 characters")
        return stripped


class KnowledgeSearchResponse(BaseDomainModel):
    """Result of one hybrid knowledge search.

    ``semantic_count``/``keyword_count`` report how many candidates each arm
    contributed before fusion (useful for observability and eval).
    """

    query: str
    hits: List[KnowledgeSearchHit] = Field(default_factory=list)
    semantic_count: int = 0
    keyword_count: int = 0

    @field_validator("query")
    @classmethod
    def _check_query(cls, v: str) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("query cannot be empty")
        return v

    @field_validator("semantic_count", "keyword_count")
    @classmethod
    def _check_counts(cls, v: int) -> int:
        if not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError("counts must be non-negative integers")
        return v


__all__ = [
    "EMBEDDING_DIMENSIONS",
    "KNOWLEDGE_SOURCE_STATUSES",
    "KNOWLEDGE_SOURCE_TYPES",
    "KnowledgeChunk",
    "KnowledgeSearchHit",
    "KnowledgeSearchResponse",
    "KnowledgeSource",
    "SOURCE_STATUS_ACTIVE",
    "SOURCE_STATUS_DELETED",
    "SOURCE_STATUS_STALE",
]
