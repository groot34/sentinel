"""Provider abstraction for evidence collection (Phase 44)."""

from core.providers.base import (
    CollectedEvidence,
    ProviderAuthError,
    ProviderConnection,
    ProviderError,
    ProviderKind,
    ProviderRateLimitError,
    ProviderResource,
    ProviderUnavailableError,
)
from core.providers.github import GitHubProvider
from core.providers.manual import ManualProvider
from core.providers.render import RenderProvider
from core.providers.vercel import VercelProvider

__all__ = [
    "CollectedEvidence",
    "ProviderAuthError",
    "ProviderConnection",
    "ProviderError",
    "ProviderKind",
    "ProviderRateLimitError",
    "ProviderResource",
    "ProviderUnavailableError",
    "GitHubProvider",
    "ManualProvider",
    "RenderProvider",
    "VercelProvider",
]
