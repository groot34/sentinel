"""Tests for the experimental local Hugging Face LLM provider.

All tests are fully offline and mocked: a fake ``pipeline``/tokenizer pair is
injected via constructor seams, so no transformers/torch install, model
download, GPU or network access is required. These tests verify the adapter
contract only — they do NOT verify real model inference quality.
"""

import json

import pytest

from core.llm import HuggingFaceLLMClient, LLMConfigurationError, LLMJSONParseError
from core.llm.factory import _PROVIDER_REGISTRY, get_llm_client, get_llm_provider


class _FakeTokenizer:
    eos_token_id = 0

    def apply_chat_template(self, messages, tokenize=False, add_generation_prompt=True):
        lines = [f"{m['role'].upper()}: {m['content']}" for m in messages]
        lines.append("ASSISTANT:")
        return "\n".join(lines)

    def encode(self, text):
        return text.split()


class _FakePipeline:
    """Returns canned generated text; records call kwargs."""

    def __init__(self, output: str = '{"ok": true}', fail: bool = False):
        self.output = output
        self.fail = fail
        self.calls = []

    def __call__(self, rendered, **kwargs):
        self.calls.append((rendered, kwargs))
        if self.fail:
            raise RuntimeError("boom")
        return [{"generated_text": self.output}]


def _client(output='{"ok": true}', **kwargs):
    pipe = _FakePipeline(output=output)
    kwargs.setdefault("model", "test/local-model")
    client = HuggingFaceLLMClient(
        pipeline_factory=lambda *a, **k: pipe,
        tokenizer_factory=lambda *a, **k: _FakeTokenizer(),
        **kwargs,
    )
    return client, pipe


# -- configuration ---------------------------------------------------------


def test_default_model_and_device(monkeypatch):
    for var in ("SENTINEL_HF_MODEL", "SENTINEL_HF_DEVICE", "SENTINEL_HF_MAX_NEW_TOKENS"):
        monkeypatch.delenv(var, raising=False)
    client = HuggingFaceLLMClient()
    assert client.provider_name == "huggingface"
    assert client.default_model == HuggingFaceLLMClient.DEFAULT_MODEL
    assert client.model == HuggingFaceLLMClient.DEFAULT_MODEL
    assert client.device == "cpu"
    assert client.max_new_tokens == HuggingFaceLLMClient.DEFAULT_MAX_NEW_TOKENS


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("SENTINEL_HF_MODEL", "org/small-model")
    monkeypatch.setenv("SENTINEL_HF_DEVICE", "cuda")
    monkeypatch.setenv("SENTINEL_HF_MAX_NEW_TOKENS", "512")
    client = HuggingFaceLLMClient()
    assert client.model == "org/small-model"
    assert client.device == "cuda"
    assert client.max_new_tokens == 512
    assert client._device_index() == 0


def test_torch_dtype_env(monkeypatch):
    monkeypatch.setenv("SENTINEL_HF_TORCH_DTYPE", "float16")
    client = HuggingFaceLLMClient()
    assert client.torch_dtype == "float16"


def test_missing_transformers_raises_configuration_error(monkeypatch):
    """Without injected factories and without transformers installed, the
    client must fail with a clear install hint — never silently."""
    import builtins

    real_import = builtins.__import__

    def blocked(name, *args, **kwargs):
        if name == "transformers":
            raise ImportError("no transformers")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", blocked)
    client = HuggingFaceLLMClient()
    with pytest.raises(LLMConfigurationError, match="transformers torch"):
        client.generate("hi")


# -- generation contract ----------------------------------------------------


def test_generate_returns_llm_response_with_metrics():
    client, pipe = _client(output="plain answer")
    resp = client.generate("what broke?", system_prompt="sys", temperature=0.0)
    assert resp.content == "plain answer"
    assert resp.model == "test/local-model"
    assert resp.latency_ms >= 0.0
    assert resp.parsed_json is None
    rendered, kwargs = pipe.calls[0]
    assert "SYSTEM: sys" in rendered
    assert "USER: what broke?" in rendered
    assert kwargs["max_new_tokens"] == client.max_new_tokens
    assert kwargs["do_sample"] is False
    assert kwargs["return_full_text"] is False
    usage = client.get_session_token_usage()
    assert usage["llm_calls"] == 1
    assert usage["prompt_tokens"] > 0
    assert usage["completion_tokens"] > 0
    assert usage["total_tokens"] == (
        usage["prompt_tokens"] + usage["completion_tokens"]
    )


