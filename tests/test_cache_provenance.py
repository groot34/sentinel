"""Mission 37.6 — provider/model/pipeline-fingerprint stage-cache safety and
prompt/git provenance. All tests use tmp_path fixtures; no LLM, no network,
no writes to real benchmark artefacts.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import agents.orchestrator as orch
from agents.hypothesis_engine import hypothesis_prompt_fingerprint
from agents.orchestrator import _load_cache, _save_cache
from eval.quality import build_benchmark, git_state
from eval.run_sentinel_eval import REPO_ROOT, run_single_incident
import eval.run_sentinel_eval as runner

INCIDENT_ID = "inc_77_cache_test"


def _output() -> dict:
    return {"incident_id": INCIDENT_ID, "evidence": [{"evidence_id": "EV-LOG-001"}]}


def _write_legacy(path: Path) -> None:
    """Pre-37.6 flat stage-output file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_output()), encoding="utf-8")


def _envelope(path: Path, prov: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "_cache_version": 1,
        "_provenance": prov,
        "output": _output(),
    }), encoding="utf-8")


def _current_prov() -> dict:
    return orch._cache_provenance()


# ---------------------------------------------------------------------------
# Cache envelope round-trip and compatibility
# ---------------------------------------------------------------------------

def test_cache_roundtrip_same_environment(tmp_path: Path) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    _save_cache(p, _output())
    assert _load_cache(p, INCIDENT_ID) == _output()


def test_saved_envelope_contains_provenance(tmp_path: Path) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    _save_cache(p, _output())
    env = json.loads(p.read_text())
    assert env["_cache_version"] == 1
    prov = env["_provenance"]
    assert prov["provider"] and prov["model"] and prov["pipeline_fingerprint"]
    assert env["output"]["incident_id"] == INCIDENT_ID


def test_different_provider_rejected(tmp_path: Path) -> None:
    prov = _current_prov()
    prov["provider"] = "huggingface" if prov["provider"] != "huggingface" else "groq"
    p = tmp_path / INCIDENT_ID / "logs.json"
    _envelope(p, prov)
    assert _load_cache(p, INCIDENT_ID) is None


def test_different_model_rejected(tmp_path: Path) -> None:
    prov = _current_prov()
    prov["model"] = "some/other-model"
    p = tmp_path / INCIDENT_ID / "logs.json"
    _envelope(p, prov)
    assert _load_cache(p, INCIDENT_ID) is None


def test_different_pipeline_fingerprint_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    _save_cache(p, _output())
    original = orch._cache_provenance
    # Simulate pipeline source change: fingerprint no longer matches.
    monkeypatch.setattr(
        orch, "_cache_provenance",
        lambda: {**original(), "pipeline_fingerprint": "deadbeefdeadbeef"},
    )
    assert _load_cache(p, INCIDENT_ID) is None


def test_legacy_flat_cache_rejected(tmp_path: Path) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    _write_legacy(p)
    assert _load_cache(p, INCIDENT_ID) is None


def test_missing_provenance_rejected(tmp_path: Path) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "_cache_version": 1,
        "output": _output(),
    }), encoding="utf-8")
    assert _load_cache(p, INCIDENT_ID) is None


def test_incomplete_provenance_rejected(tmp_path: Path) -> None:
    prov = _current_prov()
    del prov["model"]
    p = tmp_path / INCIDENT_ID / "logs.json"
    _envelope(p, prov)
    assert _load_cache(p, INCIDENT_ID) is None


def test_malformed_cache_rejected(tmp_path: Path) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json", encoding="utf-8")
    assert _load_cache(p, INCIDENT_ID) is None


def test_wrong_incident_rejected(tmp_path: Path) -> None:
    p = tmp_path / INCIDENT_ID / "logs.json"
    _save_cache(p, {"incident_id": "inc_other", "evidence": []})
    assert _load_cache(p, INCIDENT_ID) is None


def test_missing_file_returns_none(tmp_path: Path) -> None:
    assert _load_cache(tmp_path / "nope.json", INCIDENT_ID) is None


# ---------------------------------------------------------------------------
# Prompt fingerprint
# ---------------------------------------------------------------------------

def test_prompt_fingerprint_stable_and_hex() -> None:
    fp1 = hypothesis_prompt_fingerprint()
    fp2 = hypothesis_prompt_fingerprint()
    assert fp1 == fp2
    assert len(fp1) == 16
    int(fp1, 16)  # hex


def test_prompt_fingerprint_changes_with_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agents.hypothesis_engine as he
    before = hypothesis_prompt_fingerprint()
    monkeypatch.setattr(
        he, "_HYPOTHESIS_RULES", he._HYPOTHESIS_RULES + ("9. Extra rule.",)
    )
    assert hypothesis_prompt_fingerprint() != before


# ---------------------------------------------------------------------------
# Git / benchmark provenance
# ---------------------------------------------------------------------------

