"""Placeholder provider for Vercel (Phase 44 - future integration)."""
from typing import List, Optional

from core.providers.base import (
    CollectedBatch,
    CollectedEvidence,
    ProviderConnection,
    ProviderError,
    ProviderKind,
    ProviderResource,
)


class VercelProvider:
    """Placeholder Vercel provider (not yet implemented)."""

    def __init__(self):
        pass

    def connection_state(self) -> ProviderConnection:
        return ProviderConnection(
            provider=ProviderKind.VERCEL,
            connected=False,
            requires_auth=True,
            auth_method="oauth",
            user_scoped=True,
            last_error="Vercel integration not yet implemented.",
        )

    def resolve_url(self, url: str) -> ProviderResource:
        raise ProviderError("Vercel integration is not yet implemented.", ProviderKind.VERCEL)

    def collect_evidence(
        self,
        resource: ProviderResource,
        ref: Optional[str] = None,
        paths: Optional[List[str]] = None,
    ) -> CollectedBatch:
        raise ProviderError("Vercel integration is not yet implemented.", ProviderKind.VERCEL)
