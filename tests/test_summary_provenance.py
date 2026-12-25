"""Mission 37.7 — evaluation summary provider/model provenance.

Fixtures and tmp dirs only; no provider calls, no network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import pytest

import eval.run_sentinel_eval as rse
from eval.quality import default_model
from eval.run_sentinel_eval import write_final_summary


def _record(
    incident_id: str = "inc_x",
    provider: str = "groq",
    model: str = "openai/gpt-oss-120b",
    **extra: Any,
) -> Dict[str, Any]:
    rec = {
        "incident_id": incident_id,
        "baseline_verdict": "CORRECT",
        "sentinel_verdict": "CORRECT",
        "baseline_correct": True,
        "sentinel_correct": True,
        "sentinel_verified": True,
        "sentinel_confirmed_hypotheses": 1,
        "sentinel_fix_proposals": 0,
        "baseline_latency_seconds": 1.0,
        "sentinel_latency_seconds": 1.0,
        "baseline_tokens": 10,
        "sentinel_tokens": 10,
        "baseline_llm_calls": 1,
        "sentinel_llm_calls": 1,
        "sentinel_status": "COMPLETED",
        "sentinel_hypotheses_total": 1,
        "sentinel_hypotheses_rejected": 0,
        "sentinel_hypotheses_inconclusive": 0,
        "notes": "",
        "_orchestrator_result": {"stages": {}},
        "_quality": None,
    }
    if provider is not None:
        rec["_provider"] = provider
    if model is not None:
        rec["_model"] = model
    rec.update(extra)
    return rec


def _summary(records: List[Dict[str, Any]], tmp_path: Path) -> Dict[str, Any]:
    return write_final_summary(
        records,
        benchmark={"run_id": "test"},
        out_path=tmp_path / "final_summary.json",
    )


def test_groq_provenance_reported(tmp_path: Path) -> None:
    s = _summary([_record()], tmp_path)
    assert s["provider"] == "groq"
    assert s["model"] == "openai/gpt-oss-120b"


def test_huggingface_provenance_reported(tmp_path: Path) -> None:
    s = _summary(
        [_record(provider="huggingface", model="Qwen/Qwen2.5-1.5B-Instruct")],
        tmp_path,
    )
    assert s["provider"] == "huggingface"
    assert s["model"] == "Qwen/Qwen2.5-1.5B-Instruct"


def test_mixed_providers_reported_as_mixed(tmp_path: Path) -> None:
    s = _summary(
        [
            _record("inc_a", provider="groq", model="m1"),
            _record("inc_b", provider="huggingface", model="m2"),
        ],
        tmp_path,
    )
    assert s["provider"] == "mixed"
    assert s["model"] == "mixed"


def test_mixed_models_same_provider_reported_as_mixed(tmp_path: Path) -> None:
    s = _summary(
        [
            _record("inc_a", provider="groq", model="model-a"),
            _record("inc_b", provider="groq", model="model-b"),
        ],
        tmp_path,
    )
    assert s["provider"] == "groq"
    assert s["model"] == "mixed"


def test_empty_provenance_is_unavailable_not_fabricated(tmp_path: Path) -> None:
    s = _summary([_record(provider=None, model=None)], tmp_path)
    assert s["provider"] == "unavailable"
    assert s["model"] == "unavailable"


def test_not_found_records_do_not_pollute_provenance(tmp_path: Path) -> None:
    not_found = {
        "incident_id": "inc_missing",
        "sentinel_status": "NOT_FOUND",
        "baseline_verdict": "UNKNOWN", "sentinel_verdict": "FAILURE",
        "baseline_correct": False, "sentinel_correct": False,
        "sentinel_verified": False, "sentinel_confirmed_hypotheses": 0,
        "sentinel_fix_proposals": 0, "baseline_latency_seconds": 0,
        "sentinel_latency_seconds": 0, "baseline_tokens": 0,
        "sentinel_tokens": 0, "baseline_llm_calls": 0,
        "sentinel_llm_calls": 0, "sentinel_hypotheses_total": 0,
        "sentinel_hypotheses_rejected": 0, "sentinel_hypotheses_inconclusive": 0,
        "notes": "not found", "_orchestrator_result": None,
    }
    s = _summary([_record(), not_found], tmp_path)
    assert s["provider"] == "groq"
    assert s["model"] == "openai/gpt-oss-120b"


def test_benchmark_block_still_carries_detailed_provenance(tmp_path: Path) -> None:
    s = _summary(
        [_record(provider="huggingface", model="Qwen/X")], tmp_path
    )
    # benchmark was injected; top-level fields describe records.
    assert s["benchmark"]["run_id"] == "test"
    assert s["provider"] == "huggingface"


# ---------------------------------------------------------------------------
# Rescore preserves cached provenance
# ---------------------------------------------------------------------------

def _seed_cache(results_dir: Path, incident_id: str, **fields: Any) -> None:
    d = results_dir / incident_id
    d.mkdir(parents=True, exist_ok=True)
    rec = {
        "incident_id": incident_id,
        "sentinel_status": "COMPLETED",
        "sentinel_verdict": "CORRECT",
        "sentinel_latency_seconds": 1.0,
        "_orchestrator_result": {"stages": {}, "pipeline_status": "COMPLETED"},
    }
    rec.update(fields)
    (d / "sentinel_final.json").write_text(json.dumps(rec), encoding="utf-8")


def test_rescore_preserves_historical_provider_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "results"
    _seed_cache(
        results, "inc_01_n_plus_one_query",
        _provider="huggingface", _model="Qwen/Qwen2.5-0.5B-Instruct",
    )
    monkeypatch.setattr(rse, "SENTINEL_RESULTS_DIR", results)
    monkeypatch.setattr(rse, "COMPARISON_CSV", tmp_path / "cmp.csv")
    monkeypatch.setattr(rse, "SUMMARY_JSON", tmp_path / "sum.json")
    monkeypatch.setenv("SENTINEL_LLM_PROVIDER", "groq")

    summary = rse.rescore_cached(incident="inc_01_n_plus_one_query")

    assert summary is not None
    # Top-level provenance follows the cached record, not ambient env.
    assert summary["provider"] == "huggingface"
    assert summary["model"] == "Qwen/Qwen2.5-0.5B-Instruct"
    assert summary["benchmark"]["provider"] == "huggingface"
    assert summary["benchmark"]["model"] == "Qwen/Qwen2.5-0.5B-Instruct"


def test_rescore_does_not_fabricate_prompt_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "results"
    _seed_cache(results, "inc_01_n_plus_one_query", _provider="groq")
    monkeypatch.setattr(rse, "SENTINEL_RESULTS_DIR", results)
    monkeypatch.setattr(rse, "COMPARISON_CSV", tmp_path / "cmp.csv")
    monkeypatch.setattr(rse, "SUMMARY_JSON", tmp_path / "sum.json")

    summary = rse.rescore_cached(incident="inc_01_n_plus_one_query")

    assert summary is not None
    assert summary["benchmark"]["prompt_fingerprint"] is None
    assert summary["benchmark"]["prompt_fingerprint_source"] == "unavailable"
    # The rescored record must not gain a fingerprint it never had.
    rec = json.loads(
        (results / "inc_01_n_plus_one_query" / "sentinel_final.json")
        .read_text(encoding="utf-8")
    )
    assert "_prompt_fingerprint" not in rec


def test_rescore_missing_provenance_defaults_to_groq_honestly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records predating provider tracking are implicitly Groq (M33 rule);
    the summary reports that derived value, not 'unavailable'."""
    results = tmp_path / "results"
    _seed_cache(results, "inc_01_n_plus_one_query")  # no _provider/_model
    monkeypatch.setattr(rse, "SENTINEL_RESULTS_DIR", results)
    monkeypatch.setattr(rse, "COMPARISON_CSV", tmp_path / "cmp.csv")
    monkeypatch.setattr(rse, "SUMMARY_JSON", tmp_path / "sum.json")

    summary = rse.rescore_cached(incident="inc_01_n_plus_one_query")

    assert summary is not None
    assert summary["provider"] == "groq"
    assert summary["model"] == default_model()
