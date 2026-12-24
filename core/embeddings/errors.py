"""Custom exceptions for the Sentinel embedding provider layer."""

from __future__ import annotations


class EmbeddingError(Exception):
    """Base exception for all Sentinel embedding errors."""
    pass


class EmbeddingConfigurationError(EmbeddingError):
    """Raised when embedding provider configuration is missing or invalid."""
    pass


class EmbeddingValidationError(EmbeddingError):
    """Raised when embedding input or output fails contract validation."""
    pass


class EmbeddingProviderError(EmbeddingError):
    """Raised when the underlying embedding backend fails at inference time."""
    pass
