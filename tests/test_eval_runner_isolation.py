"""Mission 37.4 — isolated benchmark output support for the eval runner.

Proves --results-dir/--report-dir redirect every write away from the
historical eval/results/sentinel tree and eval/final_*.json, using temp
directories and a stubbed orchestrator. No LLM, no network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

import eval.run_sentinel_eval as runner
from eval.run_sentinel_eval import (
    SENTINEL_RESULTS_DIR,
    load_sentinel_final,
    run_single_incident,
    save_sentinel_final,
    write_comparison_csv,
    write_final_summary,
)

INCIDENT_ID = "inc_99_isolation_test"


class _StubOrchestrator:
    """Captures output_dir and returns a minimal completed result."""

    captured_output_dir = None

    def __init__(self, **kwargs: Any) -> None:
        type(self).captured_output_dir = kwargs.get("output_dir")

    def investigate(self, incident_dir: Path) -> Dict[str, Any]:
        return {
            "incident_id": incident_dir.name,
            "pipeline_status": "COMPLETED",
            "llm_call_count": 0,
            "total_tokens": 0,
            "stages": {},
            "summary": {},
        }


@pytest.fixture()
def incident_dir(tmp_path: Path) -> Path:
    d = tmp_path / "incidents" / INCIDENT_ID
    d.mkdir(parents=True)
    (d / "ground_truth.md").write_text("root cause: test", encoding="utf-8")
    return d


@pytest.fixture()
def isolated_results(tmp_path: Path) -> Path:
    return tmp_path / "bench_results"


def test_save_and_load_sentinel_final_honor_results_dir(
    isolated_results: Path,
) -> None:
    data = {"incident_id": INCIDENT_ID, "sentinel_verdict": "CORRECT"}
    save_sentinel_final(INCIDENT_ID, data, results_dir=isolated_results)
    out = isolated_results / INCIDENT_ID / "sentinel_final.json"
    assert out.exists()
    assert json.loads(out.read_text())["incident_id"] == INCIDENT_ID
    # Historical tree untouched — incident id never existed there.
    assert not (SENTINEL_RESULTS_DIR / INCIDENT_ID).exists()
    assert load_sentinel_final(INCIDENT_ID, results_dir=isolated_results) is not None
    assert load_sentinel_final(INCIDENT_ID) is None


def test_run_single_incident_writes_only_to_results_dir(
    incident_dir: Path, isolated_results: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner, "IncidentOrchestrator", _StubOrchestrator)
    _StubOrchestrator.captured_output_dir = None

    record = run_single_incident(
        incident_dir=incident_dir,
        sleep_secs=0.0,
        evaluator=runner.CorrectnessEvaluator(),
        baseline_rows={},
        force_rerun=True,
        results_dir=isolated_results,
    )

    # Orchestrator stage caches pointed at the isolated dir.
    assert _StubOrchestrator.captured_output_dir == isolated_results
    # Final record written under isolated dir only.
    assert (isolated_results / INCIDENT_ID / "sentinel_final.json").exists()
    assert not (SENTINEL_RESULTS_DIR / INCIDENT_ID).exists()
    assert record["_provider"] and record["_model"]
    assert record["_run_id"] is None or isinstance(record["_run_id"], str)


def test_cached_final_in_isolated_dir_is_reused(
    incident_dir: Path, isolated_results: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sentinel_final.json inside the isolated dir is picked up as cache;
    the historical sentinel dir is never consulted for this incident id."""
    save_sentinel_final(
        INCIDENT_ID,
        {"incident_id": INCIDENT_ID, "sentinel_status": "COMPLETED",
         "_provider": "groq",
         "_model": runner.default_model()},
        results_dir=isolated_results,
    )
    monkeypatch.setattr(runner, "IncidentOrchestrator", _StubOrchestrator)
    record = run_single_incident(
        incident_dir=incident_dir,
        sleep_secs=0.0,
        evaluator=runner.CorrectnessEvaluator(),
        baseline_rows={},
        results_dir=isolated_results,
    )
    assert record.get("_from_cache") is True


def test_writers_honor_report_dir(tmp_path: Path) -> None:
    records = [{
        "incident_id": INCIDENT_ID,
        "baseline_verdict": "CORRECT", "sentinel_verdict": "CORRECT",
        "baseline_correct": True, "sentinel_correct": True,
        "sentinel_verified": True, "sentinel_confirmed_hypotheses": 1,
        "sentinel_fix_proposals": 0, "baseline_latency_seconds": 0,
        "sentinel_latency_seconds": 0, "baseline_tokens": 0,
        "sentinel_tokens": 0, "baseline_llm_calls": 1,
        "sentinel_llm_calls": 0, "sentinel_status": "COMPLETED",
        "sentinel_hypotheses_total": 1, "sentinel_hypotheses_rejected": 0,
        "sentinel_hypotheses_inconclusive": 0, "notes": "",
        "_quality": None,
    }]
    report_dir = tmp_path / "reports"
    write_comparison_csv(records, out_path=report_dir / "final_comparison.csv")
    write_final_summary(
        records, benchmark={"run_id": "test-run"},
        out_path=report_dir / "final_summary.json",
    )
    assert (report_dir / "final_comparison.csv").exists()
    assert (report_dir / "final_summary.json").exists()
    summary = json.loads((report_dir / "final_summary.json").read_text())
    assert summary["benchmark"]["run_id"] == "test-run"


def test_cli_accepts_isolation_flags() -> None:
    import subprocess
    import sys
    proc = subprocess.run(
        [sys.executable, "-m", "eval.run_sentinel_eval", "--help"],
        capture_output=True, text=True, cwd=runner.REPO_ROOT,
    )
    assert proc.returncode == 0
    assert "--results-dir" in proc.stdout
    assert "--report-dir" in proc.stdout
    assert "--incident" in proc.stdout
