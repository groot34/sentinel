"""Mission 31 — deterministic evaluation-quality metrics.

All tests are fixture-based: synthetic orchestrator-result dicts and the
real ``eval/incident_labels.json`` file. No LLM, no database, no network.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from eval.quality import (
    aggregate_quality,
    cited_evidence_ids,
    collect_evidence_ids,
    compute_incident_quality,
    groups_match,
    load_labels,
    verdict_by_hypothesis,
)

REPO = Path(__file__).parent.parent
INC_01 = "inc_01_n_plus_one_query"
INC_10 = "inc_10_multi_symptom_cascade"


def _mk_result(
    hypotheses: list,
    verification: list,
    evidence: list | None = None,
    proposals: list | None = None,
    stage_tokens: int = 0,
) -> Dict[str, Any]:
    """Minimal orchestrator-result dict for quality tests."""
    ev = evidence if evidence is not None else [
        {"evidence_id": "EV-LOG-001", "source": "logs"},
        {"evidence_id": "EV-CODE-001", "source": "code"},
    ]
    return {
        "incident_id": INC_01,
        "pipeline_status": "COMPLETED",
        "llm_call_count": 5,
        "total_tokens": 1234,
        "prompt_tokens": 1000,
        "completion_tokens": 234,
        "stages": {
            "logs": {"status": "SUCCEEDED", "llm_calls": 1,
                     "output": {"evidence": ev}},
            "metrics": {"status": "SUCCEEDED", "llm_calls": 1,
                        "output": {"evidence": []}},
            "code": {"status": "SUCCEEDED", "llm_calls": 1,
                     "output": {"evidence": []}},
            "evidence_fusion": {"status": "SUCCEEDED",
                                "output": {"evidence": ev}},
            "hypotheses": {"status": "SUCCEEDED", "llm_calls": 1,
                           "output": {"hypotheses": hypotheses}},
            "verification": {"status": "SUCCEEDED", "llm_calls": 0,
                             "output": {"results": verification}},
            "fix_proposals": {"status": "SUCCEEDED", "llm_calls": 1,
                              "output": {"proposals": proposals or []}},
            "approvals": {"status": "SUCCEEDED", "llm_calls": 0,
                          "output": {"approval_records": []}},
        },
    }


def _hyp(hid: str, claim: str, evidence_ids=None, reasoning="") -> Dict[str, Any]:
    return {
        "hypothesis_id": hid,
        "claim": claim,
        "supporting_reasoning": reasoning or claim,
        "evidence_ids": evidence_ids or [],
        "falsification_criteria": [],
        "verification_plan": [],
    }


def _ver(hid: str, verdict: str) -> Dict[str, Any]:
    return {"hypothesis_id": hid, "verdict": verdict, "checks": [], "reasoning": ""}


# ---------------------------------------------------------------------------
# Labels
# ---------------------------------------------------------------------------

def test_labels_file_loads_all_ten_incidents() -> None:
    labels = load_labels()
    assert labels["dataset_version"] == "incident-labels-v1"
    incs = labels["incidents"]
    assert len(incs) == 10
    for inc_id, entry in incs.items():
        assert entry["expected_confirmed"], inc_id
        assert all(g for lab in entry["expected_confirmed"] for g in lab["keywords"])


def test_load_labels_missing_file_returns_empty(tmp_path: Path) -> None:
    labels = load_labels(tmp_path / "nope.json")
    assert labels["incidents"] == {}


def test_load_labels_malformed_returns_empty(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert load_labels(bad)["incidents"] == {}


# ---------------------------------------------------------------------------
# groups_match
# ---------------------------------------------------------------------------

def test_groups_match_requires_every_group() -> None:
    groups = [["retry"], ["backoff", "jitter"]]
    assert groups_match("set retry limit with backoff", groups)
    assert not groups_match("set retry limit only", groups)
    assert not groups_match("anything", [])


def test_groups_match_dash_normalisation() -> None:
    assert groups_match("check‑then‑act race", [["check-then-act"]])


# ---------------------------------------------------------------------------
# verdict join + evidence collection
# ---------------------------------------------------------------------------

def test_verdict_by_hypothesis_last_wins() -> None:
    verdicts = verdict_by_hypothesis([
        {"hypothesis_id": "H1", "verdict": "INCONCLUSIVE"},
        {"hypothesis_id": "H1", "verdict": "CONFIRMED"},
        {"hypothesis_id": "H2", "verdict": "REJECTED"},
    ])
    assert verdicts == {"H1": "CONFIRMED", "H2": "REJECTED"}


def test_collect_evidence_ids_unions_stages() -> None:
    result = _mk_result([], [])
    result["stages"]["logs"]["output"]["evidence"] = [
        {"evidence_id": "EV-A"}, {"evidence_id": "EV-B"}]
    result["stages"]["code"]["output"]["evidence"] = [
        {"evidence_id": "EV-B"}, {"evidence_id": "EV-C"}]
    result["stages"]["evidence_fusion"]["output"]["evidence"] = []
    assert collect_evidence_ids(result) == {"EV-A", "EV-B", "EV-C"}


def test_cited_evidence_ids_channels() -> None:
    result = _mk_result(
        [_hyp("H1", "x", evidence_ids=["EV-LOG-001"])],
        [{"hypothesis_id": "H1", "verdict": "CONFIRMED",
          "checks": [{"evidence_ids": ["EV-CODE-001"]}]}],
        proposals=[{"evidence_ids": ["EV-PROP-1"], "changes": []}],
    )
    cited = cited_evidence_ids(result)
    assert cited["hypotheses"] == {"EV-LOG-001"}
    assert cited["verification"] == {"EV-CODE-001"}
    assert cited["proposals"] == {"EV-PROP-1"}


# ---------------------------------------------------------------------------
# compute_incident_quality — hypotheses
# ---------------------------------------------------------------------------

def test_quality_expected_label_covered_and_confirmed() -> None:
    result = _mk_result(
        [_hyp("H1", "N+1 query executed in loop for each item",
              evidence_ids=["EV-LOG-001"])],
        [_ver("H1", "CONFIRMED")],
    )
    q = compute_incident_quality(result, INC_01, labels=load_labels())
    hyp = q["hypotheses"]
    assert hyp["total"] == 1
    assert hyp["confirmed"] == 1
    assert hyp["expected_labels_covered"] == 1
    assert hyp["expected_coverage"] == 1.0
    assert hyp["confirmed_precision"] == 1.0
    assert hyp["label_agreement_rate"] == 1.0
    assert hyp["distractor_confirmed"] == 0
    assert hyp["rows"][0]["confirmed_label"] == "rc-nplus1-loop"


def test_quality_distractor_confirmed_flagged() -> None:
    result = _mk_result(
        [_hyp("H1", "TCP retransmissions on bond0 caused packet loss")],
        [_ver("H1", "CONFIRMED")],
    )
    q = compute_incident_quality(result, INC_01, labels=load_labels())
    hyp = q["hypotheses"]
    assert hyp["distractor_confirmed"] == 1
    assert hyp["distractor_confirmed_ids"] == ["H1"]
    assert hyp["expected_coverage"] == 0.0
    # Distractor confirmation disagrees with expected_rejected label.
    assert hyp["label_agreement_rate"] == 0.0


def test_quality_unsupported_confirmed_counted() -> None:
    result = _mk_result(
        [_hyp("H1", "database is slow because it is slow")],
        [_ver("H1", "CONFIRMED")],
    )
    q = compute_incident_quality(result, INC_01, labels=load_labels())
    hyp = q["hypotheses"]
    assert hyp["unsupported_confirmed"] == 1
    assert hyp["confirmed_precision"] == 0.0


def test_quality_unlabelled_incident_degrades() -> None:
    result = _mk_result([_hyp("H1", "anything")], [_ver("H1", "CONFIRMED")])
    q = compute_incident_quality(result, "inc_99_unknown", labels=load_labels())
    assert q["has_labels"] is False
    assert q["hypotheses"]["expected_coverage"] is None
    assert q["hypotheses"]["confirmed_precision"] is None
    assert q["hypotheses"]["unsupported_confirmed"] == 0


def test_quality_none_result_returns_empty_metrics() -> None:
    q = compute_incident_quality(None, INC_01, labels=load_labels())
    assert q["pipeline_status"] is None
    assert q["hypotheses"]["total"] == 0
    assert q["operational"]["llm_call_count"] == 0


def test_quality_verification_coverage_and_unverified() -> None:
    result = _mk_result(
        [_hyp("H1", "N+1 query in loop"), _hyp("H2", "unrelated claim")],
        [_ver("H1", "CONFIRMED")],
    )
    hyp = compute_incident_quality(result, INC_01, labels=load_labels())["hypotheses"]
    assert hyp["total"] == 2
    assert hyp["with_verdict"] == 1
    assert hyp["verification_coverage"] == 0.5
    assert hyp["unverified"] == 1


# ---------------------------------------------------------------------------
# compute_incident_quality — evidence + operational
# ---------------------------------------------------------------------------

def test_quality_citation_precision_valid_and_invalid() -> None:
    result = _mk_result(
        [_hyp("H1", "N+1 query in loop", evidence_ids=["EV-LOG-001", "EV-FAKE-9"])],
        [_ver("H1", "CONFIRMED")],
    )
    cit = compute_incident_quality(result, INC_01, labels=load_labels())["evidence_citations"]
    assert cit["evidence_items"] == 2
    assert cit["cited_total"] == 2
    assert cit["cited_valid"] == 1
    assert cit["cited_invalid"] == ["EV-FAKE-9"]
    assert cit["citation_precision"] == 0.5


def test_quality_operational_tokens_and_failures() -> None:
    result = _mk_result([_hyp("H1", "N+1 query in loop")], [_ver("H1", "CONFIRMED")])
    result["stages"]["metrics"]["status"] = "FAILED"
    ops = compute_incident_quality(
        result, INC_01, labels=load_labels(), latency_seconds=12.5
    )["operational"]
    assert ops["llm_call_count"] == 5
    assert ops["total_tokens"] == 1234
    assert ops["prompt_tokens"] == 1000
    assert ops["completion_tokens"] == 234
    assert ops["stage_failures"] == 1
    assert ops["latency_seconds"] == 12.5


def test_quality_operational_token_fallback_sums_stages() -> None:
    result = _mk_result([], [])
    del result["total_tokens"], result["prompt_tokens"], result["completion_tokens"]
    result["stages"]["logs"]["total_tokens"] = 10
    result["stages"]["code"]["total_tokens"] = 5
    ops = compute_incident_quality(result, INC_01)["operational"]
    assert ops["total_tokens"] == 15
    assert ops["prompt_tokens"] == 0


def test_quality_knowledge_references_not_citations() -> None:
    """Knowledge-RAG references must never enter evidence citation counts."""
    result = _mk_result(
        [_hyp("H1", "N+1 query in loop", evidence_ids=["EV-LOG-001"])],
        [_ver("H1", "CONFIRMED")],
    )
    result["metadata"] = {
        "knowledge_references": {"references": [{"chunk_id": "chk-1"}]}
    }
    cit = compute_incident_quality(result, INC_01, labels=load_labels())["evidence_citations"]
    assert cit["cited_total"] == 1
    assert cit["cited_valid"] == 1


# ---------------------------------------------------------------------------
# aggregate_quality
# ---------------------------------------------------------------------------

def test_aggregate_quality_averages_and_totals() -> None:
    q1 = compute_incident_quality(
        _mk_result(
            [_hyp("H1", "N+1 query in loop", evidence_ids=["EV-LOG-001"])],
            [_ver("H1", "CONFIRMED")],
        ),
        INC_01, labels=load_labels(), latency_seconds=10.0,
    )
    q2 = compute_incident_quality(None, INC_10, labels=load_labels())
    agg = aggregate_quality([q1, q2])
    assert agg["incidents"] == 2
    assert agg["labelled_incidents"] == 2
    hlq = agg["hypothesis_label_quality"]
    # q2 has no hypotheses: confirmed_precision None -> excluded from average.
    assert hlq["confirmed_precision"] == 1.0
    assert hlq["expected_coverage"] == 0.5  # 1.0 and 0.0 (empty -> 0 coverage? see below)
    assert agg["operational"]["total_llm_calls"] == 5
    assert agg["operational"]["avg_latency_seconds"] == 10.0


def test_quality_flags_legacy_decided_verdicts() -> None:
    """Checks persisted before discriminating gating lack the
    ``discriminating`` field; CONFIRMED/REJECTED verdicts on them are
    legacy-decided and must be counted separately."""
    result = _mk_result(
        [_hyp("H1", "N+1 query in loop")],
        [{"hypothesis_id": "H1", "verdict": "CONFIRMED",
          "checks": [{"check_id": "CHK-001", "result": "PASS",
                      "description": "grounding", "evidence": [],
                      "reference": None}],
          "reasoning": "legacy", "confidence": 0.9}],
    )
    ver = compute_incident_quality(result, INC_01, labels=load_labels())["verification"]
    assert ver["legacy_checks"] == 1
    assert ver["legacy_decided_results"] == 1

    # Current-rule records carry the field and are not legacy.
    result2 = _mk_result(
        [_hyp("H1", "N+1 query in loop")],
        [{"hypothesis_id": "H1", "verdict": "CONFIRMED",
          "checks": [{"check_id": "CHK-001", "result": "PASS",
                      "description": "mechanism", "evidence": [],
                      "reference": None, "check_type": "code_invariant",
                      "discriminating": True}],
          "reasoning": "current", "confidence": 0.9}],
    )
    ver2 = compute_incident_quality(result2, INC_01, labels=load_labels())["verification"]
    assert ver2["legacy_checks"] == 0
    assert ver2["legacy_decided_results"] == 0


def test_quality_dual_match_does_not_cleanly_agree() -> None:
    """A hypothesis matching both an expected_confirmed and an
    expected_rejected label must not count as clean agreement for the
    expected label (inc_05 replica-delay regression)."""
    labels = {
        "dataset_version": "test",
        "incidents": {
            INC_01: {
                "expected_confirmed": [{
                    "id": "rc-x", "keywords": [["stale", "replica"]],
                }],
                "expected_rejected": [{
                    "id": "d-x", "keywords": [["replica delay", "stale stock"]],
                }],
            }
        },
    }
    result = _mk_result(
        [_hyp("H1", "replica delay caused workers to read stale stock values")],
        [_ver("H1", "CONFIRMED")],
    )
    hyp = compute_incident_quality(result, INC_01, labels=labels)["hypotheses"]
    assert hyp["rows"][0]["confirmed_label"] == "rc-x"
    assert hyp["rows"][0]["rejected_labels"] == ["d-x"]
    assert hyp["distractor_confirmed"] == 1
    outcome = hyp["label_outcomes"][0]
    assert outcome["outcome"] == "ambiguous_confirmed"
    assert outcome["agrees"] is False


def test_aggregate_empty_list() -> None:
    agg = aggregate_quality([])
    assert agg["incidents"] == 0
    assert agg["hypothesis_label_quality"]["confirmed_precision"] is None


# ---------------------------------------------------------------------------
# Integration with run_sentinel_eval record shape
# ---------------------------------------------------------------------------

def test_run_single_incident_attaches_quality(tmp_path: Path) -> None:
    """Mocked-orchestrator integration: record carries _quality block."""
    from unittest.mock import patch

    from eval.evaluator import CorrectnessEvaluator
    from eval.run_sentinel_eval import run_single_incident

    inc_dir = REPO / "incidents" / INC_01
    orch_result = _mk_result(
        [_hyp("H1", "N+1 query in loop for items", evidence_ids=["EV-LOG-001"])],
        [_ver("H1", "CONFIRMED")],
    )
    orch_result["summary"] = {
        "confirmed_hypotheses": 1, "rejected_hypotheses": 0,
        "inconclusive_hypotheses": 0, "proposals_generated": 0,
        "proposals_approved": 0, "proposals_rejected": 0,
    }

    import eval.run_sentinel_eval as rse

    with (
        patch("eval.run_sentinel_eval.IncidentOrchestrator") as MockOrch,
        patch.object(rse, "SENTINEL_RESULTS_DIR", tmp_path / "results"),
    ):
        MockOrch.return_value.investigate.return_value = orch_result
        record = run_single_incident(
            incident_dir=inc_dir,
            sleep_secs=0,
            evaluator=CorrectnessEvaluator(),
            baseline_rows={},
            force_rerun=True,
            labels=load_labels(),
            run_id="test-run-1",
        )

    assert record["_run_id"] == "test-run-1"
    q = record["_quality"]
    assert q["hypotheses"]["expected_coverage"] == 1.0
    assert record["sentinel_tokens"] == 1234
