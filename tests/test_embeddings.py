"""Unit tests for the local embedding provider foundation (Mission 29.2.1).

All tests are deterministic and offline: a fake embedding backend is injected
via ``model_instance``, so no FastEmbed model is downloaded and no network is
required. The optional real-model smoke test at the bottom is skipped unless
``SENTINEL_EMBEDDING_SMOKE=1`` is set *and* the model is already present in the
local fastembed cache (``local_files_only=True`` guarantees no download).
"""

from __future__ import annotations

import math
import sys
import types

import pytest

from core.domain.knowledge import EMBEDDING_DIMENSIONS
from core.embeddings import (
    BaseEmbeddingProvider,
    EmbeddingConfigurationError,
    EmbeddingProviderError,
    EmbeddingValidationError,
    FastEmbedProvider,
)
from core.embeddings.fastembed_provider import (
    DEFAULT_MODEL_NAME,
    ENV_EMBEDDING_DEVICE,
    ENV_EMBEDDING_MODEL,
)


# ---------------------------------------------------------------------------
# Fake backend
# ---------------------------------------------------------------------------

def _unit_vector(seed: int) -> list[float]:
    """Deterministic 384-dim vector unique per seed (L2-normalised-ish)."""
    vec = [0.0] * EMBEDDING_DIMENSIONS
    vec[seed % EMBEDDING_DIMENSIONS] = 1.0
    vec[(seed * 7 + 1) % EMBEDDING_DIMENSIONS] = 0.5
    return vec


class FakeEmbeddingModel:
    """Stand-in for fastembed.TextEmbedding returning list-of-lists."""

    def __init__(self, vectors=None, error: Exception | None = None):
        self._vectors = vectors
        self._error = error
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self._error is not None:
            raise self._error
        if self._vectors is not None:
            return list(self._vectors)
        # Deterministic per-input vector so ordering is observable.
        return [_unit_vector(abs(hash(t)) % 1000) for t in texts]


def _provider(model=None, **kwargs) -> FastEmbedProvider:
    kwargs.setdefault("model_instance", model if model is not None else FakeEmbeddingModel())
    return FastEmbedProvider(**kwargs)


# ---------------------------------------------------------------------------
# Abstraction contract
# ---------------------------------------------------------------------------

def test_base_provider_is_abstract():
    with pytest.raises(TypeError, match="Can't instantiate abstract class"):
        BaseEmbeddingProvider()  # type: ignore


def test_embed_text_single():
    provider = _provider()
    vec = provider.embed_text("connection pool exhausted")
    assert isinstance(vec, list)
    assert len(vec) == EMBEDDING_DIMENSIONS == 384
    assert all(isinstance(x, float) and math.isfinite(x) for x in vec)


def test_embed_batch_preserves_order():
    model = FakeEmbeddingModel()
    provider = _provider(model)
    texts = ["alpha", "beta", "gamma"]
    vectors = provider.embed(texts)
    assert len(vectors) == 3
    # Fake backend embeds each text deterministically; verify order by
    # comparing against embedding each text individually.
    for i, text in enumerate(texts):
        single = provider.embed_text(text)
        assert vectors[i] == single
    assert model.calls[0] == texts


def test_embed_rejects_bare_string():
    provider = _provider()
    with pytest.raises(EmbeddingValidationError, match="sequence of strings"):
        provider.embed("not a batch")  # type: ignore


@pytest.mark.parametrize("bad", [[], (), None])
def test_embed_rejects_empty_input(bad):
    provider = _provider()
    with pytest.raises(EmbeddingValidationError):
        provider.embed(bad)  # type: ignore


@pytest.mark.parametrize("bad_text", ["", "   ", "\n\t "])
def test_embed_rejects_blank_text(bad_text):
    provider = _provider()
    with pytest.raises(EmbeddingValidationError, match="blank"):
        provider.embed(["ok", bad_text])


def test_embed_rejects_non_string_items():
    provider = _provider()
    with pytest.raises(EmbeddingValidationError, match="must be a string"):
        provider.embed(["ok", 42])  # type: ignore
    with pytest.raises(EmbeddingValidationError, match="must be a string"):
        provider.embed([None])  # type: ignore