def test_git_state_real_repo_structure() -> None:
    st = git_state(REPO_ROOT)
    assert st["git_sha"] != "unknown"
    # Working tree is intentionally dirty in this session.
    assert st["git_dirty"] in (True, False, None)
    if st["git_dirty"]:
        assert st["git_diff_sha256"]


def test_git_state_non_repo_degrades() -> None:
    st = git_state(Path("C:/nonexistent-sentinel-path"))
    assert st["git_sha"] == "unknown"
    assert st["git_dirty"] is None


def test_build_benchmark_records_fingerprint_and_git() -> None:
    b = build_benchmark(
        REPO_ROOT, REPO_ROOT / "incidents",
        labels={"incidents": {}}, prompt_fingerprint="abc123",
    )
    assert b["prompt_fingerprint"] == "abc123"
    assert b["prompt_fingerprint_source"].startswith("agents/")
    assert "git_sha" in b and "git_dirty" in b and "git_diff_sha256" in b


def test_build_benchmark_fingerprint_unavailable_not_fabricated() -> None:
    b = build_benchmark(REPO_ROOT, REPO_ROOT / "incidents", labels={"incidents": {}})
    assert b["prompt_fingerprint"] is None
    assert b["prompt_fingerprint_source"] == "unavailable"


# ---------------------------------------------------------------------------
# sentinel_final fingerprint-aware reuse
# ---------------------------------------------------------------------------

class _StubOrchestrator:
    calls = 0

    def __init__(self, **kwargs):
        pass

    def investigate(self, incident_dir: Path):
        type(self).calls += 1
        return {"incident_id": incident_dir.name, "pipeline_status": "COMPLETED",
                "stages": {}, "summary": {}, "llm_call_count": 0,
                "total_tokens": 0}


@pytest.fixture()
def incident_dir(tmp_path: Path) -> Path:
    d = tmp_path / "incidents" / INCIDENT_ID
    d.mkdir(parents=True)
    (d / "ground_truth.md").write_text("root cause: x", encoding="utf-8")
    return d


def test_cached_final_with_matching_fingerprint_reused(
    incident_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "res"
    fp = hypothesis_prompt_fingerprint()
    (results / INCIDENT_ID).mkdir(parents=True)
    (results / INCIDENT_ID / "sentinel_final.json").write_text(json.dumps({
        "incident_id": INCIDENT_ID, "sentinel_status": "COMPLETED",
        "_provider": "groq", "_model": runner.default_model(),
        "_prompt_fingerprint": fp,
    }))
    monkeypatch.setattr(runner, "IncidentOrchestrator", _StubOrchestrator)
    _StubOrchestrator.calls = 0
    rec = run_single_incident(
        incident_dir, 0.0, runner.CorrectnessEvaluator(), {},
        results_dir=results,
    )
    assert rec.get("_from_cache") is True
    assert _StubOrchestrator.calls == 0


def test_cached_final_with_stale_fingerprint_reruns(
    incident_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = tmp_path / "res"
    (results / INCIDENT_ID).mkdir(parents=True)
    (results / INCIDENT_ID / "sentinel_final.json").write_text(json.dumps({
        "incident_id": INCIDENT_ID, "sentinel_status": "COMPLETED",
        "_provider": "groq", "_model": runner.default_model(),
        "_prompt_fingerprint": "0" * 16,
    }))
    monkeypatch.setattr(runner, "IncidentOrchestrator", _StubOrchestrator)
    _StubOrchestrator.calls = 0
    rec = run_single_incident(
        incident_dir, 0.0, runner.CorrectnessEvaluator(), {},
        results_dir=results,
    )
    assert rec.get("_from_cache") is not True
    assert _StubOrchestrator.calls == 1
    # Fresh record carries current fingerprint.
    assert rec["_prompt_fingerprint"] == hypothesis_prompt_fingerprint()


def test_cached_final_without_fingerprint_keeps_legacy_reuse(
    incident_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Historical records lack _prompt_fingerprint — provider/model match
    still permits reuse (absence is not treated as mismatch)."""
    results = tmp_path / "res"
    (results / INCIDENT_ID).mkdir(parents=True)
    (results / INCIDENT_ID / "sentinel_final.json").write_text(json.dumps({
        "incident_id": INCIDENT_ID, "sentinel_status": "COMPLETED",
        "_provider": "groq", "_model": runner.default_model(),
    }))
    monkeypatch.setattr(runner, "IncidentOrchestrator", _StubOrchestrator)
    _StubOrchestrator.calls = 0
    rec = run_single_incident(
        incident_dir, 0.0, runner.CorrectnessEvaluator(), {},
        results_dir=results,
    )
    assert rec.get("_from_cache") is True
    assert _StubOrchestrator.calls == 0
    # And the record is NOT relabelled with the current fingerprint.
    assert "_prompt_fingerprint" not in rec
