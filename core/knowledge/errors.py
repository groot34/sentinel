"""Exception hierarchy for the Sentinel knowledge-ingestion layer.

Kept deliberately small: one base error plus one subclass per failure mode a
caller can realistically act on. All messages are deterministic and safe to
surface — they never echo raw document content or internal exception traces.
"""

from __future__ import annotations


class KnowledgeError(Exception):
    """Base exception for all knowledge-ingestion failures."""
    pass


class KnowledgeInputError(KnowledgeError):
    """Raised when the input is not ``bytes`` or ``str``."""
    pass


class KnowledgeEncodingError(KnowledgeError):
    """Raised when input bytes are not valid UTF-8, or a string cannot be
    encoded as UTF-8 (e.g. it contains unpaired surrogates)."""
    pass


class KnowledgeEmptyDocumentError(KnowledgeError):
    """Raised when the document is empty or whitespace-only."""
    pass


class KnowledgeInvalidCharacterError(KnowledgeError):
    """Raised when the document contains a forbidden control character
    (anything in Unicode category Cc other than tab and line feed)."""
    pass


class KnowledgeDocumentTooLargeError(KnowledgeError):
    """Raised when input bytes or normalised text exceed configured limits."""
    pass


class KnowledgeConfigurationError(KnowledgeError):
    """Raised when ingestion configuration (e.g. limits) is invalid."""
    pass


class KnowledgeChunkLimitExceededError(KnowledgeError):
    """Raised when chunking would exceed the configured chunk-count limit.

    The chunker never silently truncates a document: exceeding
    ``max_chunks_per_document`` is a hard failure so the ingestion service can
    surface it instead of persisting partial knowledge.
    """
    pass


class KnowledgeUriError(KnowledgeError):
    """Raised when a knowledge-source URI fails local-identifier validation.

    URIs are opaque document identifiers, never fetched or opened: absolute
    paths, parent traversal, URL schemes and remote locators are rejected.
    """
    pass


class KnowledgeSourceDeletedError(KnowledgeError):
    """Raised when ingestion targets a source whose status is ``deleted``.

    Deleted sources are never silently resurrected; restoring one requires an
    explicit, deliberate operation that does not exist yet.
    """
    pass


class KnowledgeRetrievalError(KnowledgeError):
    """Raised when hybrid knowledge retrieval cannot complete.

    Covers query-embedding failures and internal inconsistencies. Database
    failures surface as ``PersistenceError`` subclasses from the store, and
    embedding-provider failures are wrapped here rather than silently
    degrading to keyword-only results.
    """
    pass


class KnowledgeIngestionError(KnowledgeError):
    """Raised when the ingestion pipeline fails after input validation.

    Covers embedding-generation failures and internal inconsistencies
    (e.g. an embedding provider returning the wrong vector count). Database
    failures surface as ``core.persistence.repository.PersistenceError``
    subclasses from the store instead.
    """
    pass


class KnowledgeQuotaExceededError(KnowledgeError):
    """Raised when an owner exceeds a knowledge source or chunk quota.

    Raised inside the store's upsert transaction under a per-owner advisory
    lock, so the check and the write are atomic and concurrent writers
    cannot race past the limit. The previous valid source and chunks are
    preserved — the whole transaction rolls back.
    """
    pass
