"""Local FastEmbed embedding provider (Mission 29.2.1).

Wraps ``fastembed.TextEmbedding`` for ``BAAI/bge-small-en-v1.5`` — a 384-dimensional
English embedding model that runs fully on CPU via ONNX Runtime. No API keys,
no network calls at inference time once the model is cached, and no GPU
required (the developer GPU has only 4 GB VRAM).

Lifecycle:

* Construction is cheap and side-effect free: the ONNX model is *not* loaded
  and nothing is downloaded until the first :meth:`embed` call.
* The underlying ``TextEmbedding`` instance is created once and reused for the
  lifetime of the provider (no duplicate model loads).
* Model files are downloaded from the Hugging Face hub on first use and cached
  under the fastembed cache directory (``FASTEMBED_CACHE_PATH`` env var or the
  system temp dir). Pass ``local_files_only=True`` to forbid downloads.
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional, Sequence

from core.domain.knowledge import EMBEDDING_DIMENSIONS
from core.embeddings.base import BaseEmbeddingProvider
from core.embeddings.errors import (
    EmbeddingConfigurationError,
    EmbeddingProviderError,
    EmbeddingValidationError,
)

#: Model fixed by migration 009 (``public.vector(384)`` columns).
DEFAULT_MODEL_NAME = "BAAI/bge-small-en-v1.5"

ENV_EMBEDDING_MODEL = "SENTINEL_EMBEDDING_MODEL"
ENV_EMBEDDING_DEVICE = "SENTINEL_EMBEDDING_DEVICE"

#: onnxruntime execution-provider names keyed by the user-facing device token.
_DEVICE_PROVIDERS: Dict[str, str] = {
    "cpu": "CPUExecutionProvider",
    "cuda": "CUDAExecutionProvider",
    "gpu": "CUDAExecutionProvider",
    "dml": "DmlExecutionProvider",
    "coreml": "CoreMLExecutionProvider",
    "auto": "auto",
}


class FastEmbedProvider(BaseEmbeddingProvider):
    """Embedding provider backed by a locally cached FastEmbed ONNX model.

    Args:
        model_name: FastEmbed model identifier. Defaults to
            ``SENTINEL_EMBEDDING_MODEL`` or :data:`DEFAULT_MODEL_NAME`.
            Any override must still produce exactly 384-dimensional vectors —
            output validation enforces this on every call.
        device: Execution device token (``cpu`` default, ``cuda``, ``gpu``,
            ``dml``, ``coreml``, ``auto``). Defaults to
            ``SENTINEL_EMBEDDING_DEVICE`` or ``cpu``.
        dimensions: Must equal :data:`EMBEDDING_DIMENSIONS` (384); anything
            else is rejected at construction because it conflicts with the
            database schema.
        local_files_only: When True, never download model files — fail if the
            model is not already cached. Defaults to False (first use may
            download).
        threads: ONNX Runtime intra-op thread count; None uses the backend
            default.
        model_instance: Optional pre-built ``fastembed.TextEmbedding`` (or
            compatible object) injected for tests; skips lazy construction.
    """

    def __init__(
        self,
        model_name: Optional[str] = None,
        device: Optional[str] = None,
        dimensions: int = EMBEDDING_DIMENSIONS,
        local_files_only: bool = False,
        threads: Optional[int] = None,
        model_instance: Optional[Any] = None,
    ) -> None:
        if dimensions != EMBEDDING_DIMENSIONS:
            raise EmbeddingConfigurationError(
                f"Embedding dimensions must be {EMBEDDING_DIMENSIONS} to match "
                f"the knowledge_chunks schema; got {dimensions}"
            )

        self._model_name = (
            model_name
            or os.getenv(ENV_EMBEDDING_MODEL)
            or DEFAULT_MODEL_NAME
        ).strip()
        if not self._model_name:
            raise EmbeddingConfigurationError(
                f"{ENV_EMBEDDING_MODEL} cannot be empty"
            )

        device_token = (
            device or os.getenv(ENV_EMBEDDING_DEVICE) or "cpu"
        ).strip().lower()
        if device_token not in _DEVICE_PROVIDERS:
            raise EmbeddingConfigurationError(
                f"Unsupported embedding device {device_token!r}; "
                f"expected one of {sorted(_DEVICE_PROVIDERS)}"
            )
        self._device = device_token
        self._local_files_only = bool(local_files_only)
        self._threads = threads

        self._model: Optional[Any] = model_instance
        self._model_lock = threading.Lock()

    # ------------------------------------------------------------------
    # BaseEmbeddingProvider interface
    # ------------------------------------------------------------------

    @property
    def provider_name(self) -> str:
        return "fastembed"

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    @property
    def model_name(self) -> str:
        return self._model_name

    @property
    def device(self) -> str:
        return self._device

    def token_count(self, text: str) -> int:
        """Count tokens with the model's own tokenizer (Mission 29.3.3).

        Uses ``fastembed.TextEmbedding.token_count`` — a real tokenizer count,
        never a character estimate. Loads the model lazily like ``embed``.
        """
        if not isinstance(text, str) or not text.strip():
            raise EmbeddingValidationError("token_count() requires non-blank text")
        model = self._get_model()
        counter = getattr(model, "token_count", None)
        if counter is None:
            raise EmbeddingProviderError(
                f"Model {self._model_name!r} does not expose token_count()"
            )
        try:
            return int(counter(text))
        except Exception as exc:
            raise EmbeddingProviderError(
                f"Token counting failed for model {self._model_name!r}: {exc}"
            ) from exc

    def _embed_batch(self, texts: List[str]) -> Sequence[Sequence[float]]:
        model = self._get_model()
        try:
            vectors = list(model.embed(texts))
        except Exception as exc:
            raise EmbeddingProviderError(
                f"FastEmbed inference failed for model {self._model_name!r}: {exc}"
            ) from exc
        if len(vectors) != len(texts):
            raise EmbeddingProviderError(
                f"FastEmbed returned {len(vectors)} vectors for "
                f"{len(texts)} inputs; batch ordering cannot be guaranteed"
            )
        return vectors

    # ------------------------------------------------------------------
    # Lazy model loading
    # ------------------------------------------------------------------

    def _get_model(self) -> Any:
        """Return the cached TextEmbedding, constructing it on first use.

        Importing ``fastembed`` and instantiating ``TextEmbedding`` happens
        here — never at module import or provider construction — so importing
        Sentinel modules and running tests never triggers a model download.
        """
        if self._model is not None:
            return self._model
        with self._model_lock:
            if self._model is not None:
                return self._model
            self._model = self._construct_model()
            return self._model

    def _construct_model(self) -> Any:
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise EmbeddingConfigurationError(
                "The 'fastembed' package is not installed. "
                "Install the runtime dependencies (requirements-runtime.txt)."
            ) from exc

        kwargs: Dict[str, Any] = {
            "model_name": self._model_name,
            "local_files_only": self._local_files_only,
        }
        if self._threads is not None:
            kwargs["threads"] = self._threads

        provider = _DEVICE_PROVIDERS[self._device]
        if provider != "auto":
            # Pin the ONNX Runtime execution provider explicitly so the CPU
            # default never silently lands on a GPU (or vice versa).
            kwargs["providers"] = [provider]

        try:
            return TextEmbedding(**kwargs)
        except Exception as exc:
            raise EmbeddingProviderError(
                f"Failed to load FastEmbed model {self._model_name!r} "
                f"(device={self._device}, "
                f"local_files_only={self._local_files_only}): {exc}"
            ) from exc


__all__ = [
    "DEFAULT_MODEL_NAME",
    "ENV_EMBEDDING_DEVICE",
    "ENV_EMBEDDING_MODEL",
    "FastEmbedProvider",
]