def test_embed_rejects_wrong_dimension():
    model = FakeEmbeddingModel(vectors=[[0.0] * 128])
    provider = _provider(model)
    with pytest.raises(EmbeddingValidationError, match="128 dimensions"):
        provider.embed(["text"])


def test_embed_rejects_nan():
    vec = _unit_vector(0)
    vec[3] = float("nan")
    provider = _provider(FakeEmbeddingModel(vectors=[vec]))
    with pytest.raises(EmbeddingValidationError, match="finite"):
        provider.embed(["text"])


def test_embed_rejects_infinity():
    vec = _unit_vector(0)
    vec[5] = float("inf")
    provider = _provider(FakeEmbeddingModel(vectors=[vec]))
    with pytest.raises(EmbeddingValidationError, match="finite"):
        provider.embed(["text"])


def test_embed_rejects_non_numeric_component():
    vec = _unit_vector(0)
    vec[0] = "not-a-number"
    provider = _provider(FakeEmbeddingModel(vectors=[vec]))
    with pytest.raises(EmbeddingValidationError, match="must be a number"):
        provider.embed(["text"])


def test_embed_rejects_vector_count_mismatch():
    # Backend returns fewer vectors than inputs — ordering cannot be trusted.
    model = FakeEmbeddingModel(vectors=[_unit_vector(0)])
    provider = _provider(model)
    with pytest.raises(EmbeddingProviderError, match="batch ordering"):
        provider.embed(["a", "b"])


def test_embed_propagates_backend_error():
    model = FakeEmbeddingModel(error=RuntimeError("onnx session exploded"))
    provider = _provider(model)
    with pytest.raises(EmbeddingProviderError, match="onnx session exploded"):
        provider.embed(["text"])


def test_provider_name_and_dimensions():
    provider = _provider()
    assert provider.provider_name == "fastembed"
    assert provider.dimensions == 384
    assert provider.model_name == DEFAULT_MODEL_NAME


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def test_default_configuration(monkeypatch):
    monkeypatch.delenv(ENV_EMBEDDING_MODEL, raising=False)
    monkeypatch.delenv(ENV_EMBEDDING_DEVICE, raising=False)
    provider = FastEmbedProvider(model_instance=FakeEmbeddingModel())
    assert provider.model_name == "BAAI/bge-small-en-v1.5"
    assert provider.device == "cpu"


def test_env_model_and_device_overrides(monkeypatch):
    monkeypatch.setenv(ENV_EMBEDDING_MODEL, "custom/model")
    monkeypatch.setenv(ENV_EMBEDDING_DEVICE, "CUDA")
    provider = FastEmbedProvider(model_instance=FakeEmbeddingModel())
    assert provider.model_name == "custom/model"
    assert provider.device == "cuda"


def test_explicit_args_override_env(monkeypatch):
    monkeypatch.setenv(ENV_EMBEDDING_MODEL, "env/model")
    monkeypatch.setenv(ENV_EMBEDDING_DEVICE, "cuda")
    provider = FastEmbedProvider(
        model_name="arg/model", device="cpu", model_instance=FakeEmbeddingModel()
    )
    assert provider.model_name == "arg/model"
    assert provider.device == "cpu"


def test_invalid_device_rejected(monkeypatch):
    monkeypatch.setenv(ENV_EMBEDDING_DEVICE, "tpu")
    with pytest.raises(EmbeddingConfigurationError, match="Unsupported embedding device"):
        FastEmbedProvider(model_instance=FakeEmbeddingModel())


def test_wrong_dimensions_rejected_at_construction():
    # 384 is fixed by the knowledge_chunks schema; any other value conflicts.
    with pytest.raises(EmbeddingConfigurationError, match="384"):
        FastEmbedProvider(dimensions=768, model_instance=FakeEmbeddingModel())


def test_empty_model_name_rejected(monkeypatch):
    monkeypatch.setenv(ENV_EMBEDDING_MODEL, "   ")
    with pytest.raises(EmbeddingConfigurationError, match="cannot be empty"):
        FastEmbedProvider(model_instance=FakeEmbeddingModel())


# ---------------------------------------------------------------------------
# Lazy loading / no download during construction or tests
# ---------------------------------------------------------------------------

