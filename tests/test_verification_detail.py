"""Tests for Mission 30 WP-M30.4: verification execution detail projection.

Covers ``core.domain.text_sanitize`` (secret redaction, path redaction,
length bounding) and the additive ``check_code_or_query`` /
``execution_output`` fields on verification checks in the investigation
result API.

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
    VerificationResult,
)
from core.domain.state import InvestigationState, StageResult
from core.domain.text_sanitize import (
    redact_secrets,
    sanitize_verification_text,
)
from core.persistence import PersistenceRepository


# ---------------------------------------------------------------------------
# 1. Sanitiser unit tests
# ---------------------------------------------------------------------------

def test_redact_api_keys():
    assert "sk-abc123XYZ" not in redact_secrets("key is sk-abc123XYZ ok")
    assert "[redacted]" in redact_secrets("key is sk-abc123XYZ ok")
    assert "gsk_abcdef123456" not in redact_secrets("gsk_abcdef123456")


def test_redact_bearer_token():
    out = redact_secrets("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig")
    assert "eyJhbGciOiJIUzI1NiJ9" not in out
    assert "Bearer" in out


def test_redact_database_url_credentials():
    out = redact_secrets("postgresql://admin:s3cret@db.internal:5432/app")
    assert "s3cret" not in out
    assert "db.internal" in out
    assert out.startswith("postgresql://[redacted]@")


def test_redact_env_style_secrets():
    out = redact_secrets('DB_PASSWORD="hunter2" retry_limit=5')
    assert "hunter2" not in out
    assert "DB_PASSWORD" in out
    # Non-secret key=value pairs survive untouched.
    assert "retry_limit=5" in out


def test_length_bounded_and_newlines_preserved():
    text = "line1\n" + "x" * 9000
    out = sanitize_verification_text(text, max_chars=500)
    assert out is not None
    assert len(out) <= 500
    assert "line1" in out
    assert "[truncated]" in out
    # Newlines are preserved for execution output.
    assert "\n" in out


def test_absolute_paths_redacted_posix_and_windows():
    out = sanitize_verification_text("read /etc/sentinel/config.yaml and C:\\srv\\app\\main.py")
    assert "/etc/sentinel/config.yaml" not in out
    assert "C:\\srv\\app\\main.py" not in out
    assert "[path_redacted]" in out


def test_ordinary_diagnostic_text_unchanged():
    text = "5 of 6 referenced evidence items grounded. service/app.py:42 verified."
    assert sanitize_verification_text(text) == text


def test_missing_and_malformed_input_safe():
    assert sanitize_verification_text(None) is None
    assert sanitize_verification_text("") is None
    assert sanitize_verification_text("   ") is None
    assert sanitize_verification_text(123) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. API projection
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


def _ver_rec(vid: str, hid: str, code: str, out: str) -> VerificationResult:
    return VerificationResult(
        verification_id=vid,
        hypothesis_id=hid,
        status="CONFIRMED",
        check_type="code_invariant",
        check_code_or_query=code,
        execution_output=out,
        verified_evidence_ids=["EV-LOG-001"],
        reasoning="check passed",
    )


def _state_with_checks() -> InvestigationState:
    state = InvestigationState(
        incident_id="inc_ver_detail",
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
            claim="claim",
            evidence_ids=["EV-LOG-001"],
            supporting_reasoning="r",
            falsification_criteria=["f"],
            verification_plan=["p"],
        )
    )
    state.stages["verification"] = StageResult(
        status=StageStatus.SUCCEEDED,
        output={"results": [{
            "hypothesis_id": "HYP-001",
            "verdict": "CONFIRMED",
            "confidence": 0.9,
            "reasoning": "verified",
            "checks": [
                {
                    "check_id": "CHK-001",
                    "description": "TTL invariant holds",
                    "result": "PASS",
                    "reference": "service/app.py:42",
                    "detail": "cache ttl = 3600",
                    "evidence": ["EV-LOG-001"],
                    "check_type": "code_invariant",
                    "discriminating": True,
                },
                {
                    "check_id": "CHK-002",
                    "description": "Unmatched check",
                    "result": "PASS",
                    "reference": None,
                    "detail": None,
                    "evidence": [],
                },
            ],
        }]},
    )
    # Normalised record matching the synthesised VER-HYP001-CHK001 id.
    state.verification_results.append(
        _ver_rec(
            "VER-HYP001-CHK001",
            "HYP-001",
            "assert cache_ttl == 3600  # api_key=sk-shouldberedacted123",
            "SELECT count(*) FROM sessions;\npassword=hunter2\nrows=0",
        )
    )
    return state


def test_api_check_exposes_sanitised_execution_detail():
    state = _state_with_checks()
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()

    checks = body["verification"][0]["checks"]
    assert len(checks) == 2
    chk1, chk2 = checks

    # Matched record: fields present and sanitised.
    assert chk1["check_code_or_query"] is not None
    assert "sk-shouldberedacted123" not in chk1["check_code_or_query"]
    assert "[redacted]" in chk1["check_code_or_query"]
    assert "SELECT count(*)" in chk1["execution_output"]
    assert "hunter2" not in chk1["execution_output"]
    assert "\n" in chk1["execution_output"]

    # Unmatched check: fields absent, existing fields unchanged.
    assert chk2["check_code_or_query"] is None
    assert chk2["execution_output"] is None
    assert chk2["check_id"] == "CHK-002"
    assert chk2["result"] == "PASS"


def test_api_check_detail_join_by_description_fallback():
    state = _state_with_checks()
    # Rename the normalised id and align its code text with the stage
    # check description so only the text fallback can match.
    rec = state.verification_results[0]
    rec.verification_id = "VER-CUSTOM-999"
    rec.check_code_or_query = "TTL invariant holds"
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    chk1 = body["verification"][0]["checks"][0]
    # Fallback join via (hypothesis_id, check_code_or_query == description).
    assert chk1["check_code_or_query"] == "TTL invariant holds"


def test_api_legacy_records_without_detail_records():
    state = InvestigationState(
        incident_id="inc_ver_legacy",
        status=IncidentStatus.COMPLETED,
        owner_user_id="legacy",
    )
    state.stages["verification"] = StageResult(
        status=StageStatus.SUCCEEDED,
        output={"results": [{
            "hypothesis_id": "HYP-001",
            "verdict": "INCONCLUSIVE",
            "confidence": 0.2,
            "reasoning": "weak",
            "checks": [{
                "check_id": "CHK-001",
                "description": "grounding",
                "result": "INCONCLUSIVE",
                "reference": None,
                "detail": None,
                "evidence": [],
            }],
        }]},
    )
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    chk = body["verification"][0]["checks"][0]
    assert chk["check_code_or_query"] is None
    assert chk["execution_output"] is None


def test_api_result_contract_additive_only():
    """Existing check fields remain; new fields are additive."""
    state = _state_with_checks()
    client = _client(_MockRepository({state.incident_id: state}))
    body = client.get(f"/investigations/{state.incident_id}/result").json()
    chk = body["verification"][0]["checks"][0]
    for key in ("check_id", "description", "result", "reference", "detail",
                "evidence_ids", "check_type", "discriminating"):
        assert key in chk
