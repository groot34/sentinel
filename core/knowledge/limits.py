"""Resource limits for knowledge-document normalisation.

Deliberately tiny: two numeric bounds with fail-fast validation. No
environment-variable wiring here — env configuration belongs to the later
ingestion-service milestone, which will resolve ``KnowledgeLimits`` from the
environment and pass it explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass

from core.knowledge.errors import KnowledgeConfigurationError

#: 1 MiB — matches the GitHub client's DEFAULT_MAX_FILE_BYTES so local docs
#: and fetched repository files share one sane ceiling.
DEFAULT_MAX_INPUT_BYTES = 1_048_576

#: ~800k characters of normalised text. Comfortably below the point where a
#: single document could exhaust memory or produce an unbounded chunk count,
#: while allowing large runbooks and documentation files.
DEFAULT_MAX_NORMALISED_CHARS = 800_000


@dataclass(frozen=True)
class KnowledgeLimits:
    """Validated bounds applied during document normalisation.

    ``max_input_bytes`` is checked against the raw byte length *before*
    decoding (for ``str`` input, against its UTF-8 encoded length).
    ``max_normalised_chars`` is checked against the final normalised text.
    """

    max_input_bytes: int = DEFAULT_MAX_INPUT_BYTES
    max_normalised_chars: int = DEFAULT_MAX_NORMALISED_CHARS

    def __post_init__(self) -> None:
        for name in ("max_input_bytes", "max_normalised_chars"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise KnowledgeConfigurationError(
                    f"{name} must be an integer, got {type(value).__name__}"
                )
            if value < 1:
                raise KnowledgeConfigurationError(
                    f"{name} must be a positive integer, got {value}"
                )


#: Process-wide default limits. Frozen, so sharing is safe.
DEFAULT_LIMITS = KnowledgeLimits()


# ---------------------------------------------------------------------------
# Chunking limits (Mission 29.3.2)
# ---------------------------------------------------------------------------

#: ~1200 characters ≈ 300 tokens — comfortably inside the embedding model's
#: 512-token context window while keeping chunks large enough to carry
#: meaningful section context.
DEFAULT_MAX_CHUNK_CHARS = 1200

#: Hard ceiling on chunks per document. Bounds embedding calls and
#: transaction size; oversized documents must be split at ingestion time
#: rather than silently truncated.
DEFAULT_MAX_CHUNKS_PER_DOCUMENT = 200


@dataclass(frozen=True)
class ChunkLimits:
    """Validated bounds for the chunking engine.

    ``max_chunk_chars`` caps the length of every emitted chunk's ``content``
    (measured in characters of the normalised text). ``max_chunks_per_document``
    caps the total chunk count; exceeding it raises
    :class:`KnowledgeChunkLimitExceededError` — documents are never truncated.
    """

    max_chunk_chars: int = DEFAULT_MAX_CHUNK_CHARS
    max_chunks_per_document: int = DEFAULT_MAX_CHUNKS_PER_DOCUMENT

    def __post_init__(self) -> None:
        for name in ("max_chunk_chars", "max_chunks_per_document"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise KnowledgeConfigurationError(
                    f"{name} must be an integer, got {type(value).__name__}"
                )
            if value < 1:
                raise KnowledgeConfigurationError(
                    f"{name} must be a positive integer, got {value}"
                )


#: Process-wide default chunking limits. Frozen, so sharing is safe.
DEFAULT_CHUNK_LIMITS = ChunkLimits()

# ---------------------------------------------------------------------------
# Per-owner quotas (Mission 29.6.2)
# ---------------------------------------------------------------------------

#: Maximum non-deleted knowledge sources per owner. Enforced inside the
#: store's upsert transaction under a per-owner advisory lock.
MAX_SOURCES_PER_OWNER = 200

#: Maximum total stored chunks per owner, across all sources. Replacement
#: chunks are accounted post-delete inside the same transaction, so a
#: refresh never double-counts outgoing chunks.
MAX_CHUNKS_PER_OWNER = 40_000


__all__ = [
    "DEFAULT_CHUNK_LIMITS",
    "DEFAULT_LIMITS",
    "DEFAULT_MAX_CHUNK_CHARS",
    "DEFAULT_MAX_CHUNKS_PER_DOCUMENT",
    "DEFAULT_MAX_INPUT_BYTES",
    "DEFAULT_MAX_NORMALISED_CHARS",
    "ChunkLimits",
    "KnowledgeLimits",
    "MAX_CHUNKS_PER_OWNER",
    "MAX_SOURCES_PER_OWNER",
]
