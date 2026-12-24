"""Abstract base interface for Sentinel text-embedding providers.

Deliberately minimal: one batch-oriented ``embed`` method plus a single-text
convenience wrapper. No coupling to persistence, retrieval, agents or API
layers — callers receive plain ``List[List[float]]`` vectors.
"""

from __future__ import annotations

import math
import numbers
from abc import ABC, abstractmethod
from typing import List, Sequence

from core.domain.knowledge import EMBEDDING_DIMENSIONS
from core.embeddings.errors import EmbeddingValidationError


class BaseEmbeddingProvider(ABC):
    """Interface every Sentinel embedding provider must satisfy.

    Contract:

    * ``embed`` accepts a non-empty sequence of non-blank strings and returns
      exactly one vector per input, in the same order.
    * Every returned vector has exactly ``dimensions`` (384) finite numeric
      components — the dimensionality fixed by migration 009.
    * Providers never return ``None`` or partial results; failures raise
      :class:`EmbeddingProviderError` or a subclass.
    """

    @property
    @abstractmethod
    def provider_name(self) -> str:
        """Identifier for the provider (e.g. 'fastembed')."""
        raise NotImplementedError

    @property
    @abstractmethod
    def dimensions(self) -> int:
        """Dimensionality of every vector this provider returns."""
        raise NotImplementedError

    @property
    def model_name(self) -> str:
        """Human-readable model identifier, for logging and telemetry."""
        return ""

    def embed_text(self, text: str) -> List[float]:
        """Embed a single string. Convenience wrapper around :meth:`embed`."""
        return self.embed([text])[0]

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        """Embed a batch of texts, preserving input order.

        Args:
            texts: Non-empty sequence of non-blank strings.

        Returns:
            List of ``dimensions``-length float vectors, one per input.

        Raises:
            EmbeddingValidationError: On empty input, non-string or blank
                entries, wrong vector length, or non-finite components.
        """
        validated = self._validate_inputs(texts)
        raw_vectors = list(self._embed_batch(validated))
        return [self._validate_vector(v, i) for i, v in enumerate(raw_vectors)]

    @abstractmethod
    def _embed_batch(self, texts: List[str]) -> Sequence[Sequence[float]]:
        """Provider-specific batch inference. Called with validated input."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # Validation helpers
    # ------------------------------------------------------------------

    def _validate_inputs(self, texts: Sequence[str]) -> List[str]:
        if isinstance(texts, str):
            raise EmbeddingValidationError(
                "embed() expects a sequence of strings, not a single string; "
                "use embed_text() for single inputs"
            )
        if texts is None:
            raise EmbeddingValidationError("texts cannot be None")
        try:
            items = list(texts)
        except TypeError as exc:
            raise EmbeddingValidationError(
                f"texts must be a sequence of strings: {exc}"
            ) from exc
        if not items:
            raise EmbeddingValidationError("texts cannot be empty")
        for i, item in enumerate(items):
            if not isinstance(item, str):
                raise EmbeddingValidationError(
                    f"texts[{i}] must be a string, got {type(item).__name__}"
                )
            if not item.strip():
                raise EmbeddingValidationError(f"texts[{i}] cannot be blank")
        return items

    def _validate_vector(self, vector: Sequence[float], index: int) -> List[float]:
        if vector is None:
            raise EmbeddingValidationError(f"embedding[{index}] is None")
        values = list(vector)
        if len(values) != self.dimensions:
            raise EmbeddingValidationError(
                f"embedding[{index}] has {len(values)} dimensions; "
                f"expected exactly {self.dimensions}"
            )
        result: List[float] = []
        for j, x in enumerate(values):
            # numbers.Real covers Python int/float and numpy scalar types
            # (np.float32/np.float64) returned by ONNX backends; bool is
            # excluded explicitly since it is a Real subclass.
            if isinstance(x, bool) or not isinstance(x, numbers.Real):
                raise EmbeddingValidationError(
                    f"embedding[{index}][{j}] must be a number, "
                    f"got {type(x).__name__}"
                )
            fx = float(x)
            if not math.isfinite(fx):
                raise EmbeddingValidationError(
                    f"embedding[{index}][{j}] must be finite, got {fx}"
                )
            result.append(fx)
        return result


__all__ = [
    "EMBEDDING_DIMENSIONS",
    "BaseEmbeddingProvider",
]
