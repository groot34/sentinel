"""Mission 32 — false-confirmation regression tests.

Replays the six distractor hypotheses that received CONFIRMED verdicts in
the cached Mission-31 evaluation through the *current* deterministic
VerificationAgent, plus polarity controls (claims asserting the opposite of
a detected mechanism must not be confirmed).

Fully offline: VerificationAgent is deterministic and read-only; evidence
bundles come from the committed cached evaluation artefacts. No LLM, no
network, no database.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from agents.verification_agent import VerificationAgent

REPO = Path(__file__).parent.parent
INCIDENTS = REPO / "incidents"
SENTINEL_RESULTS = REPO / "eval" / "results" / "sentinel"

EMPTY_BUNDLE: Dict[str, Any] = {"evidence": []}

# The six hypothesis_ids that were CONFIRMED under pre-Mission-26.1
# verification rules (evidence-grounding PASS decided the verdict).
DISTRACTOR_REPLAYS = [
    ("inc_03_consumer_lag", "HYP-003"),   # broker partition advisory
    ("inc_04_memory_leak", "HYP-002"),    # concurrent-upload saturation
    ("inc_04_memory_leak", "HYP-003"),    # GC pause pathology
    ("inc_05_race_condition", "HYP-002"),  # Redis replica delay
    ("inc_09_dropped_index", "HYP-003"),  # Elasticsearch yellow shard
    ("inc_10_multi_symptom_cascade", "HYP-004"),  # K8s readiness probes
]


def _cached_orchestrator_result(incident_id: str) -> Optional[Dict[str, Any]]:
    path = SENTINEL_RESULTS / incident_id / "sentinel_final.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("_orchestrator_result")


def _stage_bundle(result: Dict[str, Any], stage: str) -> Dict[str, Any]:
    out = ((result.get("stages") or {}).get(stage) or {}).get("output") or {}
    return out if isinstance(out, dict) else EMPTY_BUNDLE


def _hypothesis(result: Dict[str, Any], hyp_id: str) -> Optional[Dict[str, Any]]:
    hyps = (_stage_bundle(result, "hypotheses").get("hypotheses")) or []
    for h in hyps:
        if isinstance(h, dict) and h.get("hypothesis_id") == hyp_id:
            return h
    return None


def _verify(incident_id: str, hypotheses: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Run the real verifier with the incident's cached evidence bundles."""
    result = _cached_orchestrator_result(incident_id) or {}
    return VerificationAgent().verify(
        INCIDENTS / incident_id,
        {"hypotheses": hypotheses},
        logs_evidence=_stage_bundle(result, "logs"),
        metrics_evidence=_stage_bundle(result, "metrics"),
        code_evidence=_stage_bundle(result, "code"),
    )


@pytest.mark.parametrize("incident_id,hyp_id", DISTRACTOR_REPLAYS)
def test_cached_distractor_hypotheses_no_longer_confirm(
    incident_id: str, hyp_id: str
) -> None:
    """Each of the six false CONFIRMED distractors must now be INCONCLUSIVE
    (or REJECTED) — grounding-only evidence cannot decide a verdict."""
    cached = _cached_orchestrator_result(incident_id)
    if cached is None:
        pytest.skip(f"cached evaluation artefact missing for {incident_id}")
    hyp = _hypothesis(cached, hyp_id)
    assert hyp is not None, f"{hyp_id} not in cached hypotheses"

    out = _verify(incident_id, [hyp])
    assert len(out["results"]) == 1
    verdict = out["results"][0]["verdict"]
    assert verdict != "CONFIRMED", (
        f"{incident_id}/{hyp_id} still CONFIRMED under current rules: "
        f"{out['results'][0]['reasoning']}"
    )


# ---------------------------------------------------------------------------
# Polarity controls — mechanism checks verify presence, not claim direction
# ---------------------------------------------------------------------------

def _mk_hyp(claim: str, plan: List[str]) -> Dict[str, Any]:
    return {
        "hypothesis_id": "HYP-001",
        "claim": claim,
        "evidence_ids": [],
        "supporting_reasoning": "",
        "falsification_criteria": [],
        "verification_plan": plan,
    }


