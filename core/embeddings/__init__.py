"""Embedding provider abstraction for Sentinel RAG (Mission 29.2.1).

Local, private text embeddings for the knowledge store. Currently one
concrete provider: :class:`FastEmbedProvider` (BAAI/bge-small-en-v1.5, 384
dimensions, CPU by default). The abstraction stays deliberately small —
batch ``embed`` in, validated 384-dim float vectors out.
"""

from __future__ import annotations

from core.embeddings.base import BaseEmbeddingProvider
from core.embeddings.errors import (
    EmbeddingConfigurationError,
    EmbeddingError,
    EmbeddingProviderError,
    EmbeddingValidationError,
)
from core.embeddings.fastembed_provider import FastEmbedProvider

__all__ = [
    "BaseEmbeddingProvider",
    "EmbeddingConfigurationError",
    "EmbeddingError",
    "EmbeddingProviderError",
    "EmbeddingValidationError",
    "FastEmbedProvider",
]
