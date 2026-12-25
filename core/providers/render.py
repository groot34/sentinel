"""Placeholder provider for Render (Phase 44 - future integration)."""
from typing import List, Optional

from core.providers.base import (
    CollectedBatch,
    CollectedEvidence,
    ProviderConnection,
    ProviderError,
    ProviderKind,
    ProviderResource,
)


class RenderProvider:
    """Placeholder Render provider (not yet implemented)."""

    def __init__(self):
        pass

    def connection_state(self) -> ProviderConnection:
        return ProviderConnection(
            provider=ProviderKind.RENDER,
            connected=False,
            requires_auth=True,
            auth_method="oauth",
            user_scoped=True,
            last_error="Render integration not yet implemented.",
        )

    def resolve_url(self, url: str) -> ProviderResource:
        raise ProviderError("Render integration is not yet implemented.", ProviderKind.RENDER)

    def collect_evidence(
        self,
        resource: ProviderResource,
        ref: Optional[str] = None,
        paths: Optional[List[str]] = None,
    ) -> CollectedBatch:
        raise ProviderError("Render integration is not yet implemented.", ProviderKind.RENDER)
