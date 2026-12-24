"""Tests for Mission 30 WP-M30.3: deterministic proposal conflict detection.

Covers ``core.domain.proposal_conflicts.detect_proposal_relationships`` —
explicit parameter conflicts, retry-policy/back-off incompatibility, file
overlap, causal-role context, shared-context "related" classification,
determinism and malformed-input safety — plus the additive
``proposal_relationships`` API projection.

No LLM calls, no Groq, no network, no database.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pytest
from starlette.testclient import TestClient

from api.app import create_app
from api.routes import _ACTIVE_INVESTIGATIONS, _ACTIVE_LOCK
from core.domain.models import (
    Hypothesis,
    IncidentStatus,
    LogEvidenceItem,
    StageStatus,
)
from core.domain.proposal_conflicts import (
    CLASSIFICATION_CONFLICT,
    CLASSIFICATION_POSSIBLE_CONFLICT,
    CLASSIFICATION_RELATED,
    detect_proposal_relationships,
)
from core.domain.state import InvestigationState, StageResult
from core.persistence import PersistenceRepository


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _prop(
    pid: str,
    hyp: str = "HYP-001",
    *,
    summary: str = "Fix the thing.",
    rationale: str = "Because it is broken.",
    file: str = "service/app.py",
    start: Optional[int] = None,
    end: Optional[int] = None,
    evidence: Optional[List[str]] = None,
    change_desc: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "proposal_id": pid,
        "hypothesis_id": hyp,
        "incident_id": "inc_t",
        "summary": summary,
        "rationale": rationale,
        "expected_effect": "It works.",
        "rollback_plan": "Revert.",
        "validation_plan": ["test"],
        "evidence_ids": evidence if evidence is not None else ["EV-001"],
        "patch": "",
        "changes": [
            {
                "file": file,
                "description": change_desc or "edit",
                "before": "old",
                "after": "new",
                "start_line": start,
                "end_line": end,
            }
        ],
    }


def _rels(props, hyps=None, vers=None):
    return detect_proposal_relationships(props, hypotheses=hyps, verification_results=vers)


def _only(rels):
    assert len(rels) == 1, rels
    return rels[0]


# ---------------------------------------------------------------------------
# 1. Explicit parameter conflicts
# ---------------------------------------------------------------------------

def test_retry_limit_conflict():
    a = _prop("FIX-001", summary="Set retry limit to 2 for upstream calls.")
    b = _prop("FIX-002", summary="Set retry limit to 5 for upstream calls.")
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_CONFLICT
    assert "retry_limit" in rel["affected_parameters"]
    assert rel["human_review_required"] is True
    assert rel["relationship_id"] == "rel-FIX-001-FIX-002"
    assert rel["proposal_ids"] == ["FIX-001", "FIX-002"]


def test_same_retry_limit_no_conflict():
    a = _prop("FIX-001", summary="Set retry limit to 3.")
    b = _prop("FIX-002", hyp="HYP-002", file="other/file.py",
              summary="Set retry limit to 3.", evidence=["EV-002"])
    assert _rels([a, b]) == []


def test_unrelated_parameters_no_conflict():
    a = _prop("FIX-001", file="a.py", summary="Set retry limit to 2.")
    b = _prop("FIX-002", hyp="HYP-002", file="b.py",
              summary="Increase timeout to 30 seconds.", evidence=["EV-002"])
    assert _rels([a, b]) == []


def test_timeout_conflict():
    a = _prop("FIX-001", file="a.py", summary="Reduce timeout to 10 seconds.")
    b = _prop("FIX-002", file="b.py", summary="Increase timeout to 60 seconds.")
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_CONFLICT
    assert "timeout" in rel["affected_parameters"]


def test_missing_parameter_data_safe():
    a = _prop("FIX-001", file="a.py", summary="Improve error handling.")
    b = _prop("FIX-002", hyp="HYP-002", file="b.py",
              summary="Add metrics.", evidence=["EV-002"])
    assert _rels([a, b]) == []


def test_malformed_proposals_skipped():
    assert _rels([None, "junk", {"no_id": 1}, _prop("FIX-001", file="a.py"),
                  _prop("FIX-002", file="a.py")]) != []
    # Single valid proposal → no pairs.
    assert _rels([_prop("FIX-001")]) == []
    assert _rels([]) == []
    assert _rels(None) == []


# ---------------------------------------------------------------------------
# 2. Retry-policy / back-off conflicts
# ---------------------------------------------------------------------------

def test_fixed_vs_exponential_backoff_conflict():
    a = _prop(
        "FIX-001", file="net/retry.py",
        summary="Use a fixed 500ms back-off between retries.",
    )
    b = _prop(
        "FIX-002", file="cfg/retry.yaml",
        summary="Switch to exponential back-off with jitter for retries.",
    )
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_CONFLICT
    assert "backoff_strategy" in rel["affected_parameters"]


def test_same_backoff_strategy_no_param_conflict():
    a = _prop("FIX-001", file="a.py", summary="Keep exponential back-off.")
    b = _prop("FIX-002", hyp="HYP-002", file="b.py",
              summary="Retain exponential back-off policy.", evidence=["EV-002"])
    # Same strategy value → no parameter conflict; different files → nothing.
    assert _rels([a, b]) == []


def test_jitter_enabled_vs_disabled_conflict():
    a = _prop("FIX-001", file="a.py",
              summary="Enable jitter on the retry back-off.")
    b = _prop("FIX-002", file="b.py",
              summary="Disable jitter on the retry back-off.")
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_CONFLICT
    assert "jitter" in rel["affected_parameters"]


def test_ambiguous_prose_is_conservative():
    a = _prop("FIX-001", file="a.py", summary="Tweak the retry behaviour.")
    b = _prop("FIX-002", hyp="HYP-002", file="b.py",
              summary="Adjust backoff handling.", evidence=["EV-002"])
    # "backoff" alone without a strategy word → no parameter signal.
    assert _rels([a, b]) == []


# ---------------------------------------------------------------------------
# 3. File overlap
# ---------------------------------------------------------------------------

def test_same_file_overlapping_lines_possible_conflict():
    a = _prop("FIX-001", file="svc/cache.py", start=10, end=20)
    b = _prop("FIX-002", file="svc/cache.py", start=15, end=30)
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_POSSIBLE_CONFLICT
    assert rel["affected_files"] == ["svc/cache.py"]
    assert rel["human_review_required"] is True


def test_same_file_unknown_ranges_possible_conflict():
    a = _prop("FIX-001", file="svc/cache.py")
    b = _prop("FIX-002", file="svc/cache.py")
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_POSSIBLE_CONFLICT


def test_same_file_disjoint_lines_still_flagged_for_review():
    a = _prop("FIX-001", file="svc/cache.py", start=1, end=5)
    b = _prop("FIX-002", file="svc/cache.py", start=50, end=60)
    rel = _only(_rels([a, b]))
    # Same file is meaningful overlap even without line intersection.
    assert rel["classification"] == CLASSIFICATION_POSSIBLE_CONFLICT


def test_different_files_no_relationship():
    a = _prop("FIX-001", hyp="HYP-001", file="a.py")
    b = _prop("FIX-002", hyp="HYP-002", file="b.py",
              evidence=["EV-002"])
    assert _rels([a, b], hyps=[
        {"hypothesis_id": "HYP-001", "causal_role": "root_cause"},
        {"hypothesis_id": "HYP-002", "causal_role": "contributing_factor"},
    ], vers=[
        {"hypothesis_id": "HYP-001", "verdict": "CONFIRMED"},
        {"hypothesis_id": "HYP-002", "verdict": "CONFIRMED"},
    ]) == []


def test_duplicate_file_reference_deduped():
    a = _prop("FIX-001", file="svc/cache.py")
    b = _prop("FIX-002", file="svc/cache.py")
    rel = _only(_rels([a, b]))
    assert rel["affected_files"] == ["svc/cache.py"]


# ---------------------------------------------------------------------------
# 4. Causal context
# ---------------------------------------------------------------------------

def _hyps():
    return [
        {"hypothesis_id": "HYP-001", "causal_role": "root_cause"},
        {"hypothesis_id": "HYP-002", "causal_role": "symptom"},
        {"hypothesis_id": "HYP-003", "causal_role": "root_cause"},
    ]


def _vers():
    return [
        {"hypothesis_id": "HYP-001", "verdict": "CONFIRMED"},
        {"hypothesis_id": "HYP-002", "verdict": "INCONCLUSIVE"},
        {"hypothesis_id": "HYP-003", "verdict": "REJECTED"},
    ]


def test_confirmed_root_vs_symptom_possible_conflict():
    a = _prop("FIX-001", hyp="HYP-001", file="a.py")
    b = _prop("FIX-002", hyp="HYP-002", file="b.py")
    rel = _only(_rels([a, b], hyps=_hyps(), vers=_vers()))
    assert rel["classification"] == CLASSIFICATION_POSSIBLE_CONFLICT
    assert any("symptom" in r for r in rel["reasons"])


def test_rejected_root_cause_no_causal_warning():
    a = _prop("FIX-001", hyp="HYP-003", file="a.py", evidence=["EV-003"])
    b = _prop("FIX-002", hyp="HYP-002", file="b.py", evidence=["EV-002"])
    # HYP-003 root_cause is REJECTED → not a confirmed root cause.
    assert _rels([a, b], hyps=_hyps(), vers=_vers()) == []


def test_missing_causal_metadata_no_inference():
    a = _prop("FIX-001", hyp="HYP-001", file="a.py", evidence=["EV-001"])
    b = _prop("FIX-002", hyp="HYP-002", file="b.py", evidence=["EV-002"])
    assert _rels([a, b]) == []


def test_shared_hypothesis_is_related_not_conflict():
    a = _prop("FIX-001", hyp="HYP-001", file="a.py")
    b = _prop("FIX-002", hyp="HYP-001", file="b.py")
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_RELATED
    assert rel["human_review_required"] is False
    assert any("same hypothesis" in r for r in rel["reasons"])


def test_shared_evidence_is_related():
    a = _prop("FIX-001", hyp="HYP-001", file="a.py", evidence=["EV-001", "EV-009"])
    b = _prop("FIX-002", hyp="HYP-002", file="b.py", evidence=["EV-009"])
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_RELATED
    assert any("EV-009" in r for r in rel["reasons"])


def test_shared_context_does_not_hide_real_conflict():
    a = _prop("FIX-001", hyp="HYP-001", file="a.py",
              summary="Set retry limit to 2.")
    b = _prop("FIX-002", hyp="HYP-001", file="b.py",
              summary="Set retry limit to 5.")
    rel = _only(_rels([a, b]))
    assert rel["classification"] == CLASSIFICATION_CONFLICT
    # Shared-hypothesis context is still reported alongside the conflict.
    assert any("same hypothesis" in r for r in rel["reasons"])


# ---------------------------------------------------------------------------
# 5. Determinism & projection shape
# ---------------------------------------------------------------------------

def test_relationship_ids_stable_and_pairs_deduplicated():
    props = [
        _prop("FIX-001", file="a.py"),
        _prop("FIX-002", file="a.py"),
        _prop("FIX-003", file="a.py"),
    ]
    rels = _rels(props)
    ids = [r["relationship_id"] for r in rels]
    assert ids == sorted(ids) or len(set(ids)) == len(ids)
    # Three proposals on one file → three pairs, each unique.
    assert len(rels) == 3
    assert len({r["relationship_id"] for r in rels}) == 3
    # Re-run → identical output.
    assert _rels(props) == rels


def test_domain_objects_accepted():
    """Detector accepts pydantic domain objects, not only dicts."""
    from core.domain.models import FixProposal

    def _fp(pid, summary):
        return FixProposal(
            proposal_id=pid, hypothesis_id="HYP-001", incident_id="inc_t",
            summary=summary, rationale="r", expected_effect="e",
            rollback_plan="rb", validation_plan=["v"],
            evidence_ids=["EV-001"],
            changes=[{"file": "a.py", "description": "d",
                      "before": "x", "after": "y"}],
        )

    rels = _rels([
        _fp("FIX-001", "Set retry limit to 2."),
        _fp("FIX-002", "Set retry limit to 5."),
    ])
    assert _only(rels)["classification"] == CLASSIFICATION_CONFLICT


# ---------------------------------------------------------------------------
# 6. API projection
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


def _state_with_proposals() -> InvestigationState:
    state = InvestigationState(
        incident_id="inc_conflicts",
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
            excerpt="retry storm",
        )
    )
    state.add_hypotheses(
        Hypothesis(
            hypothesis_id="HYP-001",
            claim="retry policy mismatch",
            evidence_ids=["EV-LOG-001"],
            supporting_reasoning="r",
            falsification_criteria=["f"],
            verification_plan=["p"],
            causal_role="root_cause",
        )
    )
    state.add_proposals([
        _prop("FIX-001", summary="Set retry limit to 2 with fixed back-off."),
        _prop("FIX-002", summary="Set retry limit to 5 with exponential back-off."),
    ])
    return state


def test_api_result_exposes_proposal_relationships():
    state = _state_with_proposals()
    client = _client(_MockRepository({state.incident_id: state}))
    resp = client.get(f"/investigations/{state.incident_id}/result")
    assert resp.status_code == 200
    body = resp.json()

    rels = body["proposal_relationships"]
    assert len(rels) == 1
    rel = rels[0]
    assert rel["classification"] == "conflict"
    assert rel["proposal_ids"] == ["FIX-001", "FIX-002"]
    assert "retry_limit" in rel["affected_parameters"]
    assert rel["human_review_required"] is True
    # Original proposals remain independently present and unchanged.
    assert len(body["proposals"]) == 2
    # Relationship is advisory: no proposal status was mutated.
    assert all(p["status"] in (None, "PROPOSED") for p in body["proposals"])


def test_api_result_legacy_no_relationships():
    state = InvestigationState(
        incident_id="inc_no_rels",
        status=IncidentStatus.COMPLETED,
        owner_user_id="legacy",
    )
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    assert body["proposal_relationships"] == []


def test_api_result_single_proposal_no_relationships():
    state = _state_with_proposals()
    state.proposals = state.proposals[:1]
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    assert body["proposal_relationships"] == []