def test_model_not_loaded_at_construction():
    provider = FastEmbedProvider()
    assert provider._model is None


def test_model_constructed_once_and_reused():
    """First embed builds the backend; subsequent embeds reuse it."""
    built = []

    class _FakeTextEmbedding:
        def __init__(self, **kwargs):
            built.append(kwargs)
            self.embedded = []

        def embed(self, texts):
            self.embedded.append(list(texts))
            return [_unit_vector(i) for i, _ in enumerate(texts)]

    fake_module = types.ModuleType("fastembed")
    fake_module.TextEmbedding = _FakeTextEmbedding  # type: ignore[attr-defined]

    provider = FastEmbedProvider(device="cpu")
    assert provider._model is None

    original = sys.modules.get("fastembed")
    sys.modules["fastembed"] = fake_module
    try:
        provider.embed(["one", "two"])
        provider.embed(["three"])
    finally:
        if original is None:
            sys.modules.pop("fastembed", None)
        else:
            sys.modules["fastembed"] = original

    assert len(built) == 1
    assert built[0]["model_name"] == DEFAULT_MODEL_NAME
    assert built[0]["local_files_only"] is False
    assert built[0]["providers"] == ["CPUExecutionProvider"]
    assert provider._model is not None


def test_construction_kwargs_forwarded_to_backend():
    captured = {}

    class _FakeTextEmbedding:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def embed(self, texts):
            return [_unit_vector(0) for _ in texts]

    fake_module = types.ModuleType("fastembed")
    fake_module.TextEmbedding = _FakeTextEmbedding  # type: ignore[attr-defined]

    provider = FastEmbedProvider(
        model_name="org/model", device="cuda", local_files_only=True, threads=2
    )
    original = sys.modules.get("fastembed")
    sys.modules["fastembed"] = fake_module
    try:
        provider.embed_text("hello")
    finally:
        if original is None:
            sys.modules.pop("fastembed", None)
        else:
            sys.modules["fastembed"] = original

    assert captured["model_name"] == "org/model"
    assert captured["providers"] == ["CUDAExecutionProvider"]
    assert captured["local_files_only"] is True
    assert captured["threads"] == 2


def test_missing_fastembed_package_raises_configuration_error(monkeypatch):
    """Without fastembed installed and no injected model, embed() explains."""
    provider = FastEmbedProvider()
    monkeypatch.setitem(sys.modules, "fastembed", None)  # force ImportError path
    # sys.modules['fastembed'] = None makes 'import fastembed' raise ImportError.
    with pytest.raises(EmbeddingConfigurationError, match="fastembed"):
        provider.embed_text("hello")


def test_model_load_failure_wrapped_as_provider_error(monkeypatch):
    class _Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("cannot allocate onnx session")

    fake_module = types.ModuleType("fastembed")
    fake_module.TextEmbedding = _Boom  # type: ignore[attr-defined]
    provider = FastEmbedProvider()
    original = sys.modules.get("fastembed")
    sys.modules["fastembed"] = fake_module
    try:
        with pytest.raises(EmbeddingProviderError, match="cannot allocate"):
            provider.embed_text("hello")
    finally:
        if original is None:
            sys.modules.pop("fastembed", None)
        else:
            sys.modules["fastembed"] = original


# ---------------------------------------------------------------------------
# Opt-in real-model smoke test (never runs in CI / normal test runs)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(
    not __import__("os").environ.get("SENTINEL_EMBEDDING_SMOKE"),
    reason="set SENTINEL_EMBEDDING_SMOKE=1 to run the real FastEmbed smoke test",
)
def test_real_fastembed_smoke():
    """Embed with the real cached model. local_files_only=True guarantees this
    test can never trigger a model download — it skips when the model files
    are not already in the local fastembed cache."""
    pytest.importorskip("fastembed")
    provider = FastEmbedProvider(local_files_only=True)
    try:
        vectors = provider.embed(["sentinel smoke test", "second document"])
    except EmbeddingProviderError as exc:
        pytest.skip(f"FastEmbed model not available locally: {exc}")
    assert len(vectors) == 2
    for vec in vectors:
        assert len(vec) == EMBEDDING_DIMENSIONS
        assert all(math.isfinite(x) for x in vec)