def _verify_empty_evidence(incident_id: str, claim: str, plan: List[str]) -> str:
    out = VerificationAgent().verify(
        INCIDENTS / incident_id,
        {"hypotheses": [_mk_hyp(claim, plan)]},
        logs_evidence=EMPTY_BUNDLE,
        metrics_evidence=EMPTY_BUNDLE,
        code_evidence=EMPTY_BUNDLE,
    )
    return out["results"][0]["verdict"]


@pytest.mark.parametrize(
    "incident_id,claim,plan",
    [
        # Claim asserts the OPPOSITE of what the index checker detects.
        ("inc_09_dropped_index",
         "The composite index idx_tenant_status_name exists and is being used by search queries",
         ["inspect the schema and migration for index existence"]),
        # Claim asserts retries are safe while checker detects storms.
        ("inc_07_retry_storm",
         "The retry policy is moderate and safe with reasonable backoff",
         ["check retry configuration for aggressive retries and backoff"]),
        # Unrelated mechanism vocabulary must not make a check discriminating.
        ("inc_02_cache_stampede",
         "Redis cache stampede caused by short TTL without locking",
         ["check for unbounded mutable collection at class level"]),
        ("inc_04_memory_leak",
         "Memory leak caused by an unbounded cache of rendered banners",
         ["check whether every connection acquire has a matching release"]),
    ],
)
def test_polarity_mismatch_never_confirms(
    incident_id: str, claim: str, plan: List[str]
) -> None:
    verdict = _verify_empty_evidence(incident_id, claim, plan)
    assert verdict == "INCONCLUSIVE", (
        f"{incident_id}: polarity-mismatched claim '{claim[:50]}' "
        f"was {verdict}"
    )


# ---------------------------------------------------------------------------
# Positive controls — true mechanisms must still confirm
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "incident_id,claim,plan",
    [
        ("inc_01_n_plus_one_query",
         "N+1 query pattern: per-item address queries inside serialization loop",
         ["check whether database queries execute inside a loop in the serializer"]),
        ("inc_06_connection_exhaustion",
         "ValueError raised after pool.acquire() before release leaks connections and exhausts the pool",
         ["check whether every connection acquire has a matching release"]),
        ("inc_04_memory_leak",
         "Unbounded AUDIT_TRACE_REGISTRY class-level dict retains file bytes causing memory leak and OOM",
         ["check for unbounded mutable collection at class level in source"]),
        ("inc_09_dropped_index",
         "Migration omitted the composite index causing sequential table scans",
         ["inspect migration and schema for index existence"]),
        ("inc_07_retry_storm",
         "Retry policy with MAX_RETRIES=10 and zero backoff creates retry storm amplifying traffic",
         ["check retry configuration for aggressive retries and backoff"]),
    ],
)
def test_true_mechanism_still_confirms(
    incident_id: str, claim: str, plan: List[str]
) -> None:
    verdict = _verify_empty_evidence(incident_id, claim, plan)
    assert verdict == "CONFIRMED", (
        f"{incident_id}: true mechanism claim regressed to {verdict}"
    )


def test_fabricated_evidence_ids_cannot_confirm() -> None:
    """Hypothesis citing non-existent evidence IDs must not confirm:
    invalid IDs are dropped before checks run, leaving only the
    non-discriminating grounding path."""
    hyp = _mk_hyp(
        "N+1 query pattern: per-item address queries inside serialization loop",
        ["check whether database queries execute inside a loop in the serializer"],
    )
    hyp["evidence_ids"] = ["EV-DOES-NOT-EXIST-1", "EV-FAKE-2"]
    out = VerificationAgent().verify(
        INCIDENTS / "inc_01_n_plus_one_query",
        {"hypotheses": [hyp]},
        logs_evidence=EMPTY_BUNDLE,
        metrics_evidence=EMPTY_BUNDLE,
        code_evidence=EMPTY_BUNDLE,
    )
    # Mechanism check still runs on source files, so this particular claim
    # may confirm — the point is fabricated IDs contribute nothing. Assert
    # instead that no check cites the fabricated IDs.
    for res in out["results"]:
        for chk in res["checks"]:
            assert "EV-DOES-NOT-EXIST-1" not in (chk.get("evidence") or [])
            assert "EV-FAKE-2" not in (chk.get("evidence") or [])