def test_max_tokens_override_and_sampling():
    client, pipe = _client()
    client.generate("q", temperature=0.7, max_tokens=64)
    _, kwargs = pipe.calls[0]
    assert kwargs["max_new_tokens"] == 64
    assert kwargs["do_sample"] is True
    assert kwargs["temperature"] == 0.7


def test_generate_structured_parses_json():
    client, _ = _client(output='```json\n{"hypotheses": []}\n```')
    resp = client.generate_structured("q", schema={"type": "object"})
    assert resp.parsed_json == {"hypotheses": []}


def test_generate_structured_extracts_embedded_json():
    client, _ = _client(output='Here is the result: {"a": 1} trailing')
    resp = client.generate_structured("q", schema={"type": "object"})
    assert resp.parsed_json == {"a": 1}


def test_generate_structured_invalid_json_raises():
    client, _ = _client(output="not json at all")
    with pytest.raises(LLMJSONParseError):
        client.generate_structured("q", schema={"type": "object"})


def test_inference_failure_raises_api_error():
    pipe = _FakePipeline(fail=True)
    client = HuggingFaceLLMClient(
        model="test/x",
        pipeline_factory=lambda *a, **k: pipe,
        tokenizer_factory=lambda *a, **k: _FakeTokenizer(),
    )
    with pytest.raises(Exception, match="inference failed"):
        client.generate("q")


def test_session_usage_reset():
    client, _ = _client()
    client.generate("a")
    client.generate("b")
    assert client.get_session_token_usage()["llm_calls"] == 2
    client.reset_session_token_usage()
    assert client.get_session_token_usage() == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "llm_calls": 0,
    }


# -- factory / provider selection -------------------------------------------


def test_factory_registers_hf_aliases(monkeypatch):
    _PROVIDER_REGISTRY.pop("hf", None)
    _PROVIDER_REGISTRY.pop("huggingface", None)
    try:
        client = get_llm_provider(
            "hf", force_new=True, model="test/x",
            pipeline_factory=lambda *a, **k: _FakePipeline(),
            tokenizer_factory=lambda *a, **k: _FakeTokenizer(),
        )
        assert isinstance(client, HuggingFaceLLMClient)
        assert client.provider_name == "huggingface"
        # Case-insensitive alias hits the same singleton.
        again = get_llm_provider("HUGGINGFACE")
        assert again is client
    finally:
        _PROVIDER_REGISTRY.pop("hf", None)
        _PROVIDER_REGISTRY.pop("huggingface", None)


def test_get_llm_client_defaults_to_groq(monkeypatch):
    monkeypatch.delenv("SENTINEL_LLM_PROVIDER", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    client = get_llm_client(force_new=True)
    assert client.provider_name == "groq"


def test_get_llm_client_honours_provider_env(monkeypatch):
    monkeypatch.setenv("SENTINEL_LLM_PROVIDER", "hf")
    monkeypatch.setenv("SENTINEL_HF_MODEL", "test/x")
    _PROVIDER_REGISTRY.pop("hf", None)
    _PROVIDER_REGISTRY.pop("huggingface", None)
    try:
        client = get_llm_client()
        assert isinstance(client, HuggingFaceLLMClient)
        assert client.model == "test/x"
    finally:
        _PROVIDER_REGISTRY.pop("hf", None)
        _PROVIDER_REGISTRY.pop("huggingface", None)


# -- benchmark provenance ----------------------------------------------------


def test_benchmark_provenance_defaults_to_groq(monkeypatch):
    from eval import quality

    monkeypatch.delenv("SENTINEL_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("GROQ_MODEL", raising=False)
    assert quality.benchmark_provider() == "groq"
    assert quality.benchmark_model() == quality.default_model()


def test_benchmark_provenance_hf(monkeypatch):
    from eval import quality

    monkeypatch.setenv("SENTINEL_LLM_PROVIDER", "huggingface")
    monkeypatch.setenv("SENTINEL_HF_MODEL", "org/bench-model")
    assert quality.benchmark_provider() == "huggingface"
    assert quality.benchmark_model() == "org/bench-model"
