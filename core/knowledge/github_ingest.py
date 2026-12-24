"""GitHub documentation ingestion for the Sentinel RAG knowledge layer
(Mission 29.3.4).

Fetches caller-selected documentation files from a connected GitHub
repository through the existing read-only :class:`GitHubClient`, resolves
the requested ref to one immutable commit SHA, then runs each file through
the standard knowledge pipeline (normalise → chunk → embed → persist).

Identity and provenance
-----------------------
Each file becomes one ``github_doc`` knowledge source with the stable URI::

    github/{owner}/{repo}/{path}

The commit SHA is *never* part of the URI — it lives in source metadata
(``commit_sha``, ``requested_ref``, ``connection_id``, ``repo_full_name``,
``blob_url``, ``path``, ``file_sha``) so re-ingesting unchanged content at a
newer commit refreshes provenance without rewriting chunks or embeddings.

Ownership
---------
The repository owner/name come exclusively from the stored
:class:`GitHubConnection` resolved via ``connection_store.get(
connection_id, owner_user_id=...)`` — never from caller input. A missing or
foreign-owned connection is rejected, as is any connection whose status is
not ``connected``. GitHub credentials are deployment-shared
(``SENTINEL_GITHUB_TOKEN``); the connection record is the application-level
ownership boundary, and API rate limits are shared across all users.

Failure semantics
-----------------
Each file is an independent ingestion transaction — the batch is deliberately
*not* atomic. Repository/ref resolution failures abort before any
persistence; file-level problems (missing, binary, oversized, invalid UTF-8,
embedding or database failure) produce a per-file outcome and never affect
other files. Fatal GitHub errors (authentication, permission, rate limit,
unavailable) abort the batch with a raised error — earlier successful files
remain valid. Files absent from the repository are reported, never silently
deleted or marked stale.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from core.domain.user import effective_owner_user_id
from core.embeddings.base import BaseEmbeddingProvider
from core.integrations.github_client import (
    GitHubAuthenticationError,
    GitHubConfigurationError,
    GitHubError,
    GitHubInvalidResponseError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubUnavailableError,
    GitHubValidationError,
)
from core.integrations.repository_store import (
    GitHubConnection,
    IntegrationStore,
    STATUS_CONNECTED,
)
from core.knowledge.chunker import chunk_document
from core.knowledge.errors import (
    KnowledgeError,
    KnowledgeIngestionError,
    KnowledgeInputError,
    KnowledgeSourceDeletedError,
    KnowledgeUriError,
)
from core.knowledge.ingest import (
    KnowledgeIngestionService,
    _ingestion_metadata,
    canonicalise_uri,
)
from core.knowledge.limits import (
    DEFAULT_CHUNK_LIMITS,
    DEFAULT_LIMITS,
    ChunkLimits,
    KnowledgeLimits,
)
from core.knowledge.normalise import normalise_document
from core.persistence.knowledge_store import (
    KnowledgeStoreError,
    PostgresKnowledgeStore,
)


def _is_safe_repo_path(path: Any) -> bool:
    """Return True for a safe repository-relative POSIX path.

    Mirrors ``agents.github_context.is_safe_repo_path`` — duplicated here
    (rather than imported) because ``core`` must not depend on ``agents``.
    The GitHub client re-validates independently as defence in depth.
    """
    if not isinstance(path, str):
        return False
    candidate = path.strip()
    if not candidate or candidate.startswith(("/", "~")) or candidate.endswith("/"):
        return False
    if "\\" in candidate or "\x00" in candidate:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return False
    if any(segment in ("", ".", "..") for segment in candidate.split("/")):
        return False
    return True

#: Maximum number of unique files per ingestion call.
MAX_GITHUB_DOC_FILES = 20

#: Per-file decoded-size cap (matches the client's own limit).
MAX_GITHUB_DOC_FILE_BYTES = 1_048_576

#: Aggregate decoded-content cap across all files in one call.
MAX_GITHUB_DOC_TOTAL_BYTES = 2_097_152

#: Knowledge source type for GitHub documentation.
GITHUB_DOC_SOURCE_TYPE = "github_doc"

# Per-file outcome values.
OUTCOME_INGESTED = "ingested"
OUTCOME_UPDATED = "updated"
OUTCOME_UNCHANGED = "unchanged"
OUTCOME_METADATA_REFRESHED = "metadata_refreshed"
OUTCOME_SKIPPED_BINARY = "skipped_binary"
OUTCOME_SKIPPED_OVERSIZED = "skipped_oversized"
OUTCOME_SKIPPED_MISSING = "skipped_missing"
OUTCOME_SKIPPED_AGGREGATE_LIMIT = "skipped_aggregate_limit"
OUTCOME_FAILED = "failed"

#: GitHub failures that abort the whole batch — they indicate the
#: repository/credential itself is unusable, so continuing would only
#: produce misleading per-file noise.
_FATAL_GITHUB_ERRORS = (
    GitHubConfigurationError,
    GitHubAuthenticationError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubUnavailableError,
)


@dataclass(frozen=True)
class GitHubFileResult:
    """Outcome for one requested repository path."""

    path: str
    outcome: str
    source_id: Optional[str] = None
    content_hash: Optional[str] = None
    detail: Optional[str] = None


@dataclass(frozen=True)
class GitHubIngestionResult:
    """Aggregate outcome of one :meth:`ingest_documents` call.

    The batch is NOT atomic: ``files`` records each path's independent
    outcome. ``commit_sha`` is the single pinned revision every fetch used.
    """

    connection_id: str
    owner: str
    repo: str
    requested_ref: str
    commit_sha: str
    files: Tuple[GitHubFileResult, ...]

    def outcome_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for f in self.files:
            counts[f.outcome] = counts.get(f.outcome, 0) + 1
        return counts


class GitHubDocIngestionService:
    """Ingest selected GitHub documentation files as ``github_doc`` sources.

    Args:
        store: ``PostgresKnowledgeStore`` (or compatible) for persistence.
        embedder: ``BaseEmbeddingProvider`` for chunk embeddings.
        connection_store: ``IntegrationStore`` for owner-scoped connection
            lookup.
        github_client: Configured read-only ``GitHubClient``.
        normalise_limits / chunk_limits: Pipeline limits (defaults apply).
        embed_batch_size: Maximum texts per ``embedder.embed`` call.
    """

    def __init__(
        self,
        store: PostgresKnowledgeStore,
        embedder: BaseEmbeddingProvider,
        connection_store: IntegrationStore,
        github_client: Any,
        normalise_limits: KnowledgeLimits = DEFAULT_LIMITS,
        chunk_limits: ChunkLimits = DEFAULT_CHUNK_LIMITS,
        embed_batch_size: int = 64,
    ) -> None:
        for name, dep in (
            ("store", store),
            ("embedder", embedder),
            ("connection_store", connection_store),
            ("github_client", github_client),
        ):
            if dep is None:
                raise KnowledgeIngestionError(f"{name} is required")
        self._store = store
        self._embedder = embedder
        self._connection_store = connection_store
        self._client = github_client
        self._normalise_limits = normalise_limits
        self._chunk_limits = chunk_limits
        self._embed_batch_size = embed_batch_size
        # Inner service runs the shared pipeline for new/changed content;
        # github_doc is added to its accepted source types.
        self._pipeline = KnowledgeIngestionService(
            store,
            embedder,
            normalise_limits=normalise_limits,
            chunk_limits=chunk_limits,
            embed_batch_size=embed_batch_size,
            source_types=["doc", "runbook", GITHUB_DOC_SOURCE_TYPE],
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def ingest_documents(
        self,
        *,
        owner_user_id: Optional[str],
        connection_id: str,
        paths: Sequence[str],
        ref: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> GitHubIngestionResult:
        """Ingest selected documentation files from a connected repository.

        Raises:
            KnowledgeInputError: Bad ``paths``/``connection_id`` input.
            KnowledgeUriError: Unsafe repository path.
            KnowledgeIngestionError: Connection unusable, ref resolution or
                a fatal GitHub failure.
        """
        owner = effective_owner_user_id(owner_user_id)
        connection = self._resolve_connection(owner, connection_id)
        unique_paths = self._validate_paths(paths)

        if ref is None:
            requested_ref = connection.default_branch
        elif isinstance(ref, str):
            requested_ref = ref.strip() or connection.default_branch
        else:
            raise KnowledgeInputError("ref must be a string when provided")
        commit_sha = self._resolve_commit(connection, requested_ref)

        results = self._ingest_files(
            owner, connection, requested_ref, commit_sha, unique_paths, metadata
        )
        return GitHubIngestionResult(
            connection_id=connection.connection_id,
            owner=connection.owner,
            repo=connection.repo,
            requested_ref=requested_ref,
            commit_sha=commit_sha,
            files=tuple(results),
        )

    # ------------------------------------------------------------------
    # Connection & revision resolution
    # ------------------------------------------------------------------

    def _resolve_connection(
        self, owner: str, connection_id: str
    ) -> GitHubConnection:
        if not isinstance(connection_id, str) or not connection_id.strip():
            raise KnowledgeInputError("connection_id must be a non-empty string")
        try:
            connection = self._connection_store.get(
                connection_id.strip(), owner_user_id=owner
            )
        except KnowledgeError:
            raise
        except Exception as exc:
            raise KnowledgeIngestionError(
                f"Connection lookup failed: {exc}"
            ) from exc
        if connection is None:
            # Foreign-owned and missing connections are indistinguishable.
            raise KnowledgeIngestionError(
                f"GitHub connection '{connection_id}' not found for this user"
            )
        if connection.status != STATUS_CONNECTED:
            raise KnowledgeIngestionError(
                f"GitHub connection '{connection_id}' is not usable "
                f"(status '{connection.status}')"
            )
        return connection

    def _resolve_commit(self, connection: GitHubConnection, ref: str) -> str:
        try:
            commit = self._client.get_commit(
                connection.owner, connection.repo, ref
            )
        except _FATAL_GITHUB_ERRORS as exc:
            raise KnowledgeIngestionError(
                f"GitHub ref resolution failed: {type(exc).__name__}: {exc}"
            ) from exc
        except GitHubError as exc:
            raise KnowledgeIngestionError(
                f"GitHub ref resolution failed: {type(exc).__name__}: {exc}"
            ) from exc
        sha = (commit.sha or "").strip()
        if not sha:
            raise KnowledgeIngestionError(
                "GitHub returned no commit SHA for the requested ref"
            )
        return sha

    # ------------------------------------------------------------------
    # Path validation
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_paths(paths: Sequence[str]) -> List[str]:
        if (
            isinstance(paths, (str, bytes, bytearray))
            or not isinstance(paths, Sequence)
        ):
            raise KnowledgeInputError("paths must be a sequence of strings")
        if not paths:
            raise KnowledgeInputError("paths must not be empty")
        seen = set()
        unique: List[str] = []
        for p in paths:
            if not _is_safe_repo_path(p):
                raise KnowledgeUriError(
                    f"Unsafe repository path: {p!r}"
                )
            candidate = p.strip()
            if candidate not in seen:
                seen.add(candidate)
                unique.append(candidate)
        if len(unique) > MAX_GITHUB_DOC_FILES:
            raise KnowledgeInputError(
                f"Too many files: {len(unique)} unique paths exceeds "
                f"the limit of {MAX_GITHUB_DOC_FILES}"
            )
        return unique

    # ------------------------------------------------------------------
    # Per-file ingestion
    # ------------------------------------------------------------------

    def _ingest_files(
        self,
        owner: str,
        connection: GitHubConnection,
        requested_ref: str,
        commit_sha: str,
        paths: List[str],
        user_metadata: Optional[Dict[str, Any]],
    ) -> List[GitHubFileResult]:
        results: List[GitHubFileResult] = []
        total_bytes = 0
        aggregate_exceeded = False

        for path in paths:
            if aggregate_exceeded:
                results.append(
                    GitHubFileResult(path, OUTCOME_SKIPPED_AGGREGATE_LIMIT)
                )
                continue

            file_content = self._fetch_file(connection, path, commit_sha, results)
            if file_content is None:
                continue  # non-fatal outcome already recorded

            payload = file_content.content.encode("utf-8")
            if len(payload) > MAX_GITHUB_DOC_FILE_BYTES:
                results.append(GitHubFileResult(path, OUTCOME_SKIPPED_OVERSIZED))
                continue
            if total_bytes + len(payload) > MAX_GITHUB_DOC_TOTAL_BYTES:
                aggregate_exceeded = True
                results.append(GitHubFileResult(path, OUTCOME_SKIPPED_AGGREGATE_LIMIT))
                continue
            total_bytes += len(payload)

            try:
                results.append(
                    self._ingest_one_file(
                        owner,
                        connection,
                        requested_ref,
                        commit_sha,
                        path,
                        file_content,
                        payload,
                        user_metadata,
                    )
                )
            except KnowledgeError as exc:
                # Domain errors carry deterministic, safe-to-surface
                # messages (see core.knowledge.errors contract).
                results.append(
                    GitHubFileResult(path, OUTCOME_FAILED, detail=str(exc))
                )
            except KnowledgeStoreError:
                # Persistence errors may embed SQL/driver detail — never
                # surface them through the per-file contract.
                results.append(
                    GitHubFileResult(path, OUTCOME_FAILED,
                                     detail="persistence_error")
                )
        return results

    def _fetch_file(self, connection, path, commit_sha, results):
        """Fetch one file; returns GitHubFileContent or None after recording
        a non-fatal outcome. Fatal GitHub errors raise KnowledgeIngestionError.
        """
        try:
            content = self._client.get_file_contents(
                connection.owner, connection.repo, path, ref=commit_sha
            )
        except GitHubNotFoundError:
            results.append(GitHubFileResult(path, OUTCOME_SKIPPED_MISSING))
            return None
        except GitHubValidationError as exc:
            results.append(
                GitHubFileResult(path, OUTCOME_FAILED, detail=str(exc))
            )
            return None
        except GitHubInvalidResponseError as exc:
            reason = (
                OUTCOME_SKIPPED_OVERSIZED
                if "maximum allowed size" in str(exc)
                else OUTCOME_FAILED
            )
            results.append(GitHubFileResult(path, reason, detail=str(exc)))
            return None
        except _FATAL_GITHUB_ERRORS as exc:
            raise KnowledgeIngestionError(
                f"GitHub fetch failed for '{path}': "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        except GitHubError as exc:
            results.append(
                GitHubFileResult(path, OUTCOME_FAILED, detail=str(exc))
            )
            return None

        if content.is_binary or content.content is None:
            results.append(GitHubFileResult(path, OUTCOME_SKIPPED_BINARY))
            return None
        if content.size > MAX_GITHUB_DOC_FILE_BYTES:
            results.append(GitHubFileResult(path, OUTCOME_SKIPPED_OVERSIZED))
            return None
        return content

    def _ingest_one_file(
        self,
        owner: str,
        connection: GitHubConnection,
        requested_ref: str,
        commit_sha: str,
        path: str,
        file_content,
        payload: bytes,
        user_metadata: Optional[Dict[str, Any]],
    ) -> GitHubFileResult:
        uri = f"github/{connection.owner}/{connection.repo}/{path}"
        provenance = {
            "connection_id": connection.connection_id,
            "repo_full_name": f"{connection.owner}/{connection.repo}",
            "commit_sha": commit_sha,
            "requested_ref": requested_ref,
            "blob_url": (
                f"https://github.com/{connection.owner}/{connection.repo}"
                f"/blob/{commit_sha}/{path}"
            ),
            "path": path,
            "file_sha": file_content.sha,
        }

        try:
            canonical_uri = canonicalise_uri(uri)
            normalised = normalise_document(payload, self._normalise_limits)
            chunked = chunk_document(normalised, self._chunk_limits)
        except KnowledgeError as exc:
            return GitHubFileResult(path, OUTCOME_FAILED, detail=str(exc))

        existing = self._store.find_source_by_uri(
            owner, GITHUB_DOC_SOURCE_TYPE, canonical_uri
        )
        if existing is not None:
            if existing.status == "deleted":
                return GitHubFileResult(
                    path,
                    OUTCOME_FAILED,
                    source_id=existing.source_id,
                    detail="source is deleted",
                )
            if existing.content_hash == normalised.content_hash:
                # Same content: refresh provenance only when it changed.
                # No re-chunking cost beyond what we already did, and no
                # embedding is ever regenerated on this path.
                new_metadata = _ingestion_metadata(
                    {**(user_metadata or {}), **provenance},
                    normalised,
                    chunked,
                    self._embedder,
                )
                try:
                    refresh = self._store.refresh_source_metadata(
                        owner,
                        GITHUB_DOC_SOURCE_TYPE,
                        canonical_uri,
                        new_metadata,
                        expected_content_hash=normalised.content_hash,
                    )
                except KnowledgeSourceDeletedError:
                    return GitHubFileResult(
                        path,
                        OUTCOME_FAILED,
                        source_id=existing.source_id,
                        detail="source is deleted",
                    )
                except KnowledgeStoreError:
                    return GitHubFileResult(
                        path, OUTCOME_FAILED, detail="persistence_error"
                    )
                if refresh in ("conflict", None):
                    # 'conflict': a concurrent writer changed the
                    # content/hash between our pre-check and the refresh.
                    # None: the source vanished (deleted) meanwhile.
                    # Either way fall through to the authoritative pipeline
                    # upsert, which serialises on the unique key and
                    # re-checks everything.
                    pass
                else:
                    outcome = (
                        OUTCOME_METADATA_REFRESHED
                        if refresh == "metadata_refreshed"
                        else OUTCOME_UNCHANGED
                    )
                    return GitHubFileResult(
                        path,
                        outcome,
                        source_id=existing.source_id,
                        content_hash=normalised.content_hash,
                    )

        # New or changed content: delegate to the shared pipeline, which
        # re-checks idempotency authoritatively inside the store transaction.
        try:
            result = self._pipeline.ingest_document(
                owner_user_id=owner,
                source_type=GITHUB_DOC_SOURCE_TYPE,
                uri=canonical_uri,
                content=payload,
                metadata={**(user_metadata or {}), **provenance},
            )
        except (KnowledgeError, KnowledgeStoreError) as exc:
            return GitHubFileResult(path, OUTCOME_FAILED, detail=str(exc))

        outcome = {
            "created": OUTCOME_INGESTED,
            "updated": OUTCOME_UPDATED,
            "unchanged": OUTCOME_UNCHANGED,
            "metadata_refreshed": OUTCOME_METADATA_REFRESHED,
        }.get(result.outcome, OUTCOME_FAILED)
        return GitHubFileResult(
            path,
            outcome,
            source_id=result.source_id,
            content_hash=result.content_hash,
        )


__all__ = [
    "GitHubDocIngestionService",
    "GitHubFileResult",
    "GitHubIngestionResult",
    "GITHUB_DOC_SOURCE_TYPE",
    "MAX_GITHUB_DOC_FILES",
    "MAX_GITHUB_DOC_FILE_BYTES",
    "MAX_GITHUB_DOC_TOTAL_BYTES",
]
