"""Mission 37.1 — offline verification replay tests.

Fully offline and deterministic: VerificationAgent reads incident files and
cached evidence bundles only — no LLM provider, network or database. Tests
use tmp directories for all outputs; real historical caches are only read.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from eval import verification_replay as vr

REPO = Path(__file__).parent.parent
REAL_RESULTS = REPO / "eval" / "results" / "sentinel"
REAL_INCIDENTS = REPO / "incidents"


def _hash_tree(root: Path) -> dict:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*.json"))
    }


def _mk_cached_record(incident_id: str, hyps: list, verdicts: dict) -> dict:
    """Minimal sentinel_final.json-shaped cached record."""
    return {
        "incident_id": incident_id,
        "sentinel_status": "COMPLETED",
        "sentinel_verdict": "CORRECT",
        "_orchestrator_result": {
            "incident_id": incident_id,
            "pipeline_status": "COMPLETED",
            "stages": {
                "logs": {"status": "SUCCEEDED", "output": {"evidence": []}},
                "metrics": {"status": "SUCCEEDED", "output": {"evidence": []}},
                "code": {"status": "SUCCEEDED", "output": {"evidence": []}},
                "hypotheses": {"status": "SUCCEEDED", "output": {"hypotheses": hyps}},
                "verification": {
                    "status": "SUCCEEDED",
                    "output": {
                        "results": [
                            {"hypothesis_id": hid, "verdict": v, "checks": []}
                            for hid, v in verdicts.items()
                        ]
                    },
                },
            },
        },
    }


def _mk_hyp(hid: str, claim: str = "some claim") -> dict:
    return {
        "hypothesis_id": hid,
        "claim": claim,
        "evidence_ids": [],
        "supporting_reasoning": "",
        "falsification_criteria": [],
        "verification_plan": ["check something"],
    }


def _write_cache(results_dir: Path, incident_id: str, record: dict) -> None:
    d = results_dir / incident_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "sentinel_final.json").write_text(json.dumps(record), encoding="utf-8")


# ---------------------------------------------------------------------------
# Discovery / loading
# ---------------------------------------------------------------------------

def test_discovers_all_ten_real_incidents() -> None:
    ids = vr.discover_cached_incidents(REAL_RESULTS)
    assert len(ids) == 10
    assert ids[0].startswith("inc_01") and ids[-1].startswith("inc_10")


def test_malformed_cache_is_skipped_not_fatal(tmp_path: Path) -> None:
    bad = tmp_path / "inc_bad"
    bad.mkdir()
    (bad / "sentinel_final.json").write_text("{not json", encoding="utf-8")
    no_orch = tmp_path / "inc_no_orch"
    no_orch.mkdir()
    (no_orch / "sentinel_final.json").write_text(
        json.dumps({"incident_id": "inc_no_orch"}), encoding="utf-8"
    )
    assert vr.discover_cached_incidents(tmp_path) == []


# ---------------------------------------------------------------------------
# Replay correctness on synthetic fixtures
# ---------------------------------------------------------------------------

def test_replay_incident_produces_per_hypothesis_records(tmp_path: Path) -> None:
    incident_dir = tmp_path / "inc_test"
    incident_dir.mkdir()
    hyps = [_mk_hyp("HYP-001"), _mk_hyp("HYP-002", "another claim")]
    cached = {
        "record": {},
        "orchestrator": _mk_cached_record(
            "inc_test", hyps, {"HYP-001": "CONFIRMED", "HYP-002": "CONFIRMED"}
        )["_orchestrator_result"],
    }
    rec = vr.replay_incident("inc_test", incident_dir, cached)
    assert rec["hypotheses_total"] == 2
    assert len(rec["results"]) == 2
    for r in rec["results"]:
        assert r["replay_status"] == "success"
        assert r["original_verdict"] == "CONFIRMED"
        assert r["replay_verdict"] in ("CONFIRMED", "REJECTED", "INCONCLUSIVE")
        assert r["incident_id"] == "inc_test"
        assert r["evidence_ids"] == []


def test_verdict_change_detection(tmp_path: Path) -> None:
    """A hypothesis whose replayed verdict differs flags verdict_changed."""
    incident_dir = tmp_path / "inc_test"
    incident_dir.mkdir()
    hyp = _mk_hyp("HYP-001")
    cached = {
        "record": {},
        "orchestrator": _mk_cached_record(
            "inc_test", [hyp], {"HYP-001": "CONFIRMED"}
        )["_orchestrator_result"],
    }
    rec = vr.replay_incident("inc_test", incident_dir, cached)
    r = rec["results"][0]
    # Synthetic claim/plan maps to no discriminating check -> INCONCLUSIVE,
    # which differs from the stored CONFIRMED.
    assert r["replay_verdict"] == "INCONCLUSIVE"
    assert r["verdict_changed"] is True


def test_unreplayable_hypothesis_recorded_not_skipped(tmp_path: Path) -> None:
    """A hypothesis the agent cannot return a result for is marked
    unreplayable — never silently dropped."""
    incident_dir = tmp_path / "inc_test"
    incident_dir.mkdir()
    hyps = [_mk_hyp("HYP-001"), {"claim": "no id field"}]
    cached = {
        "record": {},
        "orchestrator": _mk_cached_record(
            "inc_test", hyps, {"HYP-001": "CONFIRMED"}
        )["_orchestrator_result"],
    }
    rec = vr.replay_incident("inc_test", incident_dir, cached)
    assert len(rec["results"]) == 2
    bad = [r for r in rec["results"] if r["hypothesis_id"] == ""]
    assert len(bad) == 1
    assert bad[0]["replay_status"] == "unreplayable"
    assert bad[0]["error"]


def test_verify_exception_marks_all_hypotheses_error(tmp_path: Path) -> None:
    incident_dir = tmp_path / "inc_missing"  # does not exist -> FileNotFoundError
    hyps = [_mk_hyp("HYP-001")]
    cached = {
        "record": {},
        "orchestrator": _mk_cached_record(
            "inc_missing", hyps, {"HYP-001": "CONFIRMED"}
        )["_orchestrator_result"],
    }
    rec = vr.replay_incident("inc_missing", incident_dir, cached)
    assert rec["errors"]
    assert rec["results"][0]["replay_status"] == "error"
    assert "FileNotFoundError" in rec["results"][0]["error"]


# ---------------------------------------------------------------------------
# Full run: real caches, tmp output, immutability
# ---------------------------------------------------------------------------

def test_full_replay_real_caches_to_tmp(tmp_path: Path) -> None:
    before = _hash_tree(REAL_RESULTS)
    out_dir = tmp_path / "m37"
    summary = vr.run_replay(
        results_dir=REAL_RESULTS,
        incidents_dir=REAL_INCIDENTS,
        out_dir=out_dir,
    )
    after = _hash_tree(REAL_RESULTS)
    assert before == after, "historical caches must be byte-identical"

    assert summary["incidents_processed"] == 10
    assert summary["hypotheses_discovered"] == 30
    assert summary["replayed_successfully"] == 30
    assert summary["failed_or_unreplayable"] == 0
    # All historical verdicts were CONFIRMED.
    assert summary["historical_verdicts"] == {"CONFIRMED": 30}
    # Artefacts written under out_dir only.
    assert (out_dir / "manifest.json").exists()
    assert (out_dir / "summary.json").exists()
    assert len(list((out_dir / "replay").glob("inc_*.json"))) == 10
    manifest = json.loads((out_dir / "manifest.json").read_text())
    assert manifest["mode"] == "verification_replay"
    assert manifest["llm_calls"] == 0
    assert manifest["estimated_tokens"] == 0
    assert manifest["source"] == "historical_cached_results"


def test_summary_label_metrics(tmp_path: Path) -> None:
    """Label-joined aggregation distinguishes expected vs distractor."""
    labels = {
        "dataset_version": "test-labels",
        "incidents": {
            "inc_x": {
                "expected_confirmed": [
                    {"id": "rc", "keywords": [["root", "cause"]]}
                ],
                "expected_rejected": [
                    {"id": "dist", "keywords": [["distractor"]]}
                ],
            }
        },
    }
    rec = {
        "incident_id": "inc_x",
        "results": [
            {"incident_id": "inc_x", "hypothesis_id": "H1",
             "claim": "root cause is the cache", "evidence_ids": [],
             "original_verdict": "CONFIRMED", "replay_verdict": "CONFIRMED",
             "verdict_changed": False, "replay_status": "success",
             "original_checks": [], "replayed_checks": []},
            {"incident_id": "inc_x", "hypothesis_id": "H2",
             "claim": "a distractor theory", "evidence_ids": [],
             "original_verdict": "CONFIRMED", "replay_verdict": "INCONCLUSIVE",
             "verdict_changed": True, "replay_status": "success",
             "original_checks": [], "replayed_checks": []},
        ],
        "errors": [],
    }
    hyps = {
        "inc_x": [
            _mk_hyp("H1", "root cause is the cache"),
            _mk_hyp("H2", "a distractor theory"),
        ]
    }
    summary = vr.compute_summary([rec], hyps, labels=labels)
    assert summary["hypotheses_discovered"] == 2
    assert summary["verdict_changes"] == 1
    assert summary["by_label_kind"]["expected_confirmed"]["total"] == 1
    assert summary["by_label_kind"]["expected_rejected"]["total"] == 1
    assert summary["true_mechanism_confirmation_rate"] == 1.0
    assert summary["distractor_confirmation_rate"] == 0.0


def test_no_llm_imports_in_replay_path() -> None:
    """The replay module and verification agent must not import any LLM
    provider — replay is deterministic by construction."""
    for mod_path in (
        REPO / "eval" / "verification_replay.py",
        REPO / "agents" / "verification_agent.py",
        REPO / "agents" / "verification_tools.py",
    ):
        src = mod_path.read_text(encoding="utf-8")
        assert "core.llm" not in src
        assert "get_llm_client" not in src
        assert "GroqLLMClient" not in src