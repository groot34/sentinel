"""Manual evidence provider (user pasted logs/metrics/diffs/files)."""
from typing import List, Optional

from core.providers.base import (
    CollectedBatch,
    CollectedEvidence,
    ProviderConnection,
    ProviderError,
    ProviderKind,
    ProviderResource,
)


class ManualProvider:
    """Adapter for manually supplied evidence (no external API)."""

    def __init__(self):
        pass

    def connection_state(self) -> ProviderConnection:
        return ProviderConnection(
            provider=ProviderKind.MANUAL,
            connected=True,
            requires_auth=False,
            auth_method="none",
            user_scoped=False,
            last_error=None,
        )

    def resolve_url(self, url: str) -> ProviderResource:
        """Manual provider does not resolve URLs; raise error."""
        raise ProviderError("Manual provider does not support URL resolution.", ProviderKind.MANUAL)

    def collect_evidence(
        self,
        resource: ProviderResource,
        ref: Optional[str] = None,
        paths: Optional[List[str]] = None,
    ) -> List[CollectedEvidence]:
        """Manual evidence is collected directly by the ingestion bundle."""
        # This provider is a no-op; evidence comes from the frontend form
        # and is converted to a bundle via the existing ingestion endpoint.
        return CollectedBatch(evidence=[])
