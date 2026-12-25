"""Provider abstraction for evidence collection (Phase 44).

Defines a uniform contract for integrations (GitHub, Vercel, Render, manual)
so the UI and pipeline can treat evidence sources interchangeably.
"""
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from enum import Enum


class ProviderKind(str, Enum):
    """Distinct provider types."""

    GITHUB = "github"
    GITLAB = "gitlab"
    VERCEL = "vercel"
    RENDER = "render"
    MANUAL = "manual"


@dataclass(frozen=True)
class ProviderConnection:
    """Metadata about a provider connection state."""

    provider: ProviderKind
    connected: bool
    requires_auth: bool
    auth_method: Optional[str]  # e.g., "oauth", "token", "none"
    user_scoped: bool
    last_error: Optional[str]


@dataclass(frozen=True)
class ProviderResource:
    """A selectable resource from a provider (repo, project, service)."""

    provider: ProviderKind
    resource_id: str  # internal selector
    display_name: str
    metadata: Dict[str, Any]  # branch, deployment, time range, etc.


@dataclass(frozen=True)
class CollectedEvidence:
    """Raw evidence item with provenance."""

    evidence_type: str  # "log", "metric", "code", "diff"
    source_path: str  # bundle-relative path (e.g., logs/application.log)
    content: str
    provenance: Dict[str, Any]  # provider, resource, timestamp, etc.


@dataclass(frozen=True)
class CollectedBatch:
    """Result of one provider collection run.

    ``commit_sha``/``resolved_ref`` carry the immutable revision the evidence
    was read at (None for providers without revisions). ``warnings`` lists
    partial-collection problems — skipped files, collisions, truncation —
    that did not fail the whole collection.
    """

    evidence: List[CollectedEvidence]
    commit_sha: Optional[str] = None
    resolved_ref: Optional[str] = None
    warnings: tuple = ()


class ProviderError(Exception):
    """Base class for provider-specific errors."""

    def __init__(self, message: str, kind: ProviderKind, recoverable: bool = True):
        super().__init__(message)
        self.kind = kind
        self.recoverable = recoverable


class ProviderAuthError(ProviderError):
    """Authentication or permission failure."""

    def __init__(self, message: str, kind: ProviderKind):
        super().__init__(message, kind, recoverable=False)


class ProviderRateLimitError(ProviderError):
    """Rate limit exceeded."""

    def __init__(self, message: str, kind: ProviderKind, retry_after: Optional[int] = None):
        super().__init__(message, kind, recoverable=True)
        self.retry_after = retry_after


class ProviderUnavailableError(ProviderError):
    """Provider temporarily unavailable."""

    def __init__(self, message: str, kind: ProviderKind):
        super().__init__(message, kind, recoverable=True)
