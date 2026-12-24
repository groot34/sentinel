"""Local document ingestion service for the Sentinel RAG knowledge layer
(Mission 29.3.3).

Orchestrates the already-reviewed pipeline stages — URI validation,
normalisation, heading-aware chunking, local embedding and atomic
persistence — behind one synchronous call::

    result = service.ingest_document(
        owner_user_id=owner_id,
        source_type="runbook",
        uri="runbooks/database-recovery.md",
        content=markdown_bytes,
    )

Synchronous by design: the persistence layer (psycopg) and the embedding
provider (ONNX Runtime) are both synchronous, matching every other service
in this codebase. Callers that need concurrency run the service in a
thread or wrap it in their own executor.

Supported ``source_type`` values are strictly ``'doc'`` and ``'runbook'``
— GitHub-backed source types are deferred to a later milestone. The ``uri``
is an opaque local document identifier: it is validated and stored, never
opened, fetched or resolved against the filesystem.

Knowledge documents are *reference material*, not incident evidence: nothing
here assigns ``EV-*`` identifiers or feeds deterministic verification.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Union

from core.domain.knowledge import (
    KnowledgeChunk,
    KnowledgeSource,
)
from core.domain.user import effective_owner_user_id
from core.embeddings.base import BaseEmbeddingProvider
from core.knowledge.chunker import chunk_document
from core.knowledge.errors import (
    KnowledgeError,
    KnowledgeIngestionError,
    KnowledgeInputError,
    KnowledgeSourceDeletedError,
    KnowledgeUriError,
)
from core.knowledge.limits import (
    DEFAULT_CHUNK_LIMITS,
    DEFAULT_LIMITS,
    ChunkLimits,
    KnowledgeLimits,
)
from core.knowledge.normalise import normalise_document
from core.persistence.knowledge_store import (
    KnowledgeUpsertResult,
    PostgresKnowledgeStore,
)

#: Source types this service accepts. The database CHECK constraint allows
#: GitHub types too, but those ingestion paths do not exist yet.
LOCAL_SOURCE_TYPES = frozenset({"doc", "runbook"})

#: Maximum accepted URI length. Tighter than the domain model's 2048-char
#: column limit on purpose: these are short local identifiers, not URLs.
MAX_URI_LENGTH = 512

#: Default embedding batch size. Batching bounds peak memory for large
#: documents; the provider re-validates every vector regardless.
DEFAULT_EMBED_BATCH_SIZE = 64

_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


@dataclass(frozen=True)
class IngestionResult:
    """Outcome of one :meth:`KnowledgeIngestionService.ingest_document` call.

    Attributes:
        outcome: ``'created'``, ``'updated'`` or ``'unchanged'``.
        source_id: Persisted source ID (existing ID on update/no-op).
        source_status: Stored status after the call (``'stale'`` is preserved
            on an unchanged-hash no-op — see module/store docs).
        chunk_count: Chunks stored for the source after the call.
        content_hash: SHA-256 of the normalised content.
        source_type: Validated source type.
        uri: Canonicalised URI.
    """

    outcome: str
    source_id: str
    source_status: str
    chunk_count: int
    content_hash: str
    source_type: str
    uri: str


def _new_id(prefix: str) -> str:
    """Generate a schema-safe ID (``^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$``)."""
    return f"{prefix}_{uuid.uuid4().hex}"


def canonicalise_uri(uri: Any) -> str:
    """Validate and canonicalise a knowledge-source URI.

    The URI is an opaque local identifier — never a URL to fetch and never a
    filesystem path to open. Rejects empty/whitespace values, NUL bytes,
    URL schemes (including Windows drive letters like ``C:``), absolute
    paths, backslashes, empty/``.``/``..`` path segments, and values over
    :data:`MAX_URI_LENGTH`.

    Returns the stripped URI. Raises :class:`KnowledgeUriError`.
    """
    if not isinstance(uri, str):
        raise KnowledgeUriError(f"uri must be a string, got {type(uri).__name__}")
    stripped = uri.strip()
    if not stripped:
        raise KnowledgeUriError("uri cannot be empty or whitespace-only")
    if len(stripped) > MAX_URI_LENGTH:
        raise KnowledgeUriError(
            f"uri exceeds {MAX_URI_LENGTH} characters "
            f"({len(stripped)} given)"
        )
    if "\x00" in stripped:
        raise KnowledgeUriError("uri cannot contain NUL bytes")
    if _URI_SCHEME.match(stripped):
        raise KnowledgeUriError(
            f"uri must not contain a URL scheme or drive letter: {stripped!r}"
        )
    if stripped.startswith(("/", "\\", "~")):
        raise KnowledgeUriError(f"uri must be a relative identifier: {stripped!r}")
    if "\\" in stripped:
        raise KnowledgeUriError(
            "uri must use '/' separators, not backslashes"
        )
    for segment in stripped.split("/"):
        if segment in ("", ".", ".."):
            raise KnowledgeUriError(
                f"uri contains an invalid path segment {segment!r}: {stripped!r}"
            )
    return stripped


def _ingestion_metadata(
    user_metadata: Optional[Dict[str, Any]],
    normalised,
    chunked,
    embedder: BaseEmbeddingProvider,
) -> Dict[str, Any]:
    """Build the full source-metadata dict shared by all ingestion paths.

    Layout: caller-supplied keys, then a nested ``"ingestion"`` block with
    pipeline provenance (normalised size, chunk count, chunker version,
    embedding provider/model). Deterministic for identical inputs, which is
    what makes the store's metadata-equality check meaningful.
    """
    metadata: Dict[str, Any] = dict(user_metadata or {})
    metadata["ingestion"] = {
        "normalised_chars": normalised.normalised_chars,
        "chunk_count": chunked.chunk_count,
        "chunker_version": (
            chunked.chunks[0].metadata.get("chunker_version")
            if chunked.chunks
            else None
        ),
        "embedding_provider": embedder.provider_name,
        "embedding_model": embedder.model_name,
    }
    return metadata


class KnowledgeIngestionService:
    """Orchestrates normalise → chunk → embed → persist for local documents.

    Args:
        store: Persistence backend (``PostgresKnowledgeStore`` in production,
            any object with the same ``find_source_by_uri``/``upsert_source``
            interface in tests).
        embedder: :class:`BaseEmbeddingProvider` implementation.
        normalise_limits: :class:`KnowledgeLimits` for the normaliser.
        chunk_limits: :class:`ChunkLimits` for the chunker.
        embed_batch_size: Maximum texts per ``embedder.embed`` call.
        source_types: Accepted ``source_type`` values. Defaults to
            :data:`LOCAL_SOURCE_TYPES` (``doc``/``runbook``); the GitHub
            ingestion adapter passes ``github_doc`` through this same
            pipeline.
    """

    def __init__(
        self,
        store: PostgresKnowledgeStore,
        embedder: BaseEmbeddingProvider,
        normalise_limits: KnowledgeLimits = DEFAULT_LIMITS,
        chunk_limits: ChunkLimits = DEFAULT_CHUNK_LIMITS,
        embed_batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
        source_types: Optional[Sequence[str]] = None,
    ) -> None:
        required = ("find_source_by_uri", "upsert_source", "count_chunks")
        if not all(hasattr(store, name) for name in required):
            raise KnowledgeIngestionError(
                "store must provide find_source_by_uri(), upsert_source() "
                "and count_chunks()"
            )
        if not isinstance(embedder, BaseEmbeddingProvider):
            raise KnowledgeIngestionError(
                f"embedder must be a BaseEmbeddingProvider, "
                f"got {type(embedder).__name__}"
            )
        if (
            not isinstance(embed_batch_size, int)
            or isinstance(embed_batch_size, bool)
            or embed_batch_size < 1
        ):
            raise KnowledgeIngestionError(
                "embed_batch_size must be a positive integer"
            )
        accepted = (
            frozenset(source_types) if source_types is not None else LOCAL_SOURCE_TYPES
        )
        if not accepted or not all(
            isinstance(t, str) and t for t in accepted
        ):
            raise KnowledgeIngestionError(
                "source_types must be a non-empty collection of strings"
            )
        self._store = store
        self._embedder = embedder
        self._normalise_limits = normalise_limits
        self._chunk_limits = chunk_limits
        self._embed_batch_size = embed_batch_size
        self._source_types = accepted

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ingest_document(
        self,
        *,
        owner_user_id: Optional[str],
        source_type: str,
        uri: str,
        content: Union[bytes, str],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> IngestionResult:
        """Ingest one local document into the knowledge store.

        Idempotent: identical ``(owner, source_type, uri, content)`` is a
        no-op that never regenerates embeddings. Changed content replaces
        the source's chunks atomically inside the store's transaction.

        Raises:
            KnowledgeInputError: Unsupported ``source_type`` or content type.
            KnowledgeUriError: ``uri`` fails local-identifier validation.
            KnowledgeSourceDeletedError: Existing source is ``deleted``.
            KnowledgeError: Normalisation/chunking failures (propagated).
            KnowledgeIngestionError: Embedding or internal pipeline failure.
            PersistenceError: Database failure (full rollback by the store).
        """
        owner = effective_owner_user_id(owner_user_id)

        if source_type not in self._source_types:
            raise KnowledgeInputError(
                f"Unsupported source_type {source_type!r}; this service "
                f"accepts only {sorted(self._source_types)}"
            )
        canon_uri = canonicalise_uri(uri)

        normalised = normalise_document(content, self._normalise_limits)

        # Cheap pre-check avoids embedding work for the common no-op case.
        # The store re-checks authoritatively inside its transaction, so a
        # concurrent ingestion cannot slip a duplicate write through.
        existing = self._store.find_source_by_uri(owner, source_type, canon_uri)
        if existing is not None:
            if existing.status == "deleted":
                raise KnowledgeSourceDeletedError(
                    f"Knowledge source '{canon_uri}' is deleted; explicit "
                    "restoration is required before re-ingestion"
                )
            if existing.content_hash == normalised.content_hash:
                # 'active' no-op and 'stale' no-op are identical here: an
                # unchanged hash must not silently refresh a stale source.
                return IngestionResult(
                    outcome="unchanged",
                    source_id=existing.source_id,
                    source_status=existing.status,
                    chunk_count=self._store.count_chunks(
                        owner, existing.source_id
                    ),
                    content_hash=normalised.content_hash,
                    source_type=source_type,
                    uri=canon_uri,
                )

        chunked = chunk_document(normalised, self._chunk_limits)
        texts = [c.content for c in chunked.chunks]
        vectors = self._embed_all(texts)
        token_counts = self._count_tokens(texts)

        source = self._build_source(
            owner, source_type, canon_uri, normalised, chunked, metadata
        )
        chunks = self._build_chunks(owner, source, chunked, vectors, token_counts)

        upsert: KnowledgeUpsertResult = self._store.upsert_source(source, chunks)

        # 'unchanged' can still occur here when a concurrent ingestion won
        # the race inside the store transaction; the stored status is then
        # whatever that writer left (active for fresh content).
        source_status = (
            "active"
            if upsert.outcome in ("created", "updated")
            else (existing.status if existing is not None else "active")
        )
        return IngestionResult(
            outcome=upsert.outcome,
            source_id=upsert.source_id,
            source_status=source_status,
            chunk_count=upsert.chunk_count,
            content_hash=normalised.content_hash,
            source_type=source_type,
            uri=canon_uri,
        )

    # ------------------------------------------------------------------
    # Pipeline stages
    # ------------------------------------------------------------------

    def _embed_all(self, texts: List[str]) -> List[List[float]]:
        """Embed all chunk texts in bounded batches."""
        vectors: List[List[float]] = []
        try:
            for i in range(0, len(texts), self._embed_batch_size):
                batch = texts[i : i + self._embed_batch_size]
                vectors.extend(self._embedder.embed(batch))
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeIngestionError(
                f"Embedding generation failed: {exc}"
            ) from exc
        if len(vectors) != len(texts):
            raise KnowledgeIngestionError(
                f"Embedding provider returned {len(vectors)} vectors for "
                f"{len(texts)} chunks"
            )
        return vectors

    def _count_tokens(self, texts: List[str]) -> List[int]:
        """Real tokenizer counts when the provider exposes them, else 0.

        ``token_count = 0`` means *not computed* — never a character-based
        estimate. :class:`FastEmbedProvider` exposes ``token_count`` backed
        by the model's own tokenizer.
        """
        counter = getattr(self._embedder, "token_count", None)
        if counter is None:
            return [0] * len(texts)
        counts: List[int] = []
        try:
            for text in texts:
                value = int(counter(text))
                if value < 0:
                    raise KnowledgeIngestionError(
                        "Embedding provider returned a negative token count"
                    )
                counts.append(value)
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeIngestionError(
                f"Token counting failed: {exc}"
            ) from exc
        return counts

    def _build_source(
        self,
        owner: str,
        source_type: str,
        uri: str,
        normalised,
        chunked,
        metadata: Optional[Dict[str, Any]],
    ) -> KnowledgeSource:
        source_metadata = _ingestion_metadata(
            metadata, normalised, chunked, self._embedder
        )
        try:
            return KnowledgeSource(
                source_id=_new_id("ksrc"),
                owner_user_id=owner,
                source_type=source_type,
                uri=uri,
                content_hash=normalised.content_hash,
                status="active",
                metadata=source_metadata,
            )
        except Exception as exc:
            raise KnowledgeIngestionError(
                f"Failed to build knowledge source: {exc}"
            ) from exc

    def _build_chunks(
        self,
        owner: str,
        source: KnowledgeSource,
        chunked,
        vectors: List[List[float]],
        token_counts: List[int],
    ) -> List[KnowledgeChunk]:
        chunks: List[KnowledgeChunk] = []
        try:
            for text_chunk, vector, token_count in zip(
                chunked.chunks, vectors, token_counts
            ):
                chunks.append(
                    KnowledgeChunk(
                        chunk_id=_new_id("kchk"),
                        source_id=source.source_id,
                        owner_user_id=owner,
                        seq=text_chunk.seq,
                        content=text_chunk.content,
                        token_count=token_count,
                        embedding=vector,
                        metadata=dict(text_chunk.metadata),
                    )
                )
        except Exception as exc:
            raise KnowledgeIngestionError(
                f"Failed to build knowledge chunks: {exc}"
            ) from exc
        return chunks


__all__ = [
    "DEFAULT_EMBED_BATCH_SIZE",
    "IngestionResult",
    "KnowledgeIngestionService",
    "LOCAL_SOURCE_TYPES",
    "MAX_URI_LENGTH",
    "canonicalise_uri",
]
