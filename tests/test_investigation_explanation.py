"""Tests for Mission 30 WP-M30.1: explanation & certainty projection.

Covers:
 1. Shared root-cause selection (``core.domain.explanation.select_root_cause``)
    — CONFIRMED root_cause-role preference, rejected/inconclusive exclusion,
    symptom/contributing-factor non-promotion, legacy fallback, malformed
    input safety, deterministic multi-candidate ordering, and parity with the
    evaluation harness wrapper.
 2. ``build_explanation`` certainty grouping and unresolved questions.
 3. ``project_knowledge_references`` — RAG on/off, dedup, malformed markers.
 4. API projection: causal_role + knowledge_references on hypotheses,
    explanation + knowledge_references on the result response, ownership and
    auth behaviour unchanged, no internal state leakage.

No LLM calls, no Groq, no network, no database.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from starlette.testclient import TestClient

from api.app import create_app
from api.routes import _ACTIVE_INVESTIGATIONS, _ACTIVE_LOCK
from core.domain.explanation import (
    build_explanation,
    causal_role_of,
    project_knowledge_references,
    select_root_cause,
)
from core.domain.models import (
    Hypothesis,
    IncidentStatus,
    LogEvidenceItem,
    StageStatus,
)
from core.domain.state import InvestigationState, StageResult
from core.persistence import PersistenceRepository


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _hyp(hid: str, claim: str, role: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    h: Dict[str, Any] = {
        "hypothesis_id": hid,
        "claim": claim,
        "evidence_ids": ["EV-001"],
        "supporting_reasoning": "because",
        "falsification_criteria": ["f"],
        "verification_plan": ["p"],
    }
    if role is not None:
        h["causal_role"] = role
    h.update(extra)
    return h


def _ver(hid: str, verdict: str, confidence: float = 0.5, reasoning: str = "") -> Dict[str, Any]:
    return {
        "hypothesis_id": hid,
        "verdict": verdict,
        "confidence": confidence,
        "reasoning": reasoning,
        "checks": [],
    }


# ---------------------------------------------------------------------------
# 1. select_root_cause
# ---------------------------------------------------------------------------

def test_root_cause_selects_confirmed_root_cause_role():
    hyps = [
        _hyp("HYP-001", "symptom claim", "symptom"),
        _hyp("HYP-002", "root claim", "root_cause"),
    ]
    vers = [_ver("HYP-001", "CONFIRMED", 0.9), _ver("HYP-002", "CONFIRMED", 0.6)]
    sel = select_root_cause(hyps, vers)
    assert sel is not None
    assert sel["hypothesis_id"] == "HYP-002"
    assert sel["claim"] == "root claim"
    assert sel["verdict"] == "CONFIRMED"
    assert sel["causal_role"] == "root_cause"
    assert sel["text"] == "root claim"


def test_root_cause_rejected_and_inconclusive_not_selected():
    hyps = [
        _hyp("HYP-001", "rejected root", "root_cause"),
        _hyp("HYP-002", "inconclusive root", "root_cause"),
        _hyp("HYP-003", "confirmed plain", None),
    ]
    vers = [
        _ver("HYP-001", "REJECTED", 0.99),
        _ver("HYP-002", "INCONCLUSIVE", 0.99),
        _ver("HYP-003", "CONFIRMED", 0.1),
    ]
    sel = select_root_cause(hyps, vers)
    assert sel is not None
    assert sel["hypothesis_id"] == "HYP-003"


def test_root_cause_symptom_and_contributing_not_promoted():
    hyps = [
        _hyp("HYP-001", "symptom", "symptom"),
        _hyp("HYP-002", "factor", "contributing_factor"),
    ]
    vers = [_ver("HYP-001", "CONFIRMED", 0.9), _ver("HYP-002", "CONFIRMED", 0.8)]
    sel = select_root_cause(hyps, vers)
    # No root_cause label → legacy fallback picks highest-confidence CONFIRMED
    # (HYP-001). The role is still reported, never hidden.
    assert sel is not None
    assert sel["hypothesis_id"] == "HYP-001"
    assert sel["causal_role"] == "symptom"


def test_root_cause_legacy_fallback_without_roles():
    hyps = [_hyp("HYP-001", "symptom claim"), _hyp("HYP-002", "root claim")]
    vers = [_ver("HYP-001", "CONFIRMED", 0.9), _ver("HYP-002", "CONFIRMED", 0.6)]
    sel = select_root_cause(hyps, vers)
    assert sel is not None
    assert sel["text"] == "symptom claim"


def test_root_cause_malformed_inputs_safe():
    assert select_root_cause(None, None) is None
    assert select_root_cause([], []) is None
    # Hypothesis without usable id/claim and no results → None, never raises.
    assert select_root_cause([{"no_id": True}], []) is None
    sel = select_root_cause(
        [{"hypothesis_id": "HYP-001", "claim": "c", "causal_role": 123}],
        [{"hypothesis_id": "HYP-001", "verdict": "CONFIRMED", "confidence": "bad"}],
    )
    assert sel is not None
    assert sel["causal_role"] == "unlabeled"


def test_root_cause_multiple_candidates_deterministic():
    hyps = [
        _hyp("HYP-001", "first", "root_cause"),
        _hyp("HYP-002", "second", "root_cause"),
        _hyp("HYP-003", "third", "root_cause"),
    ]
    vers = [
        _ver("HYP-001", "CONFIRMED", 0.5),
        _ver("HYP-002", "CONFIRMED", 0.7),
        _ver("HYP-003", "CONFIRMED", 0.7),  # tie → first max wins (HYP-002)
    ]
    sel = select_root_cause(hyps, vers)
    assert sel is not None
    assert sel["hypothesis_id"] == "HYP-002"


def test_root_cause_eval_wrapper_parity():
    """eval/run_sentinel_eval._extract_sentinel_root_cause delegates to the
    shared function and returns identical strings."""
    from eval.run_sentinel_eval import _extract_sentinel_root_cause

    orch = {
        "stages": {
            "hypotheses": {"output": {"hypotheses": [
                {"hypothesis_id": "HYP-001", "claim": "connection pool leaked",
                 "causal_role": "symptom"},
                {"hypothesis_id": "HYP-002",
                 "claim": "dropped composite index caused table scans",
                 "causal_role": "root_cause"},
            ]}},
            "verification": {"output": {"results": [
                {"hypothesis_id": "HYP-001", "verdict": "CONFIRMED",
                 "confidence": 0.9},
                {"hypothesis_id": "HYP-002", "verdict": "CONFIRMED",
                 "confidence": 0.6},
            ]}},
        }
    }
    assert _extract_sentinel_root_cause(orch) == (
        "dropped composite index caused table scans"
    )
    # Empty result contract preserved.
    assert _extract_sentinel_root_cause({"stages": {}}) == ""


def test_root_cause_fallback_text_uses_reasoning_when_hypothesis_unknown():
    sel = select_root_cause(
        [],
        [{"hypothesis_id": "HYP-999", "verdict": "CONFIRMED",
          "confidence": 0.5, "reasoning": "orphan reasoning"}],
    )
    assert sel is not None
    assert sel["text"] == "orphan reasoning"


# ---------------------------------------------------------------------------
# 2. causal_role_of
# ---------------------------------------------------------------------------

def test_causal_role_of_validates():
    assert causal_role_of({"causal_role": "root_cause"}) == "root_cause"
    assert causal_role_of({"causal_role": "symptom"}) == "symptom"
    assert causal_role_of({"causal_role": "bogus"}) == "unlabeled"
    assert causal_role_of({"causal_role": 42}) == "unlabeled"
    assert causal_role_of({}) == "unlabeled"
    assert causal_role_of(None) == "unlabeled"


def test_causal_role_of_pydantic_extra():
    h = Hypothesis(
        hypothesis_id="HYP-001",
        claim="c",
        evidence_ids=["EV-001"],
        supporting_reasoning="r",
        falsification_criteria=["f"],
        verification_plan=["p"],
        causal_role="contributing_factor",
    )
    assert causal_role_of(h) == "contributing_factor"


# ---------------------------------------------------------------------------
# 3. build_explanation
# ---------------------------------------------------------------------------

def test_explanation_groups_and_unresolved():
    hyps = [
        _hyp("HYP-001", "confirmed root", "root_cause"),
        _hyp("HYP-002", "confirmed symptom", "symptom"),
        _hyp("HYP-003", "maybe factor", "contributing_factor"),
        _hyp("HYP-004", "dead end", None),
        _hyp("HYP-005", "never tested", "symptom"),
        _hyp("HYP-006", "missing evidence", None,
             evidence_ids=["EV-001", "EV-GHOST-9"]),
    ]
    vers = [
        _ver("HYP-001", "CONFIRMED", 0.9, "all checks pass"),
        _ver("HYP-002", "CONFIRMED", 0.8),
        _ver("HYP-003", "INCONCLUSIVE", 0.4, "insufficient data"),
        _ver("HYP-004", "REJECTED", 0.7, "check failed"),
        # HYP-005, HYP-006 have no verification result
    ]
    ex = build_explanation(hyps, vers, ["EV-001"], stages={"fix_proposals": "FAILED"})

    assert ex["root_cause"]["hypothesis_id"] == "HYP-001"
    assert ex["root_cause"]["verdict"] == "CONFIRMED"
    assert {i["hypothesis_id"] for i in ex["confirmed_findings"]} == {"HYP-001", "HYP-002"}
    assert [i["hypothesis_id"] for i in ex["likely_causes"]] == ["HYP-003"]
    assert [i["hypothesis_id"] for i in ex["symptoms"]] == ["HYP-002", "HYP-005"]
    assert [i["hypothesis_id"] for i in ex["rejected"]] == ["HYP-004"]
    assert ex["rejected"][0]["verification_reasoning"] == "check failed"

    kinds = {(q["kind"], q.get("hypothesis_id")) for q in ex["unresolved_questions"]}
    assert ("inconclusive_verification", "HYP-003") in kinds
    assert ("missing_verification", "HYP-005") in kinds
    assert ("missing_verification", "HYP-006") in kinds
    assert ("missing_evidence", "HYP-006") in kinds
    assert ("stage_incomplete", None) in kinds
    missing_ev = [q for q in ex["unresolved_questions"] if q["kind"] == "missing_evidence"]
    assert missing_ev[0]["evidence_ids"] == ["EV-GHOST-9"]


def test_explanation_no_confirmed_root_cause_is_none():
    hyps = [_hyp("HYP-001", "only rejected", "root_cause")]
    vers = [_ver("HYP-001", "REJECTED", 0.9)]
    ex = build_explanation(hyps, vers, ["EV-001"])
    # Fallback selection exists but is not CONFIRMED → never promoted.
    assert ex["root_cause"] is None
    assert [i["hypothesis_id"] for i in ex["rejected"]] == ["HYP-001"]


def test_explanation_empty_state_safe():
    ex = build_explanation([], [], [])
    assert ex["root_cause"] is None
    assert ex["confirmed_findings"] == []
    assert ex["unresolved_questions"] == []


def test_explanation_knowledge_references_stay_out_of_groups():
    """Hypothesis-level knowledge citations are advisory URIs, not evidence:
    they never appear as evidence_ids and are not copied into certainty
    groups (the dedicated knowledge_references projection carries them)."""
    hyps = [_hyp("HYP-001", "c", None, knowledge_references=["doc://runbook"])]
    ex = build_explanation(hyps, [], ["EV-001"])
    for group in ("confirmed_findings", "likely_causes", "contributing_factors",
                  "symptoms", "rejected"):
        for item in ex[group]:
            assert "knowledge_references" not in item
            assert all(e.startswith("EV-") for e in item["evidence_ids"])


# ---------------------------------------------------------------------------
# 4. project_knowledge_references
# ---------------------------------------------------------------------------

def test_knowledge_references_empty_when_rag_disabled():
    assert project_knowledge_references(None) == {
        "status": "none", "reason": None, "references": [],
    }
    assert project_knowledge_references({"status": "skipped", "reason": "no_query"})[
        "references"
    ] == []


def test_knowledge_references_projects_and_dedupes():
    marker = {
        "status": "ok",
        "query": "incident inc_01",
        "references": [
            {"source_id": "src-1", "uri": "doc://a", "content": "alpha",
             "repo_full_name": "o/r", "commit_sha": "abc", "evil_extra": "x"},
            {"source_id": "src-1", "uri": "doc://a", "content": "dup"},
            {"chunk_id": "chk-2", "uri": "doc://b", "source_type": "runbook",
             "heading_path": ["H1"], "start_line": 3, "end_line": 9},
            "not-a-dict",
            {"nested": {"bad": "object"}},
        ],
    }
    out = project_knowledge_references(marker)
    assert out["status"] == "ok"
    assert len(out["references"]) == 2
    first = out["references"][0]
    assert first["uri"] == "doc://a"
    assert first["repo_full_name"] == "o/r"
    assert "evil_extra" not in first
    assert "query" not in out  # query text is not projected
    assert out["references"][1]["heading_path"] == ["H1"]


def test_knowledge_references_malformed_marker_safe():
    for bad in ("str", 42, [], {"status": 5, "references": "nope"}, {"references": [None, 3]}):
        out = project_knowledge_references(bad)
        assert out["status"] in ("none", "unknown")
        assert isinstance(out["references"], list)


# ---------------------------------------------------------------------------
# 5. API projection
# ---------------------------------------------------------------------------

class _MockRepository(PersistenceRepository):
    def __init__(self, states: Optional[Dict[str, InvestigationState]] = None) -> None:
        self._states: Dict[str, InvestigationState] = states or {}

    def save(self, state: InvestigationState, events: Optional[Any] = None) -> None:
        self._states[state.incident_id] = state

    def load(self, investigation_id: str) -> Optional[InvestigationState]:
        return self._states.get(investigation_id)

    def exists(self, investigation_id: str) -> bool:
        return investigation_id in self._states

    def delete(self, investigation_id: str) -> None:
        self._states.pop(investigation_id, None)

    def list(self, owner_user_id=None) -> List[str]:
        return sorted(self._states.keys())

    @property
    def supports_event_history(self) -> bool:
        return False

    def list_events(self, investigation_id, limit=200, after_cursor=None):
        return []


@pytest.fixture(autouse=True)
def _clean_registry():
    with _ACTIVE_LOCK:
        _ACTIVE_INVESTIGATIONS.clear()
    yield
    with _ACTIVE_LOCK:
        _ACTIVE_INVESTIGATIONS.clear()


def _client(repo: PersistenceRepository) -> TestClient:
    return TestClient(create_app(repository=repo))


def _state_with_extras() -> InvestigationState:
    state = InvestigationState(
        incident_id="inc_m30",
        status=IncidentStatus.COMPLETED,
        owner_user_id="legacy",
    )
    state.started_at = "2026-01-01T00:00:00+00:00"
    state.completed_at = "2026-01-01T00:05:00+00:00"
    state.add_evidence(
        LogEvidenceItem(
            evidence_id="EV-LOG-001",
            reference="logs/app.log:1",
            type="error",
            excerpt="boom",
        )
    )
    state.add_hypotheses(
        Hypothesis(
            hypothesis_id="HYP-001",
            claim="root claim",
            evidence_ids=["EV-LOG-001"],
            supporting_reasoning="r",
            falsification_criteria=["f"],
            verification_plan=["p"],
            causal_role="root_cause",
            knowledge_references=["doc://runbook/a"],
        )
    )
    state.stages["hypotheses"] = StageResult(
        status=StageStatus.SUCCEEDED,
        output={"hypotheses": [
            {"hypothesis_id": "HYP-001", "claim": "root claim",
             "causal_role": "root_cause",
             "knowledge_references": ["doc://runbook/a"],
             "evidence_ids": ["EV-LOG-001"],
             "supporting_reasoning": "r",
             "falsification_criteria": ["f"],
             "verification_plan": ["p"]},
        ]},
    )
    state.stages["verification"] = StageResult(
        status=StageStatus.SUCCEEDED,
        output={"results": [
            {"hypothesis_id": "HYP-001", "verdict": "CONFIRMED",
             "confidence": 0.9, "reasoning": "verified", "checks": []},
        ]},
    )
    state.metadata["knowledge_references"] = {
        "status": "ok",
        "references": [
            {"source_id": "src-1", "uri": "doc://runbook/a",
             "source_type": "runbook", "content": "restart the worker"},
        ],
    }
    return state


def test_api_result_exposes_explanation_and_knowledge_references():
    state = _state_with_extras()
    client = _client(_MockRepository({state.incident_id: state}))
    resp = client.get(f"/investigations/{state.incident_id}/result")
    assert resp.status_code == 200
    body = resp.json()

    hyp = body["hypotheses"][0]
    assert hyp["causal_role"] == "root_cause"
    assert hyp["knowledge_references"] == ["doc://runbook/a"]
    assert hyp["verdict"] == "CONFIRMED"

    ex = body["explanation"]
    assert ex["root_cause"]["hypothesis_id"] == "HYP-001"
    assert ex["root_cause"]["causal_role"] == "root_cause"
    assert ex["root_cause"]["evidence_ids"] == ["EV-LOG-001"]
    assert [i["hypothesis_id"] for i in ex["confirmed_findings"]] == ["HYP-001"]

    kr = body["knowledge_references"]
    assert kr["status"] == "ok"
    assert kr["references"][0]["uri"] == "doc://runbook/a"
    # References are context, not evidence: no EV-* id is ever assigned.
    assert all(
        not str(r.get("uri", "")).startswith("EV-") for r in kr["references"]
    )
    # Internal marker fields are not leaked.
    assert "query" not in kr


def test_api_result_rag_disabled_returns_empty_knowledge():
    state = InvestigationState(
        incident_id="inc_rag_off", status=IncidentStatus.COMPLETED,
        owner_user_id="legacy",
    )
    state.add_hypotheses(
        Hypothesis(
            hypothesis_id="HYP-001", claim="c", evidence_ids=["EV-1"],
            supporting_reasoning="r", falsification_criteria=["f"],
            verification_plan=["p"],
        )
    )
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    assert body["knowledge_references"]["status"] == "none"
    assert body["knowledge_references"]["references"] == []
    assert body["hypotheses"][0]["causal_role"] == "unlabeled"
    assert body["hypotheses"][0]["knowledge_references"] == []
    assert body["explanation"]["root_cause"] is None


def test_api_result_legacy_hypothesis_without_stage_output():
    """Historical records: hypotheses exist only as domain objects (no
    hypotheses-stage output). Explanation still derives safely."""
    state = InvestigationState(
        incident_id="inc_legacy", status=IncidentStatus.COMPLETED,
        owner_user_id="legacy",
    )
    state.add_hypotheses(
        Hypothesis(
            hypothesis_id="HYP-001", claim="legacy claim",
            evidence_ids=["EV-LOG-001"], supporting_reasoning="r",
            falsification_criteria=["f"], verification_plan=["p"],
        )
    )
    state.stages["verification"] = StageResult(
        status=StageStatus.SUCCEEDED,
        output={"results": [
            {"hypothesis_id": "HYP-001", "verdict": "INCONCLUSIVE",
             "confidence": 0.3, "reasoning": "weak", "checks": []},
        ]},
    )
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    assert body["explanation"]["root_cause"] is None
    assert body["explanation"]["likely_causes"][0]["hypothesis_id"] == "HYP-001"
    assert any(
        q["kind"] == "inconclusive_verification"
        for q in body["explanation"]["unresolved_questions"]
    )


def test_api_result_incomplete_stage_surfaced():
    state = InvestigationState(
        incident_id="inc_partial", status=IncidentStatus.PARTIAL,
        owner_user_id="legacy",
    )
    state.stages["fix_proposals"] = StageResult(
        status=StageStatus.FAILED, error="rate limited",
    )
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    kinds = {q["kind"] for q in body["explanation"]["unresolved_questions"]}
    assert "stage_incomplete" in kinds


def test_api_existing_fields_unchanged():
    """Additive contract: pre-existing keys still present with same shape."""
    state = InvestigationState(
        incident_id="inc_compat", status=IncidentStatus.COMPLETED,
        owner_user_id="legacy",
    )
    state.add_hypotheses(
        Hypothesis(
            hypothesis_id="HYP-001", claim="c", evidence_ids=["EV-1"],
            supporting_reasoning="r", falsification_criteria=["f"],
            verification_plan=["p"],
        )
    )
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    for key in ("investigation_id", "status", "result_available", "hypotheses",
                "evidence", "verification", "proposals", "github_context",
                "github_association"):
        assert key in body
    assert body["github_context"] is None


def test_api_result_foreign_owner_returns_404():
    """Ownership isolation is unchanged: a result owned by another user is
    indistinguishable from a missing investigation."""
    state = _state_with_extras()
    state.owner_user_id = "alice"
    client = _client(_MockRepository({state.incident_id: state}))
    resp = client.get(f"/investigations/{state.incident_id}/result")
    assert resp.status_code == 404
