"""Mission 37.3 — deterministic verification-plan quality classification.

All tests are offline: synthetic plan steps and fixture orchestrator-result
dicts. No LLM, no network, no database.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

from core.domain.plan_quality import (
    assess_plan_steps,
    classify_plan_step,
    summarize_plans,
)
from eval.quality import aggregate_quality, compute_incident_quality

REPO = Path(__file__).parent.parent
INC_01 = "inc_01_n_plus_one_query"


def _kind(step: str) -> str:
    return classify_plan_step(step)["kind"]


# ---------------------------------------------------------------------------
# classify_plan_step
# ---------------------------------------------------------------------------

def test_operational_steps_detected() -> None:
    operational = [
        "Deploy the prior version of the service in an identical container.",
        "Run a load test matching the observed upload spike.",
        "Instrument the consumer to log webhook response times.",
        "Add logging to both acquire and release methods.",
        "Restart Redis and observe whether hit ratio recovers.",
        "Query the running container environment for CACHE_TTL_SECONDS.",
        "Observe future traffic after the fix is deployed.",
        "Temporarily raise the pool size from 10 to 20.",
        "Trigger an explicit full garbage collection during the high-memory phase.",
        "Apply the migration to production and monitor.",
    ]
    for step in operational:
        assert _kind(step) == "operational", step


def test_generic_steps_detected() -> None:
    assert _kind("Cross-check the evidence chain for the supplied IDs.") == "generic"
    assert _kind("Verify the evidence is consistent.") == "generic"
    assert _kind("Check that the evidence supports the claim.") == "generic"


def test_artifact_grounded_steps_detected() -> None:
    grounded = [
        "Inspect the schema for the presence of idx_tenant_status_name.",
        "Check the MAX_RETRIES and BACKOFF_SECONDS constants in config.",
        "Scan service/**/*.py for database calls inside for/while loops.",
        "Review migration 0042 for the DROP INDEX statement.",
        "Inspect git_diff.patch for the removed mutex around set_stock.",
        "Count error log entries matching 'timeout' in EV-LOG-001.",
        "Compare the metric value of p99 latency against the threshold.",
    ]
    for step in grounded:
        assert _kind(step) == "artifact_grounded", step


def test_unmapped_language_detected() -> None:
    # Names an observable but no bundle artifact.
    assert _kind("Query pg_stat_activity for lock wait times.") == "unmapped_language"
    # Names neither artifact nor observable.
    assert _kind("Investigate the root cause further.") == "unmapped_language"
    # Empty step.
    assert _kind("") == "unmapped_language"
    assert _kind(None) == "unmapped_language"


def test_classification_is_advisory_only() -> None:
    # Classification never mutates or rejects the step text.
    step = "Deploy prior version and inspect the migration."
    result = classify_plan_step(step)
    assert result["kind"] == "operational"
    assert "reason" in result


# ---------------------------------------------------------------------------
# assess_plan_steps / summarize_plans
# ---------------------------------------------------------------------------

def test_assess_plan_steps_counts_and_weak_flag() -> None:
    plan = [
        "Deploy the prior version.",
        "Run a load test.",
        "Inspect the migration for idx_tenant_status_name.",
        "Cross-check the evidence chain.",
    ]
    a = assess_plan_steps(plan)
    assert a["steps_total"] == 4
    assert a["counts"]["operational"] == 2
    assert a["counts"]["generic"] == 1
    assert a["counts"]["artifact_grounded"] == 1
    assert a["has_executable_candidate"] is True
    assert a["weak"] is False
    assert len(a["steps"]) == 4
    assert all("reason" in s for s in a["steps"])


def test_weak_plan_has_no_artifact_grounded_step() -> None:
    a = assess_plan_steps(["Run a load test.", "Instrument the service."])
    assert a["weak"] is True
    assert a["has_executable_candidate"] is False


def test_empty_plan_is_weak() -> None:
    a = assess_plan_steps([])
    assert a["weak"] is True
    assert a["steps_total"] == 0


def test_summarize_plans_aggregates() -> None:
    hyps = [
        {"verification_plan": ["Inspect the migration for idx_x.",
                               "Deploy prior version."]},
        {"verification_plan": ["Run a load test."]},
        {"verification_plan": []},
        "not-a-dict",
    ]
    s = summarize_plans(hyps)
    assert s["hypotheses_assessed"] == 3
    assert s["steps_total"] == 3
    assert s["counts"]["artifact_grounded"] == 1
    assert s["counts"]["operational"] == 2
    assert s["weak_hypotheses"] == 2
    assert s["artifact_grounded_ratio"] == round(1 / 3, 4)


def test_falsification_criteria_not_classified() -> None:
    # Only verification_plan is assessed; falsification criteria are
    # observational by design and must not be flagged as plan steps.
    h = {"verification_plan": ["Inspect the migration for idx_x."],
         "falsification_criteria": ["Run a load test and observe failures."]}
    s = summarize_plans([h])
    assert s["steps_total"] == 1
    assert s["counts"]["operational"] == 0
    assert s["weak_hypotheses"] == 0


# ---------------------------------------------------------------------------
# eval/quality.py integration
# ---------------------------------------------------------------------------

def _mk_result(hypotheses: list) -> Dict[str, Any]:
    return {
        "incident_id": INC_01,
        "pipeline_status": "COMPLETED",
        "stages": {
            "hypotheses": {"status": "SUCCEEDED",
                           "output": {"hypotheses": hypotheses}},
        },
    }


def test_incident_quality_includes_plan_quality() -> None:
    result = _mk_result([
        {"hypothesis_id": "HYP-001", "claim": "c", "evidence_ids": [],
         "verification_plan": ["Inspect the migration for idx_x.",
                               "Deploy the prior version."]},
        {"hypothesis_id": "HYP-002", "claim": "c", "evidence_ids": [],
         "verification_plan": ["Run a load test."]},
    ])
    q = compute_incident_quality(result, INC_01, labels=None)
    pq = q["hypotheses"]["plan_quality"]
    assert pq["steps_total"] == 3
    assert pq["counts"]["artifact_grounded"] == 1
    assert pq["counts"]["operational"] == 2
    assert pq["weak_hypotheses"] == 1


def test_aggregate_quality_rolls_up_plan_quality() -> None:
    r1 = _mk_result([
        {"hypothesis_id": "H1", "claim": "c", "evidence_ids": [],
         "verification_plan": ["Inspect the migration for idx_x."]},
    ])
    r2 = _mk_result([
        {"hypothesis_id": "H1", "claim": "c", "evidence_ids": [],
         "verification_plan": ["Run a load test."]},
    ])
    q1 = compute_incident_quality(r1, INC_01, labels=None)
    q2 = compute_incident_quality(r2, "inc_02_cache_stampede", labels=None)
    agg = aggregate_quality([q1, q2])
    pq = agg["plan_quality"]
    assert pq["steps_total"] == 2
    assert pq["weak_hypotheses"] == 1
    assert pq["counts"]["artifact_grounded"] == 1
    assert pq["counts"]["operational"] == 1
    assert pq["artifact_grounded_ratio"] == 0.5


def test_quality_none_result_has_empty_plan_quality() -> None:
    q = compute_incident_quality(None, INC_01, labels=None)
    assert q["hypotheses"]["plan_quality"]["steps_total"] == 0


# ---------------------------------------------------------------------------
# Prompt regression — few-shot guidance must stay in the hypothesis prompt
# ---------------------------------------------------------------------------

def test_hypothesis_prompt_contains_plan_examples() -> None:
    import agents.hypothesis_engine as he
    assert any("VALID:" in r for r in he._HYPOTHESIS_RULES)
    assert any("INVALID:" in r for r in he._HYPOTHESIS_RULES)
    assert any("verification_plan" in r for r in he._HYPOTHESIS_RULES)
    # Fingerprint must reflect the rules actually sent to the model.
    assert he.hypothesis_prompt_fingerprint()
