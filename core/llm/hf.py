"""Optional local Hugging Face inference provider for Sentinel experiments.

Experimental benchmarking path only — Groq remains the default provider.
Selected via ``SENTINEL_LLM_PROVIDER=hf`` (or ``huggingface``); model via
``SENTINEL_HF_MODEL``, device via ``SENTINEL_HF_DEVICE`` (default ``cpu``),
output cap via ``SENTINEL_HF_MAX_NEW_TOKENS`` (default 2048),
weight dtype via ``SENTINEL_HF_TORCH_DTYPE`` (default ``auto``).

Uses ``transformers`` + ``torch`` lazily — neither is a runtime dependency.
Install for local experiments only::

    pip install transformers torch

Small instruct-tuned models are expected (e.g. SmolLM2-1.7B-Instruct,
Qwen2.5-1.5B-Instruct); multi-GB downloads happen on first use via the
Hugging Face hub. Structured output is prompt-enforced: the JSON schema is
appended to the system prompt and the response is parsed with the same
lenient extraction strategy as the Groq client — there is no grammar-
constrained decoding, so malformed output raises ``LLMJSONParseError``
instead of being silently repaired.
"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional

from core.llm.base import BaseLLMProvider
from core.llm.errors import LLMAPIError, LLMConfigurationError, LLMJSONParseError
from core.llm.models import LLMResponse


class HuggingFaceLLMClient(BaseLLMProvider):
    """Local Hugging Face text-generation provider (experimental).

    Satisfies the same ``BaseLLMProvider`` contract as ``GroqLLMClient`` so
    agents can be benchmarked against local models without code changes.
    Inference is single-attempt: local generation has no rate limits, and
    retrying a deterministic CPU/GPU failure adds latency without benefit.
    Token counts are re-tokenisation estimates (no provider usage API), so
    they are directional metrics, not billing-grade numbers.
    """

    DEFAULT_MODEL = "HuggingFaceTB/SmolLM2-1.7B-Instruct"
    DEFAULT_MAX_NEW_TOKENS = 2048

    provider_name: str = "huggingface"
    default_model: str = DEFAULT_MODEL

    def __init__(
        self,
        model: Optional[str] = None,
        device: Optional[str] = None,
        max_new_tokens: Optional[int] = None,
        torch_dtype: Optional[str] = None,
        pipeline_factory: Optional[Any] = None,
        tokenizer_factory: Optional[Any] = None,
    ) -> None:
        self.model = model or os.getenv("SENTINEL_HF_MODEL") or self.DEFAULT_MODEL
        self.device = (device or os.getenv("SENTINEL_HF_DEVICE") or "cpu").strip().lower()
        env_tokens = os.getenv("SENTINEL_HF_MAX_NEW_TOKENS")
        self.max_new_tokens = (
            max_new_tokens
            or (int(env_tokens) if env_tokens and env_tokens.strip().isdigit() else None)
            or self.DEFAULT_MAX_NEW_TOKENS
        )
        # Weight dtype: "auto" follows the checkpoint, "float16"/"bfloat16"
        # halve RAM vs fp32 — important for the 4 GB VRAM / 16 GB RAM target.
        self.torch_dtype = (
            torch_dtype
            or os.getenv("SENTINEL_HF_TORCH_DTYPE")
            or "auto"
        ).strip().lower()
        # Test seams: inject fakes instead of loading transformers.
        self._pipeline_factory = pipeline_factory
        self._tokenizer_factory = tokenizer_factory
        self._pipeline: Any = None
        self._tokenizer: Any = None
        self._last_response: Optional[LLMResponse] = None

        self._session_prompt_tokens = 0
        self._session_completion_tokens = 0
        self._session_total_tokens = 0
        self._session_llm_calls = 0

    # -- configuration ----------------------------------------------------

    def _device_index(self) -> int:
        """Map device name to the integer ``pipeline(device=...)`` expects."""
        if self.device in ("cpu", "-1"):
            return -1
        if self.device in ("cuda", "gpu", "0"):
            return 0
        # Allow explicit integer strings like "1".
        try:
            return int(self.device)
        except ValueError:
            return -1

    @staticmethod
    def _dtype_kwarg() -> str:
        """Return the pipeline kwarg name for weight dtype on this version."""
        try:
            import transformers  # type: ignore

            major = int(str(transformers.__version__).split(".")[0])
            return "dtype" if major >= 5 else "torch_dtype"
        except Exception:
            return "dtype"

    def _load_backends(self) -> None:
        if self._pipeline is not None:
            return
        device_index = self._device_index()
        # transformers v5 renamed the weight-dtype kwarg torch_dtype -> dtype.
        load_kwargs: Dict[str, Any] = {self._dtype_kwarg(): self.torch_dtype}
        try:
            if self._tokenizer_factory is None:
                from transformers import AutoTokenizer, pipeline  # type: ignore

                self._tokenizer = AutoTokenizer.from_pretrained(self.model)
                self._pipeline = pipeline(
                    "text-generation",
                    model=self.model,
                    device=device_index,
                    tokenizer=self._tokenizer,
                    **load_kwargs,
                )
            else:
                # Test seam: factories are plain callables.
                self._tokenizer = self._tokenizer_factory(self.model)
                self._pipeline = self._pipeline_factory(
                    "text-generation",
                    model=self.model,
                    device=device_index,
                    tokenizer=self._tokenizer,
                    **load_kwargs,
                )
        except ImportError:
            raise LLMConfigurationError(
                "Local Hugging Face inference requires optional dependencies. "
                "Install with: pip install transformers torch"
            ) from None
        except LLMConfigurationError:
            raise
        except Exception as e:
            raise LLMAPIError(
                f"Failed to load Hugging Face model '{self.model}': {e}"
            ) from None

    # -- session accounting -------------------------------------------------

    def get_session_token_usage(self) -> Dict[str, int]:
        return {
            "prompt_tokens": self._session_prompt_tokens,
            "completion_tokens": self._session_completion_tokens,
            "total_tokens": self._session_total_tokens,
            "llm_calls": self._session_llm_calls,
        }

    def reset_session_token_usage(self) -> None:
        self._session_prompt_tokens = 0
        self._session_completion_tokens = 0
        self._session_total_tokens = 0
        self._session_llm_calls = 0

    # -- prompt construction ------------------------------------------------

    def _render_prompt(self, prompt: str, system_prompt: Optional[str]) -> str:
        messages: List[Dict[str, str]] = []
        if system_prompt and system_prompt.strip():
            messages.append({"role": "system", "content": system_prompt.strip()})
        messages.append({"role": "user", "content": prompt})

        if self._tokenizer is not None and hasattr(self._tokenizer, "apply_chat_template"):
            try:
                rendered = self._tokenizer.apply_chat_template(
                    messages, tokenize=False, add_generation_prompt=True
                )
                if isinstance(rendered, str) and rendered.strip():
                    return rendered
            except Exception:
                pass
        # Fallback for tokenizers without a chat template.
        parts = []
        for m in messages:
            role = "System" if m["role"] == "system" else "User"
            parts.append(f"{role}: {m['content']}")
        parts.append("Assistant:")
        return "\n\n".join(parts)

    def _count_tokens(self, text: str) -> int:
        if self._tokenizer is None or not hasattr(self._tokenizer, "encode"):
            return 0
        try:
            return len(self._tokenizer.encode(text))
        except Exception:
            return 0

    # -- generation ----------------------------------------------------------

    def generate(
        self,
        prompt: str,
        system_prompt: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        return self._run(prompt, system_prompt, temperature, max_tokens)

    def generate_structured(
        self,
        prompt: str,
        schema: Optional[Dict[str, Any]] = None,
        system_prompt: Optional[str] = None,
        temperature: float = 0.0,
        max_tokens: Optional[int] = None,
    ) -> LLMResponse:
        augmented = system_prompt or "You are an expert production incident investigator."
        if schema:
            augmented += (
                "\n\nYou MUST respond ONLY with valid JSON conforming to this schema:\n"
                + json.dumps(schema)
            )
        else:
            augmented += "\n\nYou MUST respond ONLY with valid JSON."
        response = self._run(prompt, augmented, temperature, max_tokens)
        response.parsed_json = self._extract_json(response.content)
        return response

    def _run(
        self,
        prompt: str,
        system_prompt: Optional[str],
        temperature: float,
        max_tokens: Optional[int],
    ) -> LLMResponse:
        self._load_backends()
        rendered = self._render_prompt(prompt, system_prompt)
        cap = max_tokens if max_tokens is not None else self.max_new_tokens

        start = time.perf_counter()
        try:
            outputs = self._pipeline(
                rendered,
                max_new_tokens=cap,
                do_sample=temperature > 0.0,
                temperature=temperature if temperature > 0.0 else None,
                pad_token_id=(
                    getattr(self._tokenizer, "eos_token_id", None)
                    if self._tokenizer is not None else None
                ),
                return_full_text=False,
            )
        except Exception as e:
            raise LLMAPIError(
                f"Local Hugging Face inference failed for model '{self.model}': {e}"
            ) from None
        latency_ms = round((time.perf_counter() - start) * 1000.0, 2)

        content = ""
        if isinstance(outputs, list) and outputs:
            first = outputs[0]
            if isinstance(first, dict):
                content = str(first.get("generated_text", ""))
        content = content.strip()

        prompt_tokens = self._count_tokens(rendered)
        completion_tokens = self._count_tokens(content)
        self._session_prompt_tokens += prompt_tokens
        self._session_completion_tokens += completion_tokens
        self._session_total_tokens += prompt_tokens + completion_tokens
        self._session_llm_calls += 1

        resp = LLMResponse(
            content=content,
            model=self.model,
            latency_ms=latency_ms,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            finish_reason="stop",
        )
        self._last_response = resp
        return resp

    # -- JSON extraction (mirrors GroqLLMClient._extract_json) ----------------

    @staticmethod
    def _extract_json(raw_text: str) -> Dict[str, Any]:
        text = (raw_text or "").strip()
        if not text:
            raise LLMJSONParseError("Received empty response from local model; cannot parse JSON.")
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*```$", "", text)
            text = text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError as err:
            match = re.search(r"(\{.*\})", text, flags=re.DOTALL)
            if match:
                try:
                    return json.loads(match.group(1))
                except Exception:
                    pass
            raise LLMJSONParseError(
                f"Failed to parse local model response as JSON: {err.msg}. "
                f"Raw excerpt: {text[:200]}"
            )
