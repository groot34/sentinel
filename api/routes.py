"""Route definitions for Sentinel 2.0 API Layer."""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from agents.approval_gate import _build_approval_record
from agents.bundle_ingest import (
    DuplicateJsonKeyError,
    IncidentBusyError,
    IncidentConflictError,
    IngestionLimits,
    InvalidBundlePathError,
    MalformedRequestError,
    OverwriteUnsupportedError,
    PayloadTooLargeError,
    StorageUnavailableError,
    ingest_incident_bundle,
    load_ingestion_limits,
    parse_json_object_strict,
)
from agents.bundle_validator import InvalidIncidentBundleError, require_valid_incident_bundle
from agents.orchestrator import (
    GITHUB_ASSOCIATION_METADATA_KEY,
    GITHUB_CONTEXT_METADATA_KEY,
    GitHubContextSource,
    IncidentOrchestrator,
    _github_provenance,
)
from api.errors import (
    error_json_response,
    sanitize_error_message,
    sanitize_validation_error,
)
from api.identity import (
    current_user_id,
    owned_connection,
    owned_investigation,
    owner_matches,
    provision_user,
)
from api.models import (
    _SAFE_ID_REGEX,
    _PROPOSAL_ID_REGEX,
    _format_sse_event,
    _project_event_payload,
    AcceptedInvestigationResponse,
    ApprovalRecordResponse,
    ApprovalSnapshotIntegrityResponse,
    ApprovalSnapshotResponse,
    ConnectRepositoryRequest,
    CreateInvestigationRequest,
    CreateInvestigationResponse,
    DisconnectConnectionResponse,
    EvidenceResultResponse,
    EventHistoryItemResponse,
    EventHistoryResponse,
    ExplanationHypothesisResponse,
    FileChangeResponse,
    GetInvestigationResponse,
    GITHUB_DEFAULT_MAX_ITEMS,
    GITHUB_DEFAULT_PER_PAGE,
    GITHUB_MAX_MAX_ITEMS,
    GITHUB_MAX_PER_PAGE,
    GITHUB_PR_STATES,
    GitHubAssociationResponse,
    GitHubBranchResponse,
    GitHubCommitResponse,
    GitHubConnectionResponse,
    GitHubContextErrorResponse,
    GitHubContextResponse,
    GitHubIngestedFileResponse,
    GitHubKnowledgeIngestRequest,
    GitHubKnowledgeIngestResponse,
    GitHubProvenanceResponse,
    GitHubPullRequestResponse,
    GitHubSkippedFileResponse,
    HealthResponse,
    HypothesisResultResponse,
    IncidentBundleIngestRequest,
    IncidentBundleIngestResponse,
    IngestKnowledgeSourceRequest,
    InvestigationExplanationResponse,
    InvestigationResultResponse,
    InvestigationSummaryResponse,
    KnowledgeReferencesResponse,
    KnowledgeReferenceResponse,
    KnowledgeSearchRequest,
    KnowledgeSourceIngestionInfo,
    KnowledgeSourceProvenance,
    KnowledgeSourceSummaryResponse,
    ListBranchesResponse,
    ListConnectionsResponse,
    ListInvestigationsResponse,
    ListKnowledgeSourcesResponse,
    ListPullRequestsResponse,
    PREFER_ASYNC_HEADER_VALUE,
    ProposalRelationshipResponse,
    ProposalResultResponse,
    ReadinessResponse,
    StageSummaryResponse,
    SubmitApprovalRequest,
    SubmitApprovalResponse,
    UnresolvedQuestionResponse,
    VerificationCheckResponse,
    VerificationResultResponse,
    VerifyConnectionResponse,
)
from core.domain.explanation import (
    build_explanation,
    causal_role_of,
    project_knowledge_references,
)
from core.domain.proposal_conflicts import detect_proposal_relationships
from core.domain.text_sanitize import sanitize_verification_text
from core.domain.knowledge import (
    KNOWLEDGE_SOURCE_STATUSES,
    KNOWLEDGE_SOURCE_TYPES,
)
from core.domain.models import ApprovalRecord, IncidentStatus
from core.domain.state import InvestigationState
from core.knowledge.reference import KNOWLEDGE_REFERENCES_METADATA_KEY
from core.embeddings.errors import EmbeddingError
from core.knowledge.errors import (
    KnowledgeChunkLimitExceededError,
    KnowledgeError,
    KnowledgeDocumentTooLargeError,
    KnowledgeEmptyDocumentError,
    KnowledgeEncodingError,
    KnowledgeInputError,
    KnowledgeInvalidCharacterError,
    KnowledgeQuotaExceededError,
    KnowledgeRetrievalError,
    KnowledgeSourceDeletedError,
    KnowledgeUriError,
)
from core.approval_snapshots import (
    INTEGRITY_ALGORITHM,
    SnapshotIntegrityError,
    create_snapshot,
)
from starlette.background import BackgroundTask
from core.integrations.github_client import (
    GitHubAuthenticationError,
    GitHubClient,
    GitHubConfigurationError,
    GitHubError,
    GitHubInvalidResponseError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubUnavailableError,
    GitHubValidationError,
)
from core.integrations.repository_store import (
    STATUS_CONNECTED,
    STATUS_ERROR,
    DuplicateConnectionError,
    GitHubConnection,
    IntegrationStore,
    IntegrationStoreError,
)
from core.persistence import ConcurrencyError, PersistenceError, PersistenceRepository
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Process-local atomic active investigation registry
# ---------------------------------------------------------------------------
_ACTIVE_LOCK = threading.Lock()
_ACTIVE_INVESTIGATIONS: set[str] = set()


def _claim_investigation(
    incident_id: str,
    repository: Optional[PersistenceRepository],
    allow_resume: bool = False,
) -> None:
    """Atomically check and register an incident ID as actively running.

    The check-persisted -> check-active -> register-active sequence is
    fully executed inside _ACTIVE_LOCK to prevent TOCTOU races in this process.
    """
    with _ACTIVE_LOCK:
        if incident_id in _ACTIVE_INVESTIGATIONS:
            raise HTTPException(
                status_code=409,
                detail="Investigation is already active in this process.",
            )
        if repository is not None:
            existing_state = repository.load(incident_id)
            if not allow_resume and existing_state is not None:
                status_str = (
                    existing_state.status.value
                    if isinstance(existing_state.status, IncidentStatus)
                    else str(existing_state.status)
                )
                raise HTTPException(
                    status_code=409,
                    detail=f"Investigation already exists with status '{status_str}'. Use POST /investigations/{incident_id}/resume to resume.",
                )
            if allow_resume:
                if existing_state is None:
                    raise HTTPException(
                        status_code=404,
                        detail=f"No persisted investigation found for '{incident_id}' to resume.",
                    )
                status_str = (
                    existing_state.status.value
                    if isinstance(existing_state.status, IncidentStatus)
                    else str(existing_state.status)
                )
                if status_str in ("COMPLETED", "completed"):
                    raise HTTPException(
                        status_code=409,
                        detail=f"Investigation '{incident_id}' is already completed and cannot be resumed.",
                    )
                if status_str in ("RUNNING", "running"):
                    if existing_state.is_lease_active():
                        lease_owner = getattr(existing_state, "lease_owner", None) or "another worker"
                        raise HTTPException(
                            status_code=409,
                            detail=f"Investigation '{incident_id}' has status 'RUNNING' with active lease held by '{lease_owner}' and cannot be resumed.",
                        )
                elif status_str in ("FAILED", "failed", "PARTIAL", "partial"):
                    if existing_state.is_lease_active():
                        lease_owner = getattr(existing_state, "lease_owner", None) or "another worker"
                        raise HTTPException(
                            status_code=409,
                            detail=f"Investigation '{incident_id}' has status '{status_str}' with active lease held by '{lease_owner}' and cannot be resumed.",
                        )
                else:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Investigation '{incident_id}' has status '{status_str}' which cannot be resumed.",
                    )
        _ACTIVE_INVESTIGATIONS.add(incident_id)


def _release_investigation(incident_id: str) -> None:
    """Safely unregister an incident ID from the active set under lock."""
    with _ACTIVE_LOCK:
        _ACTIVE_INVESTIGATIONS.discard(incident_id)


def _build_accepted_response(
    incident_id: str,
    request: Request,
    background: Optional[Any] = None,
) -> JSONResponse:
    """Build a 202 Accepted JSON response for async investigation dispatch.

    The base URL is derived from the request so that status/event URLs
    resolve correctly regardless of the server host, port, or mount prefix.
    """
    base = str(request.base_url).rstrip("/")
    status_url = f"{base}/investigations/{incident_id}"
    events_url = f"{base}/investigations/{incident_id}/events"
    resp = AcceptedInvestigationResponse(
        investigation_id=incident_id,
        status="RUNNING",
        message=(
            f"Investigation '{incident_id}' accepted for asynchronous execution. "
            "Poll status_url or connect to events_url to track progress."
        ),
        status_url=status_url,
        events_url=events_url,
    )
    return JSONResponse(
        status_code=202,
        content=resp.model_dump(),
        background=background,
        headers={
            "Preference-Applied": "respond-async",
            "Location": status_url,
        },
    )


def _run_investigation_background(
    incident_id: str,
    candidate_path: Any,
    repository: Optional[PersistenceRepository],
    llm_client: Optional[Any],
    worker_id: Optional[str] = None,
    github_context: Optional[GitHubContextSource] = None,
    owner_user_id: Optional[str] = None,
    knowledge_retriever: Optional[Any] = None,
) -> None:
    """Background task: run the investigation pipeline and persist final state.

    This function runs in a Starlette BackgroundTask (a thread-pool thread).
    Ownership is claimed via the process-local registry and durable lease
    **before** this task is scheduled, using the same worker_id to guarantee
    ownership continuity between dispatch and execution.
    Ownership is released in the finally block here.

    Process-exit limitation: if the API process exits while this task is
    running, the investigation lease will expire after its TTL (default 300 s).
    Once the lease expires, any worker can acquire it and resume the
    investigation via POST /investigations/{id}/resume. There is no durable
    job queue; recovery depends entirely on lease expiry and explicit client
    resume calls.
    """
    try:
        orchestrator = IncidentOrchestrator(
            llm_client=llm_client,
            non_interactive=True,
            repository=repository,
            worker_id=worker_id,
            github_context=github_context,
            owner_user_id=owner_user_id,
            knowledge_retriever=knowledge_retriever,
        )
        orchestrator.investigate(candidate_path)
    except Exception as exc:
        logger.exception(
            "Background investigation failed for '%s': %s",
            incident_id,
            exc,
        )
        # Attempt to mark the investigation FAILED so it doesn't stay RUNNING
        if repository is not None:
            try:
                state = repository.load(incident_id)
                if state is not None:
                    status_val = (
                        state.status.value
                        if hasattr(state.status, "value")
                        else str(state.status)
                    )
                    if status_val not in ("COMPLETED", "FAILED", "PARTIAL"):
                        state.fail(error=f"Background execution failed: {type(exc).__name__}")
                        repository.save(state)
            except Exception as persist_exc:
                logger.error(
                    "Failed to persist FAILED state for '%s' after background error: %s",
                    incident_id,
                    persist_exc,
                )
    finally:
        _release_investigation(incident_id)


def _run_resume_background(
    incident_id: str,
    candidate_path: Any,
    repository: Optional[PersistenceRepository],
    llm_client: Optional[Any],
    worker_id: Optional[str] = None,
    github_context: Optional[GitHubContextSource] = None,
    owner_user_id: Optional[str] = None,
    knowledge_retriever: Optional[Any] = None,
) -> None:
    """Background task: resume an investigation pipeline and persist final state.

    Same process-exit and recovery semantics as _run_investigation_background.
    Executes under the same worker_id acquired durably before HTTP 202 acceptance.
    """
    try:
        orchestrator = IncidentOrchestrator(
            llm_client=llm_client,
            non_interactive=True,
            repository=repository,
            worker_id=worker_id,
            github_context=github_context,
            owner_user_id=owner_user_id,
            knowledge_retriever=knowledge_retriever,
        )
        orchestrator.resume(investigation_id=incident_id, incident_dir=candidate_path)
    except Exception as exc:
        logger.exception(
            "Background resume failed for '%s': %s",
            incident_id,
            exc,
        )
        # Attempt to mark the investigation FAILED so it doesn't stay RUNNING
        if repository is not None:
            try:
                state = repository.load(incident_id)
                if state is not None:
                    status_val = (
                        state.status.value
                        if hasattr(state.status, "value")
                        else str(state.status)
                    )
                    if status_val not in ("COMPLETED", "FAILED", "PARTIAL"):
                        state.fail(error=f"Background resume failed: {type(exc).__name__}")
                        repository.save(state)
            except Exception as persist_exc:
                logger.error(
                    "Failed to persist FAILED state for '%s' after background resume error: %s",
                    incident_id,
                    persist_exc,
                )
    finally:
        _release_investigation(incident_id)


def _validate_id_param(investigation_id: str) -> str:
    """Validate a path parameter investigation ID."""
    if not isinstance(investigation_id, str):
        raise HTTPException(status_code=400, detail="Investigation ID must be a string.")
    stripped = investigation_id.strip()
    if not stripped:
        raise HTTPException(status_code=400, detail="Investigation ID cannot be empty.")
    if "/" in stripped or "\\" in stripped or ".." in stripped or ":" in stripped:
        raise HTTPException(status_code=400, detail="Path traversal characters detected in ID.")
    if not _SAFE_ID_REGEX.match(stripped):
        raise HTTPException(status_code=400, detail="Invalid investigation ID format.")
    return stripped


def _project_investigation_result(
    incident_id: str,
    result: Dict[str, Any],
    state: Optional[Any],
) -> JSONResponse:
    """Project raw orchestrator result and state into CreateInvestigationResponse."""
    status_val = (
        state.status.value
        if state and isinstance(state.status, IncidentStatus)
        else (str(state.status) if state else result.get("pipeline_status", "UNKNOWN"))
    )

    stages_projected: Dict[str, Any] = {}
    for st_name, st_dict in (result.get("stages") or {}).items():
        stages_projected[st_name] = StageSummaryResponse(
            status=st_dict.get("status", "UNKNOWN"),
            llm_calls=st_dict.get("llm_calls", 0),
            prompt_tokens=st_dict.get("prompt_tokens", 0),
            completion_tokens=st_dict.get("completion_tokens", 0),
            total_tokens=st_dict.get("total_tokens", 0),
            error=sanitize_error_message(st_dict["error"]) if st_dict.get("error") else None,
            cache_hit=bool(st_dict.get("cache_hit") or False),
        ).model_dump()

    summary_raw = result.get("summary") or {}
    summary_model = InvestigationSummaryResponse(
        confirmed_hypotheses=summary_raw.get("confirmed_hypotheses", 0),
        rejected_hypotheses=summary_raw.get("rejected_hypotheses", 0),
        inconclusive_hypotheses=summary_raw.get("inconclusive_hypotheses", 0),
        proposals_generated=summary_raw.get("proposals_generated", 0),
        proposals_approved=summary_raw.get("proposals_approved", 0),
        proposals_rejected=summary_raw.get("proposals_rejected", 0),
    )

    resp_model = CreateInvestigationResponse(
        investigation_id=result.get("incident_id", incident_id),
        pipeline_status=result.get("pipeline_status", "UNKNOWN"),
        status=status_val,
        started_at=state.started_at if state else result.get("started_at", ""),
        completed_at=state.completed_at if state else result.get("completed_at"),
        error=sanitize_error_message(result["error"]) if result.get("error") else None,
        llm_call_count=result.get("llm_call_count", 0),
        prompt_tokens=result.get("prompt_tokens", 0),
        completion_tokens=result.get("completion_tokens", 0),
        total_tokens=result.get("total_tokens", 0),
        summary=summary_model,
        stages=stages_projected,
        human_approval_notice=result.get("human_approval_notice", ""),
    )
    return JSONResponse(status_code=200, content=resp_model.model_dump())


# ---------------------------------------------------------------------------
# Investigation result projection helpers (GET /investigations/{id}/result)
#
# Each helper reads only named attributes/dict keys from the persisted state
# and returns plain dicts that are then validated by the allowlisted response
# models.  Nothing is inferred: missing or malformed input yields empty/None
# rather than a fabricated value.
# ---------------------------------------------------------------------------

def _opt_str(value: Any) -> Optional[str]:
    """Return *value* as a plain string, or None for anything else.

    Accepts str and str-valued enums; never stringifies arbitrary objects, so
    no opaque repr/JSON blobs can leak into a response field.
    """
    if isinstance(value, str):
        return value
    inner = getattr(value, "value", None)
    if isinstance(inner, str):
        return inner
    return None


def _opt_float(value: Any) -> Optional[float]:
    """Return *value* as a float, or None when it is not a real number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _opt_int(value: Any) -> Optional[int]:
    """Return *value* as an int, or None when it is not a real integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _str_list(value: Any) -> List[str]:
    """Return only the str members of *value* (empty list for non-sequences)."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item for item in value if isinstance(item, str)]


def _opt_bool(value: Any) -> Optional[bool]:
    """Return *value* as a bool, or None when it is not a real boolean."""
    return value if isinstance(value, bool) else None


def _github_line_anchor(source_url: Optional[str]) -> Optional[str]:
    """Return the ``#L..`` line anchor carried by a pinned source URL, if any.

    The anchor is read straight from the persisted URL fragment; it is never
    invented. A URL with no fragment yields None.
    """
    if not source_url or "#" not in source_url:
        return None
    anchor = source_url.rsplit("#", 1)[1]
    return f"#{anchor}" if anchor else None


def _project_github_provenance(item: Any) -> Optional[Dict[str, Any]]:
    """Project an evidence item's nested ``github`` provenance, or None.

    GitHub-derived evidence is identified by its provenance, never by the
    ``EV-CODE-*`` prefix (which bundle evidence shares). Bundle-derived
    evidence therefore never receives fabricated provenance.
    """
    provenance = _github_provenance(item)
    if provenance is None:
        return None
    source_url = _opt_str(provenance.get("source_url"))
    return GitHubProvenanceResponse(
        owner=_opt_str(provenance.get("owner")),
        repo=_opt_str(provenance.get("repo")),
        connection_id=_opt_str(provenance.get("connection_id")),
        ref=_opt_str(provenance.get("ref")),
        commit_sha=_opt_str(provenance.get("commit_sha")),
        path=_opt_str(provenance.get("path")),
        source_url=source_url,
        line_anchor=_github_line_anchor(source_url),
        retrieved_at=_opt_str(provenance.get("retrieved_at")),
        content_hash=_opt_str(provenance.get("content_hash")),
    ).model_dump()


def _project_evidence(
    state: InvestigationState,
    *,
    include_github: bool = False,
) -> List[Dict[str, Any]]:
    """Project persisted evidence items onto the allowlisted evidence shape.

    ``include_github`` controls whether the nested GitHub provenance is added to
    each item. It defaults to False so the approval-snapshot projection — which
    must stay byte-stable — never changes shape; only the evidence/result API
    opts in.
    """
    projected: List[Dict[str, Any]] = []
    for item in getattr(state, "evidence", None) or []:
        evidence_id = _opt_str(getattr(item, "evidence_id", None))
        if not evidence_id:
            continue
        source = _opt_str(getattr(item, "source", None)) or _opt_str(
            getattr(item, "source_type", None)
        )
        excerpt = _opt_str(getattr(item, "excerpt", None)) or _opt_str(
            getattr(item, "raw_snippet", None)
        )
        record = EvidenceResultResponse(
            evidence_id=evidence_id,
            source=source,
            type=_opt_str(getattr(item, "type", None)),
            reference=_opt_str(getattr(item, "reference", None)),
            description=_opt_str(getattr(item, "description", None)),
            excerpt=excerpt,
            timestamp=_opt_str(getattr(item, "timestamp", None)),
            interpretation=_opt_str(getattr(item, "interpretation", None)),
            metric=_opt_str(getattr(item, "metric", None)),
            value=_opt_float(getattr(item, "value", None)),
            github=_project_github_provenance(item) if include_github else None,
        ).model_dump()
        if not include_github:
            # Drop the always-present ``github`` key so the approval-snapshot
            # evidence documents keep their exact pre-existing shape.
            record.pop("github", None)
        projected.append(record)
    return projected


def _project_github_context(state: InvestigationState) -> Optional[Dict[str, Any]]:
    """Project ``metadata["github_context"]`` onto the allowlisted shape.

    Returns None for a legacy investigation (or a bundle-only run) that carries
    no GitHub context, so the response omits the section entirely. Only
    non-sensitive retrieval metadata is exposed; the raw metadata blob is never
    returned and no credential is present in it.
    """
    metadata = getattr(state, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    snapshot = metadata.get(GITHUB_CONTEXT_METADATA_KEY)
    if not isinstance(snapshot, dict):
        return None

    skipped: List[Dict[str, Any]] = []
    raw_skipped = snapshot.get("skipped")
    for entry in raw_skipped if isinstance(raw_skipped, list) else []:
        if not isinstance(entry, dict):
            continue
        detail = _opt_str(entry.get("detail"))
        skipped.append(
            GitHubSkippedFileResponse(
                path=_opt_str(entry.get("path")),
                reason=_opt_str(entry.get("reason")),
                # ``detail`` is free-form tool diagnostics, so it is redacted
                # like other diagnostic free text.
                detail=sanitize_error_message(detail) if detail else None,
            ).model_dump()
        )

    error: Optional[Dict[str, Any]] = None
    raw_error = snapshot.get("error")
    if isinstance(raw_error, dict):
        message = _opt_str(raw_error.get("message"))
        error = GitHubContextErrorResponse(
            reason=_opt_str(raw_error.get("reason")),
            message=sanitize_error_message(message) if message else None,
        ).model_dump()

    return GitHubContextResponse(
        provider=_opt_str(snapshot.get("provider")),
        connection_id=_opt_str(snapshot.get("connection_id")),
        owner=_opt_str(snapshot.get("owner")),
        repo=_opt_str(snapshot.get("repo")),
        requested_ref=_opt_str(snapshot.get("requested_ref")),
        commit_sha=_opt_str(snapshot.get("commit_sha")),
        retrieved_at=_opt_str(snapshot.get("retrieved_at")),
        retrieved_file_count=_opt_int(snapshot.get("retrieved_file_count")),
        evidence_count=_opt_int(snapshot.get("evidence_count")),
        total_bytes=_opt_int(snapshot.get("total_bytes")),
        truncated=_opt_bool(snapshot.get("truncated")),
        truncation_reason=_opt_str(snapshot.get("truncation_reason")),
        status=_opt_str(snapshot.get("status")),
        skipped=skipped,
        error=error,
    ).model_dump()


def _project_github_association(state: InvestigationState) -> Optional[Dict[str, Any]]:
    """Project ``metadata["github_association"]`` onto the allowlisted shape.

    Returns None when no association was recorded. Only the non-secret
    connection id and requested ref are exposed.
    """
    metadata = getattr(state, "metadata", None)
    if not isinstance(metadata, dict):
        return None
    association = metadata.get(GITHUB_ASSOCIATION_METADATA_KEY)
    if not isinstance(association, dict):
        return None
    return GitHubAssociationResponse(
        connection_id=_opt_str(association.get("connection_id")),
        ref=_opt_str(association.get("ref")),
    ).model_dump()


def _vget(rec: Any, key: str) -> Any:
    """Read a field from a verification record (object or dict)."""
    if isinstance(rec, dict):
        return rec.get(key)
    return getattr(rec, key, None)


def _verification_detail_index(
    state: InvestigationState,
) -> Dict[str, Any]:
    """Index normalised ``state.verification_results`` for check-detail joins.

    The stage output is authoritative for check structure; the normalised
    records additionally carry ``check_code_or_query`` /
    ``execution_output``. They are matched back to stage checks by the
    deterministic ``VER-{HYP}-{CHK}`` id the state builder synthesises,
    then by (hypothesis_id, code/query) or (hypothesis_id, output) text.
    """
    by_id: Dict[str, Any] = {}
    by_code: Dict[tuple, Any] = {}
    by_output: Dict[tuple, Any] = {}
    for rec in getattr(state, "verification_results", None) or []:
        vid = _opt_str(_vget(rec, "verification_id"))
        hid = _opt_str(_vget(rec, "hypothesis_id"))
        if vid:
            by_id[vid] = rec
        code = _opt_str(_vget(rec, "check_code_or_query"))
        out = _opt_str(_vget(rec, "execution_output"))
        if hid and code:
            by_code.setdefault((hid, code), rec)
        if hid and out:
            by_output.setdefault((hid, out), rec)
    return {"by_id": by_id, "by_code": by_code, "by_output": by_output}


def _match_verification_detail(
    index: Dict[str, Any],
    hypothesis_id: str,
    chk: Dict[str, Any],
) -> Optional[Any]:
    chk_id = _opt_str(chk.get("check_id"))
    if chk_id:
        synthesized = (
            f"VER-{hypothesis_id.replace('-', '')}-"
            f"{chk_id.replace('-', '')}"
        )
        hit = index["by_id"].get(synthesized)
        if hit is not None:
            return hit
    description = _opt_str(chk.get("description"))
    detail = _opt_str(chk.get("detail"))
    if description:
        hit = index["by_code"].get((hypothesis_id, description))
        if hit is not None:
            return hit
    if detail:
        return index["by_output"].get((hypothesis_id, detail))
    return None


def _project_verification(state: InvestigationState) -> List[Dict[str, Any]]:
    """Project the persisted verification stage output.

    The verification stage output is the only persisted representation that
    keeps a check's discrete PASS/FAIL ``result`` and its ``reference``
    (file:line) — the normalised ``state.verification_results`` records fold
    that outcome into free text.  It is also the representation the
    orchestrator itself treats as authoritative for the result summary.
    """
    stage = (getattr(state, "stages", None) or {}).get("verification")
    output = getattr(stage, "output", None) if stage is not None else None
    if not isinstance(output, dict):
        return []

    raw_results = output.get("results")
    if not isinstance(raw_results, list):
        return []

    projected: List[Dict[str, Any]] = []
    detail_index = _verification_detail_index(state)
    for raw in raw_results:
        if not isinstance(raw, dict):
            continue
        hypothesis_id = _opt_str(raw.get("hypothesis_id"))
        verdict = _opt_str(raw.get("verdict"))
        if not hypothesis_id or not verdict:
            continue

        checks: List[Dict[str, Any]] = []
        raw_checks = raw.get("checks")
        for chk in raw_checks if isinstance(raw_checks, list) else []:
            if not isinstance(chk, dict):
                continue
            detail = _opt_str(chk.get("detail"))
            detail_rec = _match_verification_detail(
                detail_index, hypothesis_id, chk
            )
            checks.append(
                VerificationCheckResponse(
                    check_id=_opt_str(chk.get("check_id")),
                    description=_opt_str(chk.get("description")),
                    result=_opt_str(chk.get("result")),
                    # ``reference`` is the traceability contract and is emitted
                    # verbatim (incident-relative, e.g. "service/app.py:42").
                    reference=_opt_str(chk.get("reference")),
                    # ``detail`` is free-form tool diagnostics, so it is
                    # redacted for absolute filesystem paths like stage errors.
                    detail=sanitize_error_message(detail) if detail else None,
                    evidence_ids=_str_list(chk.get("evidence")),
                    check_type=_opt_str(chk.get("check_type")),
                    discriminating=(
                        chk.get("discriminating")
                        if isinstance(chk.get("discriminating"), bool)
                        else None
                    ),
                    # Mission 30.4: sanitised execution detail joined from
                    # the normalised verification record when present.
                    check_code_or_query=sanitize_verification_text(
                        _opt_str(_vget(detail_rec, "check_code_or_query"))
                    ) if detail_rec is not None else None,
                    execution_output=sanitize_verification_text(
                        _opt_str(_vget(detail_rec, "execution_output"))
                    ) if detail_rec is not None else None,
                ).model_dump()
            )

        projected.append(
            VerificationResultResponse(
                hypothesis_id=hypothesis_id,
                verdict=verdict,
                confidence=_opt_float(raw.get("confidence")),
                reasoning=_opt_str(raw.get("reasoning")),
                checks=checks,
            ).model_dump()
        )
    return projected


def _project_hypotheses(
    state: InvestigationState,
    verdict_by_hypothesis: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Project persisted hypotheses, joining in any known verdict."""
    projected: List[Dict[str, Any]] = []
    for hyp in getattr(state, "hypotheses", None) or []:
        hypothesis_id = _opt_str(getattr(hyp, "hypothesis_id", None))
        if not hypothesis_id:
            continue
        raw_refs = getattr(hyp, "knowledge_references", None)
        projected.append(
            HypothesisResultResponse(
                hypothesis_id=hypothesis_id,
                claim=_opt_str(getattr(hyp, "claim", None)) or "",
                evidence_ids=_str_list(getattr(hyp, "evidence_ids", None)),
                verdict=verdict_by_hypothesis.get(hypothesis_id),
                supporting_reasoning=_opt_str(getattr(hyp, "supporting_reasoning", None)),
                falsification_criteria=_str_list(getattr(hyp, "falsification_criteria", None)),
                verification_plan=_str_list(getattr(hyp, "verification_plan", None)),
                causal_role=causal_role_of(hyp),
                knowledge_references=_str_list(raw_refs),
            ).model_dump()
        )
    return projected


def _project_proposals(state: InvestigationState) -> List[Dict[str, Any]]:
    """Project persisted fix proposals onto the allowlisted proposal shape."""
    projected: List[Dict[str, Any]] = []
    for prop in getattr(state, "proposals", None) or []:
        proposal_id = _opt_str(getattr(prop, "proposal_id", None))
        if not proposal_id:
            continue

        changes: List[Dict[str, Any]] = []
        raw_changes = getattr(prop, "changes", None)
        for change in raw_changes if isinstance(raw_changes, list) else []:
            file_path = _opt_str(getattr(change, "file", None))
            if not file_path:
                continue
            changes.append(
                FileChangeResponse(
                    file=file_path,
                    description=_opt_str(getattr(change, "description", None)),
                    start_line=_opt_int(getattr(change, "start_line", None)),
                    end_line=_opt_int(getattr(change, "end_line", None)),
                ).model_dump()
            )

        projected.append(
            ProposalResultResponse(
                proposal_id=proposal_id,
                hypothesis_id=_opt_str(getattr(prop, "hypothesis_id", None)),
                status=_opt_str(getattr(prop, "status", None)),
                summary=_opt_str(getattr(prop, "summary", None)),
                rationale=_opt_str(getattr(prop, "rationale", None)),
                patch=_opt_str(getattr(prop, "patch", None)),
                expected_effect=_opt_str(getattr(prop, "expected_effect", None)),
                risks=_str_list(getattr(prop, "risks", None)),
                validation_plan=_str_list(getattr(prop, "validation_plan", None)),
                rollback_plan=_opt_str(getattr(prop, "rollback_plan", None)),
                evidence_ids=_str_list(getattr(prop, "evidence_ids", None)),
                changes=changes,
                human_approval_notice=_opt_str(getattr(prop, "human_approval_notice", None)),
            ).model_dump()
        )
    return projected


def _explanation_hypothesis_dicts(state: InvestigationState) -> List[Dict[str, Any]]:
    """Hypothesis records for the explanation derivation.

    Prefers the persisted hypothesis-stage output — the same representation
    the evaluation harness consumes — and falls back to the normalised
    ``state.hypotheses`` domain objects for records lacking a stage output.
    """
    stage = (getattr(state, "stages", None) or {}).get("hypotheses")
    output = getattr(stage, "output", None) if stage is not None else None
    if isinstance(output, dict):
        raw = output.get("hypotheses")
        if isinstance(raw, list):
            return [h for h in raw if isinstance(h, dict)]
    result: List[Dict[str, Any]] = []
    for hyp in getattr(state, "hypotheses", None) or []:
        try:
            dumped = hyp.to_dict()
        except Exception:
            continue
        if isinstance(dumped, dict):
            result.append(dumped)
    return result


def _explanation_verification_dicts(state: InvestigationState) -> List[Dict[str, Any]]:
    """Verification records for the explanation derivation.

    Prefers the persisted verification-stage output (authoritative for
    verdict/confidence/checks, per ``_project_verification``); falls back to
    the normalised ``state.verification_results`` where ``status`` carries
    the verdict value.
    """
    stage = (getattr(state, "stages", None) or {}).get("verification")
    output = getattr(stage, "output", None) if stage is not None else None
    if isinstance(output, dict):
        raw = output.get("results")
        if isinstance(raw, list):
            return [r for r in raw if isinstance(r, dict)]
    result: List[Dict[str, Any]] = []
    for ver in getattr(state, "verification_results", None) or []:
        try:
            dumped = ver.to_dict()
        except Exception:
            continue
        if isinstance(dumped, dict):
            if dumped.get("verdict") is None and isinstance(dumped.get("status"), str):
                dumped["verdict"] = dumped["status"]
            result.append(dumped)
    return result


def _project_explanation(state: InvestigationState) -> InvestigationExplanationResponse:
    """Build the deterministic explanation/certainty projection."""
    stages = {
        name: (getattr(sr, "status", None) or "")
        for name, sr in (getattr(state, "stages", None) or {}).items()
    }
    explanation = build_explanation(
        hypotheses=_explanation_hypothesis_dicts(state),
        verification_results=_explanation_verification_dicts(state),
        evidence_ids=[
            eid
            for item in (getattr(state, "evidence", None) or [])
            for eid in [_opt_str(getattr(item, "evidence_id", None))]
            if eid
        ],
        stages=stages,
    )
    return InvestigationExplanationResponse(
        root_cause=(
            ExplanationHypothesisResponse(**explanation["root_cause"])
            if explanation.get("root_cause")
            else None
        ),
        confirmed_findings=[
            ExplanationHypothesisResponse(**item)
            for item in explanation.get("confirmed_findings") or []
        ],
        likely_causes=[
            ExplanationHypothesisResponse(**item)
            for item in explanation.get("likely_causes") or []
        ],
        contributing_factors=[
            ExplanationHypothesisResponse(**item)
            for item in explanation.get("contributing_factors") or []
        ],
        symptoms=[
            ExplanationHypothesisResponse(**item)
            for item in explanation.get("symptoms") or []
        ],
        rejected=[
            ExplanationHypothesisResponse(**item)
            for item in explanation.get("rejected") or []
        ],
        unresolved_questions=[
            UnresolvedQuestionResponse(**q)
            for q in explanation.get("unresolved_questions") or []
        ],
    )


def _project_knowledge_references(state: InvestigationState) -> KnowledgeReferencesResponse:
    """Project the persisted knowledge-retrieval marker (context only)."""
    metadata = getattr(state, "metadata", None)
    marker = metadata.get(KNOWLEDGE_REFERENCES_METADATA_KEY) if isinstance(metadata, dict) else None
    projected = project_knowledge_references(marker)
    return KnowledgeReferencesResponse(
        status=projected["status"],
        reason=projected["reason"],
        references=[
            KnowledgeReferenceResponse(**ref)
            for ref in projected["references"]
        ],
    )


def _project_proposal_relationships(
    state: InvestigationState,
    proposals_projected: List[Dict[str, Any]],
) -> List[ProposalRelationshipResponse]:
    """Deterministic advisory proposal relationships (Mission 30.3).

    Runs the shared pure detector over the already-allowlisted proposal
    projection plus the same hypothesis/verification records the
    explanation derivation uses. Read-time only — never persisted, never
    blocks approval.
    """
    if len(proposals_projected) < 2:
        return []
    relationships = detect_proposal_relationships(
        proposals_projected,
        hypotheses=_explanation_hypothesis_dicts(state),
        verification_results=_explanation_verification_dicts(state),
    )
    return [ProposalRelationshipResponse(**rel) for rel in relationships]


def _project_investigation_result_response(
    state: InvestigationState,
    status_val: str,
) -> InvestigationResultResponse:
    """Build the allowlisted investigation-result response for a persisted state."""
    verification_projected = _project_verification(state)
    verdict_by_hypothesis = {
        v["hypothesis_id"]: v["verdict"]
        for v in verification_projected
        if v.get("hypothesis_id") and v.get("verdict")
    }
    hypotheses_projected = _project_hypotheses(state, verdict_by_hypothesis)
    evidence_projected = _project_evidence(state, include_github=True)
    proposals_projected = _project_proposals(state)

    return InvestigationResultResponse(
        investigation_id=state.incident_id,
        status=status_val,
        current_stage=getattr(state, "current_stage", None),
        completed_at=getattr(state, "completed_at", None),
        result_available=bool(
            hypotheses_projected
            or evidence_projected
            or verification_projected
            or proposals_projected
        ),
        hypotheses=hypotheses_projected,
        evidence=evidence_projected,
        verification=verification_projected,
        proposals=proposals_projected,
        explanation=_project_explanation(state),
        knowledge_references=_project_knowledge_references(state),
        proposal_relationships=_project_proposal_relationships(
            state, proposals_projected
        ),
        github_context=_project_github_context(state),
        github_association=_project_github_association(state),
    )


def _build_approval_snapshot(
    state: InvestigationState,
    *,
    proposal_id: str,
    decision: str,
    reviewer: str,
    notes: Optional[str],
    timestamp: str,
) -> Any:
    """Assemble the immutable decision-time snapshot for one approval decision.

    Only context actually available at decision time is captured: the linked
    proposal, its hypothesis with the verdict/confidence known at the time, the
    evidence those sections reference, and the verification checks for that
    hypothesis. Unrelated investigation data is deliberately excluded so a
    snapshot stays a faithful, compact record of what the reviewer saw.

    Returns an :class:`ApprovalSnapshot` carrying the canonical payload and its
    integrity digest, ready for a single-transaction write alongside the state.
    """
    proposals = _project_proposals(state)
    proposal_ctx = next((p for p in proposals if p.get("proposal_id") == proposal_id), None)
    hypothesis_id = _opt_str(proposal_ctx.get("hypothesis_id")) if proposal_ctx else None

    verification = _project_verification(state)
    verdict_by_hypothesis = {
        v["hypothesis_id"]: v["verdict"]
        for v in verification
        if v.get("hypothesis_id") and v.get("verdict")
    }
    hypothesis_ctx = next(
        (
            h
            for h in _project_hypotheses(state, verdict_by_hypothesis)
            if h.get("hypothesis_id") == hypothesis_id
        ),
        None,
    )
    hypothesis_verification = [
        v for v in verification if v.get("hypothesis_id") == hypothesis_id
    ]

    if hypothesis_ctx is not None and hypothesis_verification:
        # Join the decision-time verdict/confidence onto the hypothesis context
        # so the snapshot records what the reviewer saw without a second lookup.
        hypothesis_ctx = {
            **hypothesis_ctx,
            "verdict": hypothesis_verification[0].get("verdict"),
            "confidence": hypothesis_verification[0].get("confidence"),
        }

    referenced: set = set()
    if proposal_ctx:
        referenced.update(proposal_ctx.get("evidence_ids") or [])
    if hypothesis_ctx:
        referenced.update(hypothesis_ctx.get("evidence_ids") or [])
    for result in hypothesis_verification:
        for check in result.get("checks") or []:
            referenced.update(check.get("evidence_ids") or [])

    evidence_ctx = [
        e for e in _project_evidence(state) if e.get("evidence_id") in referenced
    ]

    decision_context = {
        "proposal_id": proposal_id,
        "decision": decision,
        "reviewer": reviewer,
        "timestamp": timestamp,
        "notes": notes,
    }
    return create_snapshot(
        investigation_id=state.incident_id,
        decision_context=decision_context,
        proposal_context=proposal_ctx,
        hypothesis_context=hypothesis_ctx,
        evidence_context=evidence_ctx,
        verification_context=hypothesis_verification,
    )


# ---------------------------------------------------------------------------
# Route Handlers (Synchronous - offloaded to AnyIO thread pool by Starlette)
# ---------------------------------------------------------------------------

def health(request: Request) -> JSONResponse:
    """GET /health - Liveness probe."""
    resp = HealthResponse()
    return JSONResponse(status_code=200, content=resp.model_dump())


# ---------------------------------------------------------------------------
# Operational readiness (GET /ready)
#
# /ready performs a real, read-only check of the persistence backend and
# reports 200 (ready) or a fixed 503 (not ready). Probes run on a dedicated
# executor with fixed admission capacity: at most _READY_MAX_CONCURRENCY probes
# run at once, and a probe that outlives the HTTP deadline keeps its slot until
# the underlying operation actually finishes, so abandoned work cannot
# accumulate. Anything beyond that capacity fails fast with the same fixed 503.
# The admission cap lives here rather than in an AnyIO limiter, which would
# release its token as soon as the waiting coroutine is cancelled.
# ---------------------------------------------------------------------------

ENV_READINESS_TIMEOUT_SECONDS = "SENTINEL_READINESS_TIMEOUT_SECONDS"
DEFAULT_READINESS_TIMEOUT_SECONDS = 2.0
#: Upper bound on the configured readiness HTTP deadline. A larger configured
#: value would let a single request pin a scarce admission slot (and an AnyIO
#: worker thread) for an arbitrarily long time, so valid values above this
#: ceiling are clamped down to it rather than honoured.
MAX_READINESS_TIMEOUT_SECONDS = 30.0

_READY_MAX_WORKERS = 2
# Module-level fallback executor/slots, created at import time. An application
# that runs its lifespan owns its own runtime (see create_readiness_runtime);
# these defaults are used only when the lifespan never started, which is the
# case for a client built without entering its context manager.
_READY_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=_READY_MAX_WORKERS, thread_name_prefix="sentinel-ready"
)
# Capacity is derived from the executor's *actual* worker count rather than a
# duplicated literal, so the admission cap and the worker count cannot drift
# apart: every admitted probe is guaranteed a free worker and therefore never
# queues in the executor.
_READY_MAX_CONCURRENCY = _READY_EXECUTOR._max_workers
_READY_SLOTS = threading.BoundedSemaphore(_READY_MAX_CONCURRENCY)


@dataclass(frozen=True)
class ReadinessRuntime:
    """The readiness probe resources owned by a single application instance.

    ``executor`` runs the probes and ``slots`` bounds how many may run at once.
    They are created together from one worker count so the admission cap and the
    worker count cannot drift apart, and an application that owns a runtime can
    dispose of exactly the workers it started.
    """

    executor: concurrent.futures.ThreadPoolExecutor
    slots: threading.BoundedSemaphore


def create_readiness_runtime() -> ReadinessRuntime:
    """Create a fresh, application-owned readiness runtime.

    Used by the application lifespan so that the executor and admission
    semaphore belong to one application instance rather than to the process.
    """
    executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=_READY_MAX_WORKERS, thread_name_prefix="sentinel-ready"
    )
    return ReadinessRuntime(
        executor=executor,
        slots=threading.BoundedSemaphore(executor._max_workers),
    )


def shutdown_readiness_executor(executor: concurrent.futures.Executor) -> None:
    """Dispose of a readiness executor without waiting on abandoned probes.

    ``wait=False`` abandons any probe still running instead of awaiting it, so
    shutdown cannot hang on a stuck persistence backend; ``shutdown`` is
    idempotent, so a repeated call is harmless. A failure is logged rather than
    raised, because one faulty resource must not abort application teardown.
    """
    try:
        executor.shutdown(wait=False, cancel_futures=False)
    except Exception as exc:  # noqa: BLE001 - shutdown must never raise
        logger.warning("Readiness executor shutdown failed (%s)", type(exc).__name__)


_READINESS_READY_BODY = ReadinessResponse(status="ready", checks={"persistence": "ok"})
_READINESS_NOT_READY_BODY = ReadinessResponse(
    status="not_ready", checks={"persistence": "unavailable"}
)


def _parse_readiness_timeout(raw: Optional[str]) -> float:
    """Parse the readiness deadline, falling back to the default when invalid.

    An absent, empty, non-numeric, non-finite, zero or negative value yields the
    default; a valid value above :data:`MAX_READINESS_TIMEOUT_SECONDS` is clamped
    down to that ceiling. The configured value is never echoed back to a caller.
    """
    if raw is None:
        return DEFAULT_READINESS_TIMEOUT_SECONDS
    token = str(raw).strip()
    if not token:
        return DEFAULT_READINESS_TIMEOUT_SECONDS
    try:
        value = float(token)
    except (TypeError, ValueError):
        return DEFAULT_READINESS_TIMEOUT_SECONDS
    if not math.isfinite(value) or value <= 0.0:
        return DEFAULT_READINESS_TIMEOUT_SECONDS
    return min(value, MAX_READINESS_TIMEOUT_SECONDS)


def _readiness_timeout_seconds() -> float:
    """Resolve the configured readiness HTTP deadline in seconds."""
    return _parse_readiness_timeout(os.getenv(ENV_READINESS_TIMEOUT_SECONDS))


def _readiness_response(ready: bool) -> JSONResponse:
    """Build the fixed allowlisted readiness response (200 ready / 503 not)."""
    if ready:
        return JSONResponse(status_code=200, content=_READINESS_READY_BODY.model_dump())
    return JSONResponse(status_code=503, content=_READINESS_NOT_READY_BODY.model_dump())


def readiness(request: Request) -> JSONResponse:
    """GET /ready - Readiness probe backed by a real persistence check.

    Returns 200 only when the persistence backend answered the read-only probe
    within the configured deadline. Every failure — backend error, response
    deadline exceeded, absent repository, or exhausted admission capacity — maps
    to the same fixed, sanitised 503 body; backend details (exception messages,
    paths, credentials, DSNs, connection details) are never exposed.
    """
    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return _readiness_response(ready=False)

    # Use the runtime this application created in its lifespan; fall back to the
    # module-level defaults when the lifespan never started (for example a test
    # client that is not entered as a context manager).
    runtime = getattr(request.app.state, "readiness_runtime", None)
    executor = runtime.executor if runtime is not None else _READY_EXECUTOR
    slots = runtime.slots if runtime is not None else _READY_SLOTS

    # Non-blocking admission control: refuse excess work instead of queueing it.
    if not slots.acquire(blocking=False):
        logger.warning("Readiness probe rejected: admission capacity exhausted")
        return _readiness_response(ready=False)

    try:
        future = executor.submit(repository.probe)
    except Exception as exc:  # noqa: BLE001 - scheduling failure must fail closed
        slots.release()
        logger.warning("Readiness probe could not be scheduled (%s)", type(exc).__name__)
        return _readiness_response(ready=False)

    # The slot is held until the probe genuinely completes, not until the
    # response is sent, so a timed-out probe does not free capacity early.
    future.add_done_callback(lambda _future: slots.release())

    try:
        future.result(timeout=_readiness_timeout_seconds())
    except concurrent.futures.TimeoutError:
        # ``concurrent.futures.TimeoutError`` is the builtin ``TimeoutError``, so
        # this branch also catches a probe that raised ``TimeoutError`` itself. A
        # finished future means the probe failed on its own; only an unfinished
        # future is a genuine response-deadline expiry. Both yield the same fixed
        # 503 body, but the distinction is kept in the log for operability.
        if future.done():
            logger.warning("Readiness probe failed (TimeoutError)")
        else:
            logger.warning("Readiness probe exceeded the response deadline")
        return _readiness_response(ready=False)
    except Exception as exc:  # noqa: BLE001 - any probe failure means "not ready"
        logger.warning("Readiness probe failed (%s)", type(exc).__name__)
        return _readiness_response(ready=False)
    return _readiness_response(ready=True)


def _get_ingestion_limits(request: Request) -> IngestionLimits:
    """Return the effective ingestion limits configured on the application."""
    limits = getattr(request.app.state, "ingestion_limits", None)
    return limits if isinstance(limits, IngestionLimits) else load_ingestion_limits()


async def _read_body_within_limit(request: Request, limit: int) -> Optional[bytes]:
    """Read the request body, aborting as soon as it exceeds *limit* bytes.

    The body is consumed from the ASGI stream one chunk at a time and reading
    stops the moment the accumulated size would exceed *limit*, so an oversized
    or chunked request is never fully buffered or parsed. Returns ``None`` when
    the limit is exceeded (the caller maps this to ``413 payload_too_large``).
    ``Content-Length`` is not trusted here — it may be absent (chunked) or
    understated — so the limit is enforced against the bytes actually received.
    """
    chunks: List[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def create_incident(request: Request) -> JSONResponse:
    """POST /incidents - Ingest a JSON-inline incident bundle.

    Disabled by default: the endpoint must be explicitly enabled via the
    ``SENTINEL_ALLOW_INCIDENT_INGESTION`` opt-in (or ``create_app``). When
    disabled it returns a documented 404 without touching the filesystem.

    Enabling this endpoint does **not** add authentication; it is intended for
    trusted/local deployments only. Ingestion never starts an investigation —
    clients use POST /investigations afterwards.
    """
    if not bool(getattr(request.app.state, "ingestion_enabled", False)):
        return error_json_response(
            404,
            "ingestion_disabled",
            "Incident bundle ingestion is disabled. Set "
            "SENTINEL_ALLOW_INCIDENT_INGESTION=true to enable it.",
        )

    # Ownership boundary (Mission 28.1.2): ingestion is a user-facing
    # operation, so a trustworthy identity is required even though bundles
    # themselves carry no owner.
    _user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    limits = _get_ingestion_limits(request)

    # Early guard: reject an oversized request before reading the body.
    declared_length = request.headers.get("content-length")
    if declared_length:
        try:
            declared = int(declared_length)
        except (TypeError, ValueError):
            return error_json_response(400, "invalid_json", "Invalid Content-Length header.")
        if declared > limits.max_request_bytes:
            return error_json_response(
                413, "payload_too_large", "Request body exceeds the configured limit."
            )

    try:
        import anyio
        raw_body = anyio.from_thread.run(
            _read_body_within_limit, request, limits.max_request_bytes
        )
    except Exception:
        return error_json_response(400, "invalid_json", "Could not read the request body.")

    if raw_body is None:
        return error_json_response(
            413, "payload_too_large", "Request body exceeds the configured limit."
        )

    try:
        decoded = raw_body.decode("utf-8") if raw_body else ""
    except UnicodeDecodeError:
        return error_json_response(400, "invalid_json", "Request body must be UTF-8 encoded JSON.")

    try:
        body = parse_json_object_strict(decoded)
    except DuplicateJsonKeyError as exc:
        return error_json_response(400, "invalid_json", str(exc))
    except MalformedRequestError as exc:
        return error_json_response(400, "invalid_json", str(exc))

    if not body:
        return error_json_response(400, "invalid_ingest_request", "Request body must be a JSON object.")

    try:
        req_model = IncidentBundleIngestRequest.model_validate(body)
    except Exception as exc:
        return error_json_response(400, "invalid_ingest_request", str(exc))

    incidents_root = Path(getattr(request.app.state, "incidents_root", Path("incidents")))
    repository = getattr(request.app.state, "repository", None)

    def _registry_guard() -> None:
        """Veto the publish when the incident is running or actively leased.

        Executed by the ingestion service while it holds the active-claim lock,
        so an investigation cannot be claimed between this check and the publish.
        """
        if req_model.incident_id in _ACTIVE_INVESTIGATIONS:
            raise IncidentBusyError(
                f"Incident '{req_model.incident_id}' is currently running an investigation."
            )
        if repository is not None:
            state = repository.load(req_model.incident_id)
            if state is not None and state.is_lease_active():
                raise IncidentBusyError(
                    f"Incident '{req_model.incident_id}' is actively leased by another worker."
                )

    try:
        ingested = ingest_incident_bundle(
            incidents_root,
            req_model.incident_id,
            req_model.files,
            overwrite=req_model.overwrite,
            limits=limits,
            registry_lock=_ACTIVE_LOCK,
            registry_guard=_registry_guard,
        )
    except OverwriteUnsupportedError as exc:
        return error_json_response(409, "overwrite_not_supported", str(exc))
    except MalformedRequestError as exc:
        return error_json_response(400, "invalid_ingest_request", str(exc))
    except (IncidentBusyError, IncidentConflictError) as exc:
        return error_json_response(409, "conflict", str(exc))
    except InvalidBundlePathError as exc:
        return error_json_response(400, "invalid_file_path", str(exc))
    except PayloadTooLargeError as exc:
        return error_json_response(413, "payload_too_large", str(exc))
    except InvalidIncidentBundleError as exc:
        return error_json_response(400, "invalid_incident_bundle", str(exc))
    except StorageUnavailableError as exc:
        return error_json_response(503, "storage_unavailable", str(exc))

    root_name = incidents_root.name or "incidents"
    resp_model = IncidentBundleIngestResponse(
        incident_id=ingested.incident_id,
        bundle_path=f"{root_name}/{ingested.incident_id}",
        evidence_sources=list(ingested.evidence_sources),
    )
    return JSONResponse(
        status_code=201,
        content=resp_model.model_dump(),
        headers={"Location": f"/investigations/{ingested.incident_id}"},
    )


def create_investigation(request: Request) -> JSONResponse:
    """POST /investigations - Run an incident investigation.

    Default: synchronous execution (200 OK with full result).
    Opt-in async: send ``Prefer: respond-async`` header for 202 Accepted.
    """
    try:
        raw_body = getattr(request, "_body", None)
        if raw_body is None:
            import anyio
            raw_body = anyio.from_thread.run(request.body)
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return error_json_response(400, "invalid_json", "Malformed JSON request body.")

    if not isinstance(body, dict):
        return error_json_response(400, "invalid_json", "Request body must be a JSON object.")

    try:
        req_model = CreateInvestigationRequest.model_validate(body)
        incident_id = req_model.incident_id
    except Exception as e:
        # Never echo the raw validation error: Pydantic embeds the offending
        # input value (possibly a token) and any unexpected field name (such as
        # ``credential_ref``). sanitize_validation_error strips both.
        return error_json_response(400, "invalid_incident_id", sanitize_validation_error(e))

    # Ownership boundary (Mission 28.1.2): the investigation owner comes from
    # the authenticated principal only — never from the request body.
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    incidents_root = Path(getattr(request.app.state, "incidents_root", Path("incidents")))
    candidate_path = incidents_root / incident_id

    # Symlink rejection: symlinked incident directories are strictly forbidden
    if candidate_path.is_symlink():
        return error_json_response(400, "invalid_incident_id", "Symlinked incident directories are not allowed.")

    if not candidate_path.is_dir():
        return error_json_response(404, "incident_not_found", f"Incident directory '{incident_id}' not found.")

    # Canonical path containment check
    resolved_candidate = candidate_path.resolve()
    resolved_root = incidents_root.resolve()
    if resolved_candidate.parent != resolved_root or candidate_path.name != incident_id:
        return error_json_response(400, "invalid_incident_id", "Incident ID must identify a direct child directory.")

    # Mission 18 preflight: an invalid bundle is rejected before any state is
    # created, any lease is acquired, or any LLM-backed stage runs — for both
    # the synchronous and the asynchronous dispatch paths.
    # InvalidIncidentBundleError is mapped to 400 invalid_incident_bundle by the
    # exception handler registered in api/app.py.
    require_valid_incident_bundle(candidate_path, expected_id=incident_id)

    # Optional GitHub association: resolve before any state is created or any
    # slot is claimed, so an unknown/unusable connection fails fast and can
    # never silently degrade to bundle-only mode. The owner/repository are
    # taken from the stored connection, and the read-only client is the
    # server-configured one.
    github_source: Optional[GitHubContextSource] = None
    if req_model.github_connection_id is not None:
        github_source, github_error = _resolve_github_context(
            request, req_model.github_connection_id, req_model.github_ref, owner_user_id
        )
        if github_error is not None:
            return github_error

    repository = getattr(request.app.state, "repository", None)
    llm_client = getattr(request.app.state, "llm_client", None)

    # PostgreSQL foreign keys require the owner to exist in ``users`` before
    # any owned record is persisted.
    provision_error = provision_user(request, owner_user_id)  # type: ignore[arg-type]
    if provision_error is not None:
        return provision_error

    # A persisted investigation owned by somebody else must not reveal its
    # existence through the create path's 409 collision response either.
    if repository is not None:
        colliding = repository.load(incident_id)
        if colliding is not None and not owner_matches(
            colliding.owner_user_id, owner_user_id  # type: ignore[arg-type]
        ):
            return error_json_response(
                404, "investigation_not_found", f"Investigation '{incident_id}' not found."
            )

    # --- Async opt-in: Prefer: respond-async or ?async=true ---
    prefer_header = request.headers.get("prefer", "").strip().lower()
    async_param = request.query_params.get("async", "").strip().lower()
    is_async = prefer_header == PREFER_ASYNC_HEADER_VALUE or async_param in ("true", "1")

    if is_async:
        # Claim process-local slot and validate no existing persisted state
        _claim_investigation(incident_id, repository, allow_resume=False)
        # Persist initial RUNNING state with durable lease BEFORE returning 202
        # so the investigation is immediately queryable and leased under the same worker_id.
        import uuid as _uuid
        worker_id = f"worker-{_uuid.uuid4().hex[:8]}"
        try:
            initial_state = InvestigationState(
                incident_id=incident_id, owner_user_id=owner_user_id
            )
            if github_source is not None:
                # Persist the requested association before dispatch so a later
                # resume re-attaches to the same connection and ref.
                initial_state.metadata[GITHUB_ASSOCIATION_METADATA_KEY] = (
                    _github_association_record(github_source)
                )
            initial_state.acquire_lease(owner_id=worker_id, ttl_seconds=300)
            if repository is not None:
                repository.save(initial_state)
        except ConcurrencyError as ce:
            _release_investigation(incident_id)
            logger.warning("OCC conflict during async create for '%s': %s", incident_id, ce)
            return error_json_response(409, "conflict", str(ce))
        except PersistenceError as pe:
            _release_investigation(incident_id)
            logger.error("Persistence error during async create for '%s': %s", incident_id, pe)
            return error_json_response(503, "persistence_unavailable", str(pe))
        except Exception as setup_exc:
            _release_investigation(incident_id)
            logger.error("Async setup failed for '%s': %s", incident_id, setup_exc)
            return error_json_response(
                500,
                "internal_error",
                "Failed to initialize async investigation state.",
            )
        # Schedule the real pipeline as a background task with the exact same worker_id.
        # _run_investigation_background releases the process-local claim in its finally.
        bg = BackgroundTask(
            _run_investigation_background,
            incident_id,
            candidate_path,
            repository,
            llm_client,
            worker_id,
            github_source,
            owner_user_id,
            getattr(request.app.state, "knowledge_retriever", None),
        )
        return _build_accepted_response(incident_id, request, background=bg)

    # --- Default: synchronous execution ---
    _claim_investigation(incident_id, repository, allow_resume=False)

    try:
        orchestrator = IncidentOrchestrator(
            llm_client=llm_client,
            non_interactive=True,
            repository=repository,
            github_context=github_source,
            owner_user_id=owner_user_id,
            knowledge_retriever=getattr(
                request.app.state, "knowledge_retriever", None
            ),
        )
        result = orchestrator.investigate(candidate_path)
    finally:
        _release_investigation(incident_id)

    return _project_investigation_result(incident_id, result, orchestrator.state)


def resume_investigation(request: Request) -> JSONResponse:
    """POST /investigations/{investigation_id}/resume - Resume an interrupted/failed investigation.

    Default: synchronous execution (200 OK with full result).
    Opt-in async: send ``Prefer: respond-async`` header for 202 Accepted.
    """
    raw_id = request.path_params.get("investigation_id", "")
    try:
        safe_id = _validate_id_param(raw_id)
    except HTTPException as he:
        return error_json_response(he.status_code, "invalid_investigation_id", str(he.detail))

    incidents_root = Path(getattr(request.app.state, "incidents_root", Path("incidents")))
    candidate_path = incidents_root / safe_id

    # Symlink rejection
    if candidate_path.is_symlink():
        return error_json_response(400, "invalid_incident_id", "Symlinked incident directories are not allowed.")

    if not candidate_path.is_dir():
        return error_json_response(404, "incident_not_found", f"Incident directory '{safe_id}' not found.")

    # Canonical path containment check
    resolved_candidate = candidate_path.resolve()
    resolved_root = incidents_root.resolve()
    if resolved_candidate.parent != resolved_root or candidate_path.name != safe_id:
        return error_json_response(400, "invalid_incident_id", "Incident ID must identify a direct child directory.")

    # Mission 18 preflight: validate the bundle before any lease is acquired or
    # any LLM-backed stage runs, on both the synchronous and asynchronous paths.
    require_valid_incident_bundle(candidate_path, expected_id=safe_id)

    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(503, "persistence_unavailable", "Persistence repository is required for resume.")

    # Ownership boundary (Mission 28.1.2): a foreign-owned investigation is
    # indistinguishable from a missing one. A missing state falls through to
    # _claim_investigation, which produces the existing 404 semantics.
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error
    existing_for_owner = repository.load(safe_id)
    if existing_for_owner is not None and not owner_matches(
        existing_for_owner.owner_user_id, owner_user_id  # type: ignore[arg-type]
    ):
        return error_json_response(
            404, "investigation_not_found", f"Investigation '{safe_id}' not found."
        )

    llm_client = getattr(request.app.state, "llm_client", None)

    # --- Async opt-in: Prefer: respond-async or ?async=true ---
    prefer_header = request.headers.get("prefer", "").strip().lower()
    async_param = request.query_params.get("async", "").strip().lower()
    is_async = prefer_header == PREFER_ASYNC_HEADER_VALUE or async_param in ("true", "1")

    if is_async:
        # Validate resumability (404, 409 for completed/active lease) before
        # returning 202 — this ensures error semantics are identical to sync.
        _claim_investigation(safe_id, repository, allow_resume=True)
        # Re-attach to the original GitHub association, if any. An association
        # that can no longer be resolved is an explicit client error rather than
        # a silent fall back to bundle-only mode.
        github_source, github_error = _resume_github_context(
            request, repository, safe_id, owner_user_id
        )
        if github_error is not None:
            _release_investigation(safe_id)
            return github_error
        # Acquire durable execution ownership in repository BEFORE returning 202
        import uuid as _uuid
        worker_id = f"worker-{_uuid.uuid4().hex[:8]}"
        try:
            existing_state = repository.load(safe_id)
            if existing_state is None:
                _release_investigation(safe_id)
                return error_json_response(404, "investigation_not_found", f"Investigation '{safe_id}' not found.")

            if not existing_state.acquire_lease(owner_id=worker_id, ttl_seconds=300):
                lease_owner = getattr(existing_state, "lease_owner", None) or "another worker"
                _release_investigation(safe_id)
                return error_json_response(
                    409,
                    "conflict",
                    f"Investigation '{safe_id}' has an active lease held by '{lease_owner}'.",
                )

            # Record original status for telemetry before transitioning to RUNNING
            orig_status = (
                existing_state.status.value
                if hasattr(existing_state.status, "value")
                else str(existing_state.status)
            )
            existing_state.metadata["resumed_from_status"] = orig_status
            existing_state.current_stage = None
            existing_state.status = IncidentStatus.RUNNING
            existing_state.error = None

            # Persist durable lease under OCC protection
            repository.save(existing_state)
        except ConcurrencyError as ce:
            _release_investigation(safe_id)
            logger.warning("OCC conflict during async resume for '%s': %s", safe_id, ce)
            return error_json_response(409, "conflict", str(ce))
        except PersistenceError as pe:
            _release_investigation(safe_id)
            logger.error("Persistence error during async resume for '%s': %s", safe_id, pe)
            return error_json_response(503, "persistence_unavailable", str(pe))
        except Exception as exc:
            _release_investigation(safe_id)
            logger.exception("Unexpected error acquiring lease for async resume of '%s': %s", safe_id, exc)
            return error_json_response(500, "internal_error", "Failed to acquire execution ownership for resume.")

        # _claim_investigation registered the slot; background task will release it.
        bg = BackgroundTask(
            _run_resume_background,
            safe_id,
            candidate_path,
            repository,
            llm_client,
            worker_id,
            github_source,
            owner_user_id,
            getattr(request.app.state, "knowledge_retriever", None),
        )
        return _build_accepted_response(safe_id, request, background=bg)

    # --- Default: synchronous execution ---
    _claim_investigation(safe_id, repository, allow_resume=True)

    # Re-attach to the original GitHub association, if any (see async branch).
    github_source, github_error = _resume_github_context(
        request, repository, safe_id, owner_user_id
    )
    if github_error is not None:
        _release_investigation(safe_id)
        return github_error

    try:
        orchestrator = IncidentOrchestrator(
            llm_client=llm_client,
            non_interactive=True,
            repository=repository,
            github_context=github_source,
            owner_user_id=owner_user_id,
            knowledge_retriever=getattr(
                request.app.state, "knowledge_retriever", None
            ),
        )
        result = orchestrator.resume(investigation_id=safe_id, incident_dir=candidate_path)
    finally:
        _release_investigation(safe_id)

    return _project_investigation_result(safe_id, result, orchestrator.state)


def submit_approval(request: Request) -> JSONResponse:
    """POST /investigations/{investigation_id}/approval - Record human approval for a fix proposal."""
    raw_id = request.path_params.get("investigation_id", "")
    try:
        safe_id = _validate_id_param(raw_id)
    except HTTPException as he:
        return error_json_response(he.status_code, "invalid_investigation_id", str(he.detail))

    try:
        raw_body = getattr(request, "_body", None)
        if raw_body is None:
            import anyio
            raw_body = anyio.from_thread.run(request.body)
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return error_json_response(400, "invalid_json", "Malformed JSON request body.")

    if not isinstance(body, dict):
        return error_json_response(400, "invalid_json", "Request body must be a JSON object.")

    try:
        req_model = SubmitApprovalRequest.model_validate(body)
    except Exception as e:
        return error_json_response(400, "invalid_approval_request", str(e))

    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(503, "persistence_unavailable", "Persistence repository is not configured.")

    # Ownership boundary (Mission 28.1.2): the reviewer is the authenticated
    # principal — never the client-supplied ``reviewer`` string — and a
    # foreign-owned investigation is indistinguishable from a missing one.
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    state = repository.load(safe_id)
    if state is None or not owner_matches(state.owner_user_id, owner_user_id):  # type: ignore[arg-type]
        return error_json_response(404, "investigation_not_found", f"Investigation '{safe_id}' not found.")

    with _ACTIVE_LOCK:
        if safe_id in _ACTIVE_INVESTIGATIONS:
            raise HTTPException(
                status_code=409,
                detail="Cannot record approval while investigation is actively running.",
            )

    if state.is_lease_active():
        raise HTTPException(
            status_code=409,
            detail="Cannot record approval while investigation is actively running under an active lease.",
        )

    # Confirm proposal exists in this investigation
    matching_proposal = next(
        (p for p in state.proposals if hasattr(p, "proposal_id") and p.proposal_id == req_model.proposal_id),
        None,
    )
    if matching_proposal is None:
        fix_stage = state.stages.get("fix_proposals")
        proposals_raw = (fix_stage.output.get("proposals") or []) if (fix_stage and isinstance(fix_stage.output, dict)) else []
        matching_proposal = next(
            (p for p in proposals_raw if isinstance(p, dict) and p.get("proposal_id") == req_model.proposal_id),
            None,
        )

    if matching_proposal is None:
        return error_json_response(
            404,
            "proposal_not_found",
            f"Proposal '{req_model.proposal_id}' not found in investigation '{safe_id}'.",
        )

    # Protect prior human decisions from being overwritten.
    # Automated default records have approved_by == "human" and default note text.
    existing_record = next(
        (a for a in state.approvals if hasattr(a, "proposal_id") and a.proposal_id == req_model.proposal_id),
        None,
    )
    if existing_record is not None:
        notes_text = getattr(existing_record, "notes", "") or ""
        is_automated_default = (
            getattr(existing_record, "approved_by", "") == "human"
            and "defaulting to rejected" in notes_text.lower()
        )
        if not is_automated_default:
            prior_reviewer = getattr(existing_record, "approved_by", "unknown")
            prior_status = getattr(existing_record, "status", "UNKNOWN")
            return error_json_response(
                409,
                "proposal_already_reviewed",
                f"Proposal '{req_model.proposal_id}' has already been reviewed by '{prior_reviewer}' with decision '{prior_status}'. Prior human decisions cannot be overwritten.",
            )

    # Build schema-validated approval record
    decision_str = req_model.decision
    status_str = "APPROVED" if decision_str == "approved" else "REJECTED"
    record_dict = _build_approval_record(
        proposal_id=req_model.proposal_id,
        decision=decision_str,
        approved_by=owner_user_id,
        notes=req_model.notes,
    )
    appr_model = ApprovalRecord.from_dict(record_dict)

    state.update_approval(appr_model)

    # Update approvals stage output if present to maintain summary consistency
    if "approvals" in state.stages and isinstance(state.stages["approvals"].output, dict):
        appr_out = state.stages["approvals"].output
        records_list = appr_out.get("approvals") or []
        updated_records = []
        found = False
        for r in records_list:
            if isinstance(r, dict) and r.get("proposal_id") == req_model.proposal_id:
                updated_records.append(record_dict)
                found = True
            else:
                updated_records.append(r)
        if not found:
            updated_records.append(record_dict)
        appr_out["approvals"] = updated_records
        approved_count = sum(1 for r in updated_records if isinstance(r, dict) and r.get("status") == "APPROVED")
        rejected_count = sum(1 for r in updated_records if isinstance(r, dict) and r.get("status") == "REJECTED")
        appr_out["summary"] = {
            "total": len(updated_records),
            "approved": approved_count,
            "rejected": rejected_count,
        }

    # Capture the decision-time context as an immutable snapshot, but only on a
    # backend that can persist it atomically with the state write. The snapshot
    # is derived from the *same* state that is about to be saved, so it records
    # exactly the proposal, hypothesis, evidence and verification the reviewer
    # saw at the moment of the decision.
    snapshots = None
    if getattr(repository, "supports_approval_snapshots", False):
        snapshots = [
            _build_approval_snapshot(
                state,
                proposal_id=appr_model.proposal_id,
                decision=decision_str,
                reviewer=appr_model.approved_by,
                notes=appr_model.notes,
                timestamp=appr_model.timestamp,
            )
        ]

    # Persist updated state and its snapshot atomically (OCC concurrency check).
    # ``snapshots`` is only passed when a snapshot was actually captured, so a
    # backend whose ``save`` predates snapshots (or any custom repository) keeps
    # working with the original single-argument call.
    if snapshots:
        repository.save(state, snapshots=snapshots)
    else:
        repository.save(state)

    status_val = (
        state.status.value
        if isinstance(state.status, IncidentStatus)
        else str(state.status)
    )

    resp = SubmitApprovalResponse(
        investigation_id=safe_id,
        approval=ApprovalRecordResponse(
            proposal_id=appr_model.proposal_id,
            status=status_str,
            decision=decision_str,
            approved_by=appr_model.approved_by,
            timestamp=appr_model.timestamp,
            notes=appr_model.notes,
        ),
        status=status_val,
        human_approval_notice="HUMAN REVIEW RECORDED — fix patch has not been applied.",
    )
    return JSONResponse(status_code=200, content=resp.model_dump())


def get_approval_snapshot(request: Request) -> JSONResponse:
    """GET /investigations/{investigation_id}/approval/{proposal_id}/snapshot

    Return the immutable evidence snapshot captured when a human recorded the
    approval or rejection decision for a fix proposal.

    The snapshot is read from durable storage (never reconstructed from the
    current investigation) and its integrity digest is verified before the data
    is returned. A tampered or corrupted snapshot yields an explicit
    ``snapshot_integrity_failed`` error; a *legacy* approval with no captured
    snapshot returns ``snapshot_available=false`` with an explanatory message
    rather than silently substituting current evidence.
    """
    raw_id = request.path_params.get("investigation_id", "")
    try:
        safe_id = _validate_id_param(raw_id)
    except HTTPException as he:
        return error_json_response(he.status_code, "invalid_investigation_id", str(he.detail))

    raw_pid = str(request.path_params.get("proposal_id", "")).strip()
    if not _PROPOSAL_ID_REGEX.match(raw_pid):
        return error_json_response(
            400,
            "invalid_proposal_id",
            f"Invalid proposal_id: {raw_pid!r}. Must match ^FIX-[0-9]{{3}}$",
        )

    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(503, "persistence_unavailable", "Persistence repository is not configured.")

    state, _owner_user_id, ownership_error = owned_investigation(request, repository, safe_id)
    if ownership_error is not None:
        return ownership_error

    approval_record = next(
        (
            a
            for a in state.approvals
            if hasattr(a, "proposal_id") and a.proposal_id == raw_pid
        ),
        None,
    )
    if approval_record is None:
        return error_json_response(
            404,
            "approval_not_found",
            f"No approval decision recorded for proposal '{raw_pid}' in investigation '{safe_id}'.",
        )

    # Decision metadata comes from the approval record itself; it is never
    # derived from current investigation evidence.
    decision_val = _opt_str(getattr(approval_record, "decision", None))
    reviewer_val = _opt_str(getattr(approval_record, "approved_by", None))
    decided_at_val = _opt_str(getattr(approval_record, "timestamp", None))
    notes_val = _opt_str(getattr(approval_record, "notes", None))

    legacy_message = (
        "No historical evidence snapshot was captured for this approval decision. "
        "The decision predates snapshot capture, so the investigation context "
        "available at decision time was not recorded."
    )

    if not getattr(repository, "supports_approval_snapshots", False):
        legacy_body = ApprovalSnapshotResponse(
            investigation_id=safe_id,
            proposal_id=raw_pid,
            snapshot_available=False,
            decision=decision_val,
            reviewer=reviewer_val,
            decided_at=decided_at_val,
            notes=notes_val,
            message=legacy_message,
        )
        return JSONResponse(status_code=200, content=legacy_body.model_dump())

    try:
        snapshot = repository.load_approval_snapshot(safe_id, raw_pid)
    except SnapshotIntegrityError:
        logger.error(
            "Approval snapshot integrity verification failed for '%s/%s'.",
            safe_id,
            raw_pid,
        )
        return error_json_response(
            500,
            "snapshot_integrity_failed",
            f"Stored approval snapshot for '{raw_pid}' failed integrity verification; "
            "it may be corrupted or tampered with.",
        )

    if snapshot is None:
        legacy_body = ApprovalSnapshotResponse(
            investigation_id=safe_id,
            proposal_id=raw_pid,
            snapshot_available=False,
            decision=decision_val,
            reviewer=reviewer_val,
            decided_at=decided_at_val,
            notes=notes_val,
            message=legacy_message,
        )
        return JSONResponse(status_code=200, content=legacy_body.model_dump())

    payload = snapshot.payload if isinstance(snapshot.payload, dict) else {}
    decision_ctx = payload.get("decision")
    if not isinstance(decision_ctx, dict):
        decision_ctx = {}

    body = ApprovalSnapshotResponse(
        investigation_id=safe_id,
        proposal_id=raw_pid,
        snapshot_available=True,
        decision=_opt_str(decision_ctx.get("decision")) or decision_val,
        reviewer=_opt_str(decision_ctx.get("reviewer")) or reviewer_val,
        decided_at=_opt_str(decision_ctx.get("timestamp")) or decided_at_val,
        notes=_opt_str(decision_ctx.get("notes")),
        snapshot_version=snapshot.snapshot_version,
        integrity=ApprovalSnapshotIntegrityResponse(
            algorithm=INTEGRITY_ALGORITHM,
            hash=snapshot.integrity_hash,
            verified=True,
        ),
        snapshot=payload,
    )
    return JSONResponse(status_code=200, content=body.model_dump())


def get_investigation(request: Request) -> JSONResponse:
    """GET /investigations/{investigation_id} - Retrieve persisted investigation state."""
    raw_id = request.path_params.get("investigation_id", "")
    try:
        safe_id = _validate_id_param(raw_id)
    except HTTPException as he:
        return error_json_response(he.status_code, "invalid_investigation_id", str(he.detail))

    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(503, "persistence_unavailable", "Persistence repository is not configured.")

    state, _owner_user_id, ownership_error = owned_investigation(request, repository, safe_id)
    if ownership_error is not None:
        return ownership_error

    status_val = (
        state.status.value
        if isinstance(state.status, IncidentStatus)
        else str(state.status)
    )

    stages_projected: Dict[str, Any] = {}
    for st_name, st_res in state.stages.items():
        st_status = (
            st_res.status.value
            if hasattr(st_res.status, "value")
            else str(st_res.status)
        )
        stages_projected[st_name] = StageSummaryResponse(
            status=st_status,
            llm_calls=st_res.llm_calls,
            prompt_tokens=st_res.prompt_tokens,
            completion_tokens=st_res.completion_tokens,
            total_tokens=st_res.total_tokens,
            error=sanitize_error_message(st_res.error) if st_res.error else None,
            cache_hit=bool(getattr(st_res, "cache_hit", False) or False),
        ).model_dump()

    approvals_projected: List[Dict[str, Any]] = []
    for appr in state.approvals:
        appr_status = appr.status.value if hasattr(appr.status, "value") else str(appr.status)
        appr_decision = appr.decision.value if hasattr(appr.decision, "value") else str(appr.decision)
        approvals_projected.append(
            ApprovalRecordResponse(
                proposal_id=appr.proposal_id,
                status=appr_status,
                decision=appr_decision,
                approved_by=appr.approved_by,
                timestamp=appr.timestamp,
                notes=appr.notes,
            ).model_dump()
        )

    resp_model = GetInvestigationResponse(
        investigation_id=state.incident_id,
        status=status_val,
        current_stage=state.current_stage,
        started_at=state.started_at,
        completed_at=state.completed_at,
        error=sanitize_error_message(state.error) if state.error else None,
        llm_call_count=state.llm_call_count,
        version=state.version,
        lease_owner=getattr(state, "lease_owner", None),
        lease_expires_at=getattr(state, "lease_expires_at", None),
        stages=stages_projected,
        approvals=approvals_projected,
        github_context=_project_github_context(state),
        github_association=_project_github_association(state),
    )
    return JSONResponse(status_code=200, content=resp_model.model_dump())


def get_investigation_result(request: Request) -> JSONResponse:
    """GET /investigations/{investigation_id}/result - Retrieve the investigation diagnosis.

    Exposes the evidence, hypotheses, verification checks and fix proposals
    that are already persisted in the investigation state.  Sections that have
    not been produced yet (e.g. an investigation still in progress) are
    returned as empty lists rather than triggering an error.
    """
    raw_id = request.path_params.get("investigation_id", "")
    try:
        safe_id = _validate_id_param(raw_id)
    except HTTPException as he:
        return error_json_response(he.status_code, "invalid_investigation_id", str(he.detail))

    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(503, "persistence_unavailable", "Persistence repository is not configured.")

    state, _owner_user_id, ownership_error = owned_investigation(request, repository, safe_id)
    if ownership_error is not None:
        return ownership_error

    status_val = (
        state.status.value
        if isinstance(state.status, IncidentStatus)
        else str(state.status)
    )

    resp_model = _project_investigation_result_response(state, status_val)
    return JSONResponse(status_code=200, content=resp_model.model_dump())


def list_investigations(request: Request) -> JSONResponse:
    """GET /investigations - List the caller's investigation IDs."""
    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(503, "persistence_unavailable", "Persistence repository is not configured.")

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    ids = repository.list(owner_user_id=owner_user_id)
    resp_model = ListInvestigationsResponse(investigations=ids)
    return JSONResponse(status_code=200, content=resp_model.model_dump())
async def _stream_investigation_events(
    request: Request,
    safe_id: str,
    repository: Any,
    poll_interval: float = 0.5,
    keepalive_interval: float = 15.0,
    page_size: int = 200,
):
    """Async generator streaming durable outbox events as Server-Sent Events (SSE).

    Conforms to W3C Server-Sent Events standard and handles:
    - Keyset pagination over canonical order (created_at ASC, event_id ASC).
    - Cursor resolution from Last-Event-ID header (or last_event_id query param)
      by paging bounded chunks against stored history.
    - Delivery of historical events and live-polling in bounded pages without
      loading unbounded history into memory.
    - Periodic keep-alive comments (: keep-alive\\n\\n).
    - Draining all persisted events prior to clean closure on terminal states,
      closing only when a subsequent query confirms there are no remaining events.
    - Honest behaviour when event history is unsupported by the persistence backend.
    - Graceful cleanup on client disconnection / cancellation.

    Persistence access is deliberately off-loaded to a worker thread. This is an
    ``async`` generator, so it runs on the event loop, while every repository
    method is synchronous and may block on a database round trip. Calling them
    directly would block the single shared loop that also serves every other
    client's keep-alives, event delivery and the lifespan shutdown, so one slow
    query would stall unrelated connections. ``asyncio.to_thread`` keeps the
    blocking call off the loop; the loop stays free to service everyone else.
    """
    backend_supports = getattr(repository, "supports_event_history", True)
    if not backend_supports:
        notice_data = {
            "error": "event_history_unsupported",
            "detail": "Active persistence backend does not support durable event history.",
            "backend_supports_event_history": False,
        }
        yield _format_sse_event(event_type="notice", data=notice_data)
        return

    # Extract cursor from header or query parameter
    last_event_id = request.headers.get("last-event-id") or request.query_params.get("last_event_id")

    # Allow application state to configure intervals and page size dynamically
    poll_interval = float(getattr(request.app.state, "sse_poll_interval", poll_interval))
    keepalive_interval = float(getattr(request.app.state, "sse_keepalive_interval", keepalive_interval))
    page_size = int(getattr(request.app.state, "sse_page_size", page_size))

    def event_key(ev: Any) -> Tuple[str, str]:
        c_at = getattr(ev, "created_at", None)
        c_at_str = c_at.isoformat() if hasattr(c_at, "isoformat") else str(c_at or "")
        return (c_at_str, str(getattr(ev, "event_id", "") or ""))

    def project_sse(ev: Any) -> str:
        raw_payload = ev.payload if isinstance(ev.payload, dict) else {}
        safe_payload = _project_event_payload(raw_payload)
        timestamp = safe_payload.get("timestamp") or ev.created_at or None
        data = {
            "event_id": ev.event_id,
            "investigation_id": ev.investigation_id,
            "event_type": ev.event_type,
            "timestamp": timestamp,
            "created_at": ev.created_at,
            "processed_at": ev.processed_at,
            "status": ev.status,
            "retry_count": ev.retry_count,
            "error_message": ev.error_message,
            "payload": safe_payload,
        }
        return _format_sse_event(event_type=ev.event_type, data=data, event_id=ev.event_id)

    last_cursor: Optional[Tuple[str, str]] = None

    if last_event_id:
        # Search stored history page-by-page to resolve the cursor event
        search_cursor: Optional[Tuple[str, str]] = None
        cursor_found = False
        while True:
            try:
                batch = await asyncio.to_thread(
                    repository.list_events, safe_id, limit=page_size, after_cursor=search_cursor
                )
            except Exception as exc:
                logger.warning("Error resolving cursor for investigation %s: %s", safe_id, exc)
                yield _format_sse_event(
                    event_type="error",
                    data={"error": "event_history_error", "detail": "Failed to resolve event cursor."},
                )
                return

            if not batch:
                break

            match = next((ev for ev in batch if ev.event_id == last_event_id), None)
            if match is not None:
                cursor_found = True
                last_cursor = event_key(match)
                break

            search_cursor = event_key(batch[-1])
            if len(batch) < page_size:
                break

        if not cursor_found:
            # Cursor could not be resolved in stored history.
            # Emit explicit notice and deliver from beginning so no events are lost.
            yield f": notice: cursor '{last_event_id}' could not be resolved; delivering from beginning\n\n"
            last_cursor = None

    last_keepalive = time.monotonic()
    max_polls = getattr(request.app.state, "sse_max_polls", None)
    poll_count = 0
    first_fetch = True

    try:
        while True:
            # 1. Detect client disconnect
            if await request.is_disconnected():
                break

            # 2. Query next bounded page strictly after last_cursor
            query_succeeded = False
            try:
                events_page = await asyncio.to_thread(
                    repository.list_events, safe_id, limit=page_size, after_cursor=last_cursor
                )
                query_succeeded = True
            except Exception as exc:
                logger.warning("Error fetching events for investigation %s: %s", safe_id, exc)
                if first_fetch:
                    yield _format_sse_event(
                        event_type="error",
                        data={"error": "event_history_error", "detail": "Failed to retrieve initial event history."},
                    )
                    return
                events_page = []
            first_fetch = False

            # 3. Emit each event in canonical order and advance cursor
            for ev in events_page:
                yield project_sse(ev)
                last_cursor = event_key(ev)

            # 4. Check current investigation status for terminal states
            state = await asyncio.to_thread(repository.load, safe_id)
            is_terminal = False
            if state is not None:
                st = state.status.value if hasattr(state.status, "value") else str(state.status)
                if st in ("COMPLETED", "FAILED", "PARTIAL"):
                    is_terminal = True

            # 5. If this page was full, immediately continue to fetch subsequent pages
            if len(events_page) == page_size:
                continue

            # 6. Terminal stream handling:
            # If investigation is terminal and this query confirmed 0 remaining events, close cleanly.
            if is_terminal and query_succeeded and len(events_page) == 0:
                break

            # If investigation is terminal but events were delivered, immediately loop to confirm empty.
            if is_terminal and len(events_page) > 0:
                continue

            # 7. Check max_polls limit (used in tests for non-terminal streams)
            poll_count += 1
            if max_polls is not None and poll_count > max_polls:
                break

            # 8. Periodic keep-alive comments
            now = time.monotonic()
            if now - last_keepalive >= keepalive_interval:
                yield ": keep-alive\n\n"
                last_keepalive = now

            # 9. Sleep between polling cycles (releasing DB connection)
            await asyncio.sleep(poll_interval)

    except (asyncio.CancelledError, GeneratorExit):
        return


def list_investigation_events(request: Request) -> Union[JSONResponse, StreamingResponse]:
    """GET /investigations/{investigation_id}/events - Return event history or live stream.

    Supports HTTP content negotiation:
    - Accept: text/event-stream -> Returns Server-Sent Events (SSE) live stream
    - Accept: application/json (or default) -> Returns JSON snapshot (EventHistoryResponse)

    When the active backend does not durably store outbox events (e.g.
    FilesystemRepository):
    - JSON: returns an empty ``events`` list with ``backend_supports_event_history: false``
    - SSE: streams an informative notice event and closes cleanly
    """
    raw_id = request.path_params.get("investigation_id", "")
    try:
        safe_id = _validate_id_param(raw_id)
    except HTTPException as he:
        return error_json_response(he.status_code, "invalid_investigation_id", str(he.detail))

    repository = getattr(request.app.state, "repository", None)
    if repository is None:
        return error_json_response(
            503,
            "persistence_unavailable",
            "Persistence repository is not configured.",
        )

    # Confirm the investigation exists AND is owned by the caller before
    # returning (potentially empty) event history or starting the SSE stream,
    # so foreign-owned investigations yield the same 404 as missing ones.
    _state, _owner_user_id, ownership_error = owned_investigation(request, repository, safe_id)
    if ownership_error is not None:
        return ownership_error

    accept_header = request.headers.get("accept", "").lower()
    if "text/event-stream" in accept_header:
        poll_interval = float(getattr(request.app.state, "sse_poll_interval", 0.5))
        keepalive_interval = float(getattr(request.app.state, "sse_keepalive_interval", 15.0))
        page_size = int(getattr(request.app.state, "sse_page_size", 200))
        return StreamingResponse(
            _stream_investigation_events(
                request=request,
                safe_id=safe_id,
                repository=repository,
                poll_interval=poll_interval,
                keepalive_interval=keepalive_interval,
                page_size=page_size,
            ),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # JSON Snapshot Response (Mission 12B)
    backend_supports = getattr(repository, "supports_event_history", True)

    try:
        outbox_events = repository.list_events(safe_id)
    except Exception as exc:
        from core.persistence import PersistenceError as PE
        if isinstance(exc, PE):
            raise
        return error_json_response(
            500,
            "event_history_error",
            "An error occurred retrieving event history.",
        )

    projected: List[Dict[str, Any]] = []
    for ev in outbox_events:
        raw_payload = ev.payload if isinstance(ev.payload, dict) else {}
        safe_payload = _project_event_payload(raw_payload)
        timestamp = safe_payload.get("timestamp") or ev.created_at or None
        projected.append(
            EventHistoryItemResponse(
                event_id=ev.event_id,
                investigation_id=ev.investigation_id,
                event_type=ev.event_type,
                timestamp=timestamp,
                created_at=ev.created_at,
                processed_at=ev.processed_at,
                status=ev.status,
                retry_count=ev.retry_count,
                error_message=ev.error_message,
                payload=safe_payload,
            ).model_dump()
        )

    resp = EventHistoryResponse(
        investigation_id=safe_id,
        total=len(projected),
        events=projected,
        backend_supports_event_history=bool(backend_supports),
    )
    return JSONResponse(status_code=200, content=resp.model_dump())


# ===========================================================================
# GitHub integration (Mission 27.3.2) — read-only repository connections
#
# These routes expose Sentinel's read-only GitHub integration. The GitHub
# credential is resolved server-side from SENTINEL_GITHUB_TOKEN by the shared
# GitHubClient; a token is never accepted from a client, persisted, logged or
# returned. Every GitHub operation is a read-only GET, and every failure is
# mapped to a stable, sanitized error code.
# ===========================================================================

#: Mapping of GitHub client errors to (HTTP status, stable error code).
#: The exceptions carry only fixed, already-sanitized messages, so no raw
#: GitHub response body, request header or credential is ever surfaced.
_GITHUB_ERROR_MAP: Tuple[Tuple[type, int, str], ...] = (
    (GitHubConfigurationError, 503, "github_not_configured"),
    (GitHubRateLimitError, 429, "github_rate_limited"),
    (GitHubAuthenticationError, 502, "github_authentication_failed"),
    (GitHubPermissionError, 403, "github_permission_denied"),
    (GitHubNotFoundError, 404, "github_not_found"),
    (GitHubValidationError, 400, "invalid_github_request"),
    (GitHubUnavailableError, 503, "github_unavailable"),
    (GitHubInvalidResponseError, 502, "github_invalid_response"),
)

#: Characters permitted in a generated connection ID.
_CONNECTION_ID_SAFE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")

#: GitHub errors that prove the connection is unusable and so justify marking a
#: stored connection as ``error``. Every other error is transient or
#: inconclusive — a rate limit, a GitHub outage, a malformed response or a
#: missing server credential — and must leave the stored record untouched.
_DEFINITIVE_VERIFICATION_FAILURES: Tuple[type, ...] = (
    GitHubAuthenticationError,
    GitHubPermissionError,
    GitHubNotFoundError,
)


def _github_error_response(exc: GitHubError) -> JSONResponse:
    """Map a GitHub client error onto a sanitized HTTP response."""
    status_code, error_code = 502, "github_error"
    for exc_type, candidate_status, candidate_code in _GITHUB_ERROR_MAP:
        if isinstance(exc, exc_type):
            status_code, error_code = candidate_status, candidate_code
            break

    response = error_json_response(status_code, error_code, str(exc))
    if isinstance(exc, GitHubRateLimitError) and exc.retry_after:
        response.headers["Retry-After"] = str(exc.retry_after)
    return response


def _integration_unavailable_response() -> JSONResponse:
    """503 returned when the GitHub integration is not wired onto the app."""
    return error_json_response(
        503,
        "github_integration_unavailable",
        "The GitHub integration is not configured on this server.",
    )


def _github_client(request: Request) -> Optional[GitHubClient]:
    return getattr(request.app.state, "github_client", None)


def _integration_store(request: Request) -> Optional[IntegrationStore]:
    return getattr(request.app.state, "integration_store", None)


def _read_json_object_body(
    request: Request,
) -> Tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    """Read and parse a JSON object request body.

    Returns ``(body, None)`` on success, or ``(None, error_response)`` when the
    body is not valid JSON or is not a JSON object — the same error shape used
    by the other mutating endpoints of this API.
    """
    try:
        raw_body = getattr(request, "_body", None)
        if raw_body is None:
            import anyio
            raw_body = anyio.from_thread.run(request.body)
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        return None, error_json_response(400, "invalid_json", "Malformed JSON request body.")
    if not isinstance(body, dict):
        return None, error_json_response(400, "invalid_json", "Request body must be a JSON object.")
    return body, None


def _validate_connection_id_param(raw_id: Any) -> str:
    """Validate a GitHub connection ID path parameter."""
    if not isinstance(raw_id, str):
        raise HTTPException(status_code=400, detail="Connection ID must be a string.")
    stripped = raw_id.strip()
    if not stripped:
        raise HTTPException(status_code=400, detail="Connection ID cannot be empty.")
    if "/" in stripped or "\\" in stripped or ".." in stripped or ":" in stripped:
        raise HTTPException(status_code=400, detail="Path traversal characters detected in connection ID.")
    if not _SAFE_ID_REGEX.match(stripped):
        raise HTTPException(status_code=400, detail="Invalid connection ID format.")
    return stripped


def _connection_id_or_error(request: Request) -> Tuple[Optional[str], Optional[JSONResponse]]:
    """Extract and validate the connection ID path parameter."""
    raw_id = request.path_params.get("connection_id", "")
    try:
        return _validate_connection_id_param(raw_id), None
    except HTTPException as he:
        return None, error_json_response(he.status_code, "invalid_connection_id", str(he.detail))


def _parse_bounded_query_int(
    request: Request, name: str, default: int, minimum: int, maximum: int
) -> Tuple[Optional[int], Optional[JSONResponse]]:
    """Parse a bounded integer query parameter.

    Returns ``(value, None)`` on success, or ``(None, error_response)`` when the
    parameter is present but not an integer within ``[minimum, maximum]``.
    """
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default, None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None, error_json_response(
            400, "invalid_request", f"Query parameter '{name}' must be an integer."
        )
    if value < minimum or value > maximum:
        return None, error_json_response(
            400,
            "invalid_request",
            f"Query parameter '{name}' must be between {minimum} and {maximum}.",
        )
    return value, None


def _now_iso() -> str:
    """Current UTC time as an ISO-8601 string."""
    return datetime.now(tz=timezone.utc).isoformat()


def _build_connection_id(
    owner: str, repo: str, owner_user_id: Optional[str] = None
) -> str:
    """Derive a deterministic, collision-resistant connection ID.

    The identifier keeps a readable, lowercased ``owner-repo`` prefix but adds
    a short digest of the normalised ``owner``/``repo`` pair (plus the owning
    Sentinel user when given, so two users may connect the same GitHub
    repository without colliding on one connection ID). The digest makes
    distinct coordinates that would otherwise collapse to the same
    hyphen-joined string (e.g. ``a-b``/``c`` vs ``a``/``b-c``) yield different
    IDs, while case variants of the *same* repository still map to the same
    identifier. Any character outside the safe ID alphabet is replaced with
    ``-``.
    """
    normalised = f"{owner.lower()}\x00{repo.lower()}"
    if owner_user_id is not None:
        normalised += f"\x00{owner_user_id}"
    digest = hashlib.sha256(normalised.encode("utf-8")).hexdigest()[:10]
    base = f"{owner}-{repo}".lower()
    cleaned = "".join(
        ch if ch in _CONNECTION_ID_SAFE_CHARS else "-" for ch in base
    ).strip("-")
    # Keep the readable portion bounded so prefix + digest always fits the
    # connection-ID limit (128 characters).
    return f"gh-{cleaned[:100]}-{digest}"[:128]


def _connection_to_response(connection: GitHubConnection) -> Dict[str, Any]:
    """Project a stored connection onto the credential-free response allowlist."""
    return GitHubConnectionResponse(
        connection_id=connection.connection_id,
        provider=connection.provider,
        label=connection.label,
        owner=connection.owner,
        repo=connection.repo,
        default_branch=connection.default_branch,
        visibility=connection.visibility,
        status=connection.status,
        scopes=list(connection.scopes),
        last_verified_at=connection.last_verified_at,
        created_at=connection.created_at,
        updated_at=connection.updated_at,
    ).model_dump()


def _get_stored_connection(
    request: Request,
    connection_id: str,
    owner_user_id: Optional[str] = None,
) -> Tuple[Optional[GitHubConnection], Optional[JSONResponse]]:
    """Load a persisted connection, or return the mapped error response.

    When ``owner_user_id`` is given the lookup is owner-scoped, so a
    foreign-owned connection is indistinguishable from a missing one.
    """
    store = _integration_store(request)
    if store is None:
        return None, _integration_unavailable_response()

    try:
        connection = store.get(connection_id, owner_user_id=owner_user_id)
    except IntegrationStoreError as exc:
        return None, error_json_response(503, "integration_store_unavailable", str(exc))

    if connection is None:
        return None, error_json_response(
            404,
            "connection_not_found",
            f"GitHub connection '{connection_id}' not found.",
        )
    return connection, None


def _github_association_record(source: GitHubContextSource) -> Dict[str, Any]:
    """Build the non-secret association persisted with an investigation.

    Records only the connection identifier and the requested ref (both
    non-secret). No credential or ``credential_ref`` is ever captured.
    """
    return {
        "connection_id": str(
            getattr(source.connection, "connection_id", "") or ""
        ),
        "ref": source.ref,
    }


def _resolve_github_context(
    request: Request,
    connection_id: str,
    ref: Optional[str],
    owner_user_id: Optional[str] = None,
) -> Tuple[Optional[GitHubContextSource], Optional[JSONResponse]]:
    """Resolve an existing connection into a GitHub enrichment dependency.

    The owner/repository are read from the *stored* connection — never from
    client input — and the client is the server-configured, read-only one. An
    unknown connection (404), an unconfigured integration (503) or a connection
    that is not usable (409) yields an explicit client error so the caller can
    never silently fall back to bundle-only mode.
    """
    store = _integration_store(request)
    client = _github_client(request)
    if store is None or client is None:
        return None, _integration_unavailable_response()

    connection, error = _get_stored_connection(request, connection_id, owner_user_id)
    if error is not None:
        return None, error

    if connection.status != STATUS_CONNECTED:
        return None, error_json_response(
            409,
            "github_connection_unusable",
            f"GitHub connection '{connection_id}' is not usable "
            f"(status '{connection.status}'). Reconnect the repository before "
            "starting an investigation.",
        )

    return GitHubContextSource(client=client, connection=connection, ref=ref), None


def _resume_github_association(state: Any) -> Optional[Dict[str, Any]]:
    """Return the persisted GitHub association of a stored investigation.

    Prefers the explicit ``github_association`` record written before the first
    persist; falls back to the Phase 2 ``github_context`` snapshot (which also
    carries the connection ID and the requested ref) for investigations created
    before the association field existed. Returns ``None`` when the
    investigation was never associated with a GitHub repository.
    """
    metadata = getattr(state, "metadata", None)
    if not isinstance(metadata, dict):
        return None

    association = metadata.get(GITHUB_ASSOCIATION_METADATA_KEY)
    if isinstance(association, dict) and association.get("connection_id"):
        return {
            "connection_id": association["connection_id"],
            "ref": association.get("ref"),
        }

    snapshot = metadata.get(GITHUB_CONTEXT_METADATA_KEY)
    if isinstance(snapshot, dict) and snapshot.get("connection_id"):
        return {
            "connection_id": snapshot["connection_id"],
            "ref": snapshot.get("requested_ref"),
        }
    return None


def _resume_github_context(
    request: Request,
    repository: Optional[PersistenceRepository],
    investigation_id: str,
    owner_user_id: Optional[str] = None,
) -> Tuple[Optional[GitHubContextSource], Optional[JSONResponse]]:
    """Re-attach a resumed investigation to its original GitHub association.

    Returns ``(None, None)`` when the investigation has no GitHub association,
    so the bundle-only resume path is unchanged. When an association exists it
    is re-resolved against the integration store; a connection that can no
    longer be resolved is reported as an explicit client error rather than
    silently degrading to bundle-only mode. The orchestrator restores persisted
    GitHub evidence without re-fetching whenever a snapshot already exists.
    """
    if repository is None:
        return None, None
    state = repository.load(investigation_id)
    if state is None:
        return None, None

    association = _resume_github_association(state)
    if association is None:
        return None, None

    return _resolve_github_context(
        request, association["connection_id"], association["ref"], owner_user_id
    )


def connect_repository(request: Request) -> JSONResponse:
    """POST /integrations/github/connections — connect a GitHub repository.

    The repository is validated against GitHub before anything is persisted, so
    a connection is only created when the credential can actually read the
    repository. The response never contains a credential.
    """
    body, error = _read_json_object_body(request)
    if error is not None:
        return error

    try:
        req_model = ConnectRepositoryRequest.model_validate(body)
    except Exception as exc:
        return error_json_response(400, "invalid_request", str(exc))

    # Ownership boundary (Mission 28.1.2): the connection owner comes from the
    # authenticated principal only — never from the request body.
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    store = _integration_store(request)
    client = _github_client(request)
    if store is None or client is None:
        return _integration_unavailable_response()

    try:
        repo_info = client.validate_repository(req_model.owner, req_model.repo)
    except GitHubError as exc:
        return _github_error_response(exc)

    # PostgreSQL foreign keys require the owner to exist in ``users`` before
    # an owned connection is persisted.
    provision_error = provision_user(request, owner_user_id)  # type: ignore[arg-type]
    if provision_error is not None:
        return provision_error

    connection = GitHubConnection(
        connection_id=_build_connection_id(
            repo_info.owner, repo_info.name, owner_user_id
        ),
        owner_user_id=owner_user_id,
        label=req_model.label or f"{repo_info.owner}/{repo_info.name}",
        owner=repo_info.owner,
        repo=repo_info.name,
        default_branch=req_model.default_branch or repo_info.default_branch or "main",
        visibility=repo_info.visibility,
        status=STATUS_CONNECTED,
        scopes=[],
        last_verified_at=_now_iso(),
    )

    try:
        store.create(connection)
    except DuplicateConnectionError as exc:
        return error_json_response(409, "duplicate_connection", str(exc))
    except IntegrationStoreError as exc:
        return error_json_response(503, "integration_store_unavailable", str(exc))

    return JSONResponse(
        status_code=201,
        content=_connection_to_response(connection),
        headers={"Location": f"/integrations/github/connections/{connection.connection_id}"},
    )


def list_connections(request: Request) -> JSONResponse:
    """GET /integrations/github/connections — list the caller's connections."""
    store = _integration_store(request)
    if store is None:
        return _integration_unavailable_response()

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    try:
        connections = store.list(owner_user_id=owner_user_id)
    except IntegrationStoreError as exc:
        return error_json_response(503, "integration_store_unavailable", str(exc))

    resp = ListConnectionsResponse(
        connections=[GitHubConnectionResponse(**_connection_to_response(c)) for c in connections]
    )
    return JSONResponse(status_code=200, content=resp.model_dump())


def get_connection(request: Request) -> JSONResponse:
    """GET /integrations/github/connections/{connection_id} — retrieve one connection."""
    connection_id, error = _connection_id_or_error(request)
    if error is not None:
        return error

    connection, _owner_user_id, error = owned_connection(request, connection_id)  # type: ignore[arg-type]
    if error is not None:
        return error

    return JSONResponse(status_code=200, content=_connection_to_response(connection))  # type: ignore[arg-type]


def verify_connection(request: Request) -> JSONResponse:
    """POST /integrations/github/connections/{connection_id}/verify.

    Re-validates repository access using the shared GitHub client and records
    the outcome on the connection: ``connected`` with a fresh verification
    timestamp on success. A *definitive* access failure — revoked credential,
    missing permission, or a repository that is no longer accessible — marks
    the connection ``error``; a *transient* or inconclusive failure (rate
    limit, GitHub outage, malformed response, missing server credential) leaves
    the stored record untouched, so a temporary condition never downgrades a
    healthy connection. Revoked credentials, missing permissions and an
    unavailable GitHub service are reported as distinct error codes.
    """
    connection_id, error = _connection_id_or_error(request)
    if error is not None:
        return error

    store = _integration_store(request)
    client = _github_client(request)
    if store is None or client is None:
        return _integration_unavailable_response()

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    connection, error = _get_stored_connection(request, connection_id, owner_user_id)  # type: ignore[arg-type]
    if error is not None:
        return error

    try:
        client.validate_repository(connection.owner, connection.repo)  # type: ignore[union-attr]
    except GitHubError as exc:
        # Only definitive access failures mark the stored connection broken.
        # Transient or inconclusive failures (rate limit, GitHub outage,
        # malformed response, missing server credential) leave the record
        # untouched, so a healthy connection is never downgraded by a temporary
        # condition. The GitHub error is always returned unchanged; a failed
        # status write is logged (sanitised) and must never mask it.
        if isinstance(exc, _DEFINITIVE_VERIFICATION_FAILURES):
            try:
                store.update(connection_id, status=STATUS_ERROR)  # type: ignore[arg-type]
            except IntegrationStoreError:
                logger.warning(
                    "Failed to record verification failure for connection '%s'.",
                    connection_id,
                )
        return _github_error_response(exc)

    verified_at = _now_iso()
    try:
        updated = store.update(
            connection_id,  # type: ignore[arg-type]
            status=STATUS_CONNECTED,
            last_verified_at=verified_at,
        )
    except IntegrationStoreError as exc:
        return error_json_response(503, "integration_store_unavailable", str(exc))

    resp = VerifyConnectionResponse(
        connection=GitHubConnectionResponse(**_connection_to_response(updated)),
        verified=True,
        message="GitHub repository access verified.",
        verified_at=updated.last_verified_at,
    )
    return JSONResponse(status_code=200, content=resp.model_dump())


def disconnect_repository(request: Request) -> JSONResponse:
    """DELETE /integrations/github/connections/{connection_id} — disconnect a repository.

    Idempotent, matching the store's delete semantics: a repeated disconnect
    succeeds and reports ``deleted: false`` because no record remained.
    """
    connection_id, error = _connection_id_or_error(request)
    if error is not None:
        return error

    store = _integration_store(request)
    if store is None:
        return _integration_unavailable_response()

    # Ownership boundary: only a connection owned by the caller may be
    # deleted. A missing or foreign-owned connection is indistinguishable —
    # both yield the idempotent ``deleted: false`` response, so existence is
    # never leaked and the delete contract is preserved.
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error
    owned, _owner_id, error = owned_connection(request, connection_id)  # type: ignore[arg-type]
    if error is not None:
        # owned_connection maps a missing/foreign connection to 404; for
        # DELETE that case is the idempotent "nothing deleted" outcome.
        if getattr(error, "status_code", None) == 404:
            resp = DisconnectConnectionResponse(connection_id=connection_id, deleted=False)  # type: ignore[arg-type]
            return JSONResponse(status_code=200, content=resp.model_dump())
        return error

    try:
        store.delete(connection_id)  # type: ignore[arg-type]
    except IntegrationStoreError as exc:
        return error_json_response(503, "integration_store_unavailable", str(exc))

    resp = DisconnectConnectionResponse(connection_id=connection_id, deleted=True)  # type: ignore[arg-type]
    return JSONResponse(status_code=200, content=resp.model_dump())


def list_repository_branches(request: Request) -> JSONResponse:
    """GET /integrations/github/connections/{connection_id}/branches."""
    connection_id, error = _connection_id_or_error(request)
    if error is not None:
        return error

    per_page, error = _parse_bounded_query_int(
        request, "per_page", GITHUB_DEFAULT_PER_PAGE, 1, GITHUB_MAX_PER_PAGE
    )
    if error is not None:
        return error
    max_items, error = _parse_bounded_query_int(
        request, "max_items", GITHUB_DEFAULT_MAX_ITEMS, 1, GITHUB_MAX_MAX_ITEMS
    )
    if error is not None:
        return error

    client = _github_client(request)
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error
    connection, error = _get_stored_connection(request, connection_id, owner_user_id)  # type: ignore[arg-type]
    if error is not None:
        return error
    if client is None:
        return _integration_unavailable_response()

    try:
        branches = client.list_branches(
            connection.owner,  # type: ignore[union-attr]
            connection.repo,  # type: ignore[union-attr]
            per_page=per_page,
            max_items=max_items,
        )
    except GitHubError as exc:
        return _github_error_response(exc)

    resp = ListBranchesResponse(
        connection_id=connection_id,  # type: ignore[arg-type]
        owner=connection.owner,  # type: ignore[union-attr]
        repo=connection.repo,  # type: ignore[union-attr]
        branches=[
            GitHubBranchResponse(
                name=b.name,
                protected=b.protected,
                commit_sha=b.commit_sha,
            )
            for b in branches
        ],
    )
    return JSONResponse(status_code=200, content=resp.model_dump())


def get_repository_commit(request: Request) -> JSONResponse:
    """GET /integrations/github/connections/{connection_id}/commits[/{ref}].

    The ref may be supplied either as the trailing path segment (single-segment
    refs such as a SHA, for backwards compatibility) or as a ``?ref=`` query
    parameter. The query form is required for refs containing ``/`` (e.g.
    ``feature/add-auth``), because Starlette matches on the decoded path and a
    ``%2F`` in the path is indistinguishable from a real separator. The ref is
    passed to the GitHub client unchanged; the client remains the single source
    of ref validation (and percent-encodes it for the request).
    """
    connection_id, error = _connection_id_or_error(request)
    if error is not None:
        return error

    client = _github_client(request)
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error
    connection, error = _get_stored_connection(request, connection_id, owner_user_id)  # type: ignore[arg-type]
    if error is not None:
        return error
    if client is None:
        return _integration_unavailable_response()

    raw_ref = request.query_params.get("ref")
    if raw_ref is None:
        raw_ref = request.path_params.get("ref", "")
    ref = raw_ref.strip() if isinstance(raw_ref, str) else ""
    if not ref:
        return error_json_response(
            400,
            "invalid_request",
            "A commit ref is required (path segment or 'ref' query parameter).",
        )

    try:
        commit = client.get_commit(connection.owner, connection.repo, ref)  # type: ignore[union-attr]
    except GitHubValidationError as exc:
        # An invalid ref is a client error, not a GitHub-service failure.
        return error_json_response(400, "invalid_request", str(exc))
    except GitHubError as exc:
        return _github_error_response(exc)

    resp = GitHubCommitResponse(
        sha=commit.sha,
        message=commit.message,
        author_login=commit.author_login,
        author_name=commit.author_name,
        committed_at=commit.committed_at,
        html_url=commit.html_url,
    )
    return JSONResponse(status_code=200, content=resp.model_dump())


def list_repository_pull_requests(request: Request) -> JSONResponse:
    """GET /integrations/github/connections/{connection_id}/pull-requests."""
    connection_id, error = _connection_id_or_error(request)
    if error is not None:
        return error

    state = request.query_params.get("state", "open")
    if state not in GITHUB_PR_STATES:
        return error_json_response(
            400,
            "invalid_request",
            f"Query parameter 'state' must be one of {list(GITHUB_PR_STATES)}.",
        )

    per_page, error = _parse_bounded_query_int(
        request, "per_page", GITHUB_DEFAULT_PER_PAGE, 1, GITHUB_MAX_PER_PAGE
    )
    if error is not None:
        return error
    max_items, error = _parse_bounded_query_int(
        request, "max_items", GITHUB_DEFAULT_MAX_ITEMS, 1, GITHUB_MAX_MAX_ITEMS
    )
    if error is not None:
        return error

    client = _github_client(request)
    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error
    connection, error = _get_stored_connection(request, connection_id, owner_user_id)  # type: ignore[arg-type]
    if error is not None:
        return error
    if client is None:
        return _integration_unavailable_response()

    try:
        pull_requests = client.list_pull_requests(
            connection.owner,  # type: ignore[union-attr]
            connection.repo,  # type: ignore[union-attr]
            state=state,
            per_page=per_page,
            max_items=max_items,
        )
    except GitHubError as exc:
        return _github_error_response(exc)

    resp = ListPullRequestsResponse(
        connection_id=connection_id,  # type: ignore[arg-type]
        owner=connection.owner,  # type: ignore[union-attr]
        repo=connection.repo,  # type: ignore[union-attr]
        pull_requests=[
            GitHubPullRequestResponse(
                number=pr.number,
                title=pr.title,
                state=pr.state,
                author_login=pr.author_login,
                head_sha=pr.head_sha,
                base_branch=pr.base_branch,
                draft=pr.draft,
                html_url=pr.html_url,
                updated_at=pr.updated_at,
            )
            for pr in pull_requests
        ],
    )
    return JSONResponse(status_code=200, content=resp.model_dump())

def search_knowledge(request: Request) -> JSONResponse:
    """POST /knowledge/search - Owner-scoped hybrid knowledge retrieval.

    Returns ranked knowledge chunks (reference documentation, never incident
    evidence) for the authenticated caller only. The owner identity comes
    exclusively from ``api.identity`` — request bodies, headers and query
    parameters can never select another user's knowledge.
    """
    body, error = _read_json_object_body(request)
    if error is not None:
        return error

    try:
        req_model = KnowledgeSearchRequest.model_validate(body)
    except Exception as exc:
        return error_json_response(400, "invalid_request", sanitize_validation_error(exc))

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    retriever = getattr(request.app.state, "knowledge_retriever", None)
    if retriever is None:
        return error_json_response(
            503,
            "knowledge_unavailable",
            "Knowledge retrieval is not available on this deployment.",
        )

    try:
        response = retriever.search(
            owner_user_id=owner_user_id,
            query=req_model.query,
            top_k=req_model.top_k,
        )
    except KnowledgeInputError as exc:
        return error_json_response(400, "invalid_request", str(exc))
    except (EmbeddingError, KnowledgeRetrievalError) as exc:
        # Embedding/retrieval failures are safe server errors: internal
        # messages (provider paths, model names) are never echoed. There is
        # deliberately no keyword-only fallback.
        logger.warning(
            "Knowledge retrieval failed for owner '%s': %s",
            owner_user_id,
            type(exc).__name__,
        )
        return error_json_response(
            503,
            "knowledge_retrieval_unavailable",
            "Knowledge retrieval is temporarily unavailable.",
        )

    return JSONResponse(status_code=200, content=response.model_dump(mode="json"))


# ---------------------------------------------------------------------------
# Knowledge source management (Mission 29.6.1)
# ---------------------------------------------------------------------------

#: Allowlisted scalar fields projected from ``metadata["ingestion"]``.
_KNOWLEDGE_INGESTION_KEYS = (
    "normalised_chars",
    "chunk_count",
    "chunker_version",
    "embedding_provider",
    "embedding_model",
)

#: Allowlisted GitHub provenance keys projected from source metadata.
#: ``credential_ref`` and all other keys are never exposed.
_KNOWLEDGE_PROVENANCE_KEYS = (
    "repo_full_name",
    "commit_sha",
    "requested_ref",
    "path",
    "blob_url",
    "file_sha",
)

_MAX_PROVENANCE_VALUE_CHARS = 500


def _knowledge_store(request: Request) -> Optional[Any]:
    return getattr(request.app.state, "knowledge_store", None)


def _project_source_metadata(
    metadata: Any,
) -> tuple:
    """Project source metadata onto the API allowlist.

    Returns ``(ingestion_info, provenance)`` — both ``None`` when absent.
    Only scalar, bounded values survive; arbitrary user metadata, secrets
    and credential references are never serialised.
    """
    if not isinstance(metadata, dict):
        return None, None

    ingestion = None
    raw_ingestion = metadata.get("ingestion")
    if isinstance(raw_ingestion, dict):
        info: Dict[str, Any] = {}
        for key in _KNOWLEDGE_INGESTION_KEYS:
            value = raw_ingestion.get(key)
            if value is None:
                continue
            if key in ("normalised_chars", "chunk_count"):
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    info[key] = value
            elif isinstance(value, str) and value.strip():
                info[key] = value.strip()[:200]
        if info:
            ingestion = KnowledgeSourceIngestionInfo(**info)

    provenance = None
    prov: Dict[str, Any] = {}
    for key in _KNOWLEDGE_PROVENANCE_KEYS:
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            prov[key] = value.strip()[:_MAX_PROVENANCE_VALUE_CHARS]
    if prov:
        provenance = KnowledgeSourceProvenance(**prov)

    return ingestion, provenance


def _source_summary(source: Any, chunk_count: int) -> KnowledgeSourceSummaryResponse:
    """Build the API summary for one knowledge source row."""
    ingestion, provenance = _project_source_metadata(source.metadata)
    return KnowledgeSourceSummaryResponse(
        source_id=source.source_id,
        source_type=source.source_type,
        uri=source.uri,
        status=source.status,
        content_hash=source.content_hash,
        chunk_count=chunk_count,
        created_at=source.created_at,
        updated_at=source.updated_at,
        ingestion=ingestion,
        provenance=provenance,
    )


def _knowledge_store_or_error(request: Request):
    store = _knowledge_store(request)
    if store is None:
        return None, error_json_response(
            503,
            "knowledge_unavailable",
            "Knowledge source management is not available on this deployment.",
        )
    return store, None


def list_knowledge_sources(request: Request) -> JSONResponse:
    """GET /knowledge/sources — owner-scoped source listing.

    Optional filters: ``status``, ``source_type``, ``limit`` (1-50, default
    20), ``offset`` (0-10000, default 0). Ordering is
    ``created_at DESC, source_id DESC``; ``total`` counts all matches.
    """
    store, error = _knowledge_store_or_error(request)
    if error is not None:
        return error

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    status = request.query_params.get("status")
    if status is not None and status not in KNOWLEDGE_SOURCE_STATUSES:
        return error_json_response(
            400, "invalid_request",
            f"Query parameter 'status' must be one of "
            f"{sorted(KNOWLEDGE_SOURCE_STATUSES)}.",
        )
    source_type = request.query_params.get("source_type")
    if source_type is not None and source_type not in KNOWLEDGE_SOURCE_TYPES:
        return error_json_response(
            400, "invalid_request",
            f"Query parameter 'source_type' must be one of "
            f"{sorted(KNOWLEDGE_SOURCE_TYPES)}.",
        )
    limit, error = _parse_bounded_query_int(request, "limit", 20, 1, 50)
    if error is not None:
        return error
    offset, error = _parse_bounded_query_int(request, "offset", 0, 0, 10000)
    if error is not None:
        return error

    try:
        items, total = store.list_sources(
            owner_user_id,
            status=status,
            source_type=source_type,
            limit=limit,
            offset=offset,
        )
    except PersistenceError:
        raise
    except Exception as exc:
        logger.warning(
            "Knowledge source listing failed for owner '%s': %s",
            owner_user_id,
            type(exc).__name__,
        )
        return error_json_response(
            503,
            "knowledge_unavailable",
            "Knowledge source listing is temporarily unavailable.",
        )

    resp = ListKnowledgeSourcesResponse(
        items=[_source_summary(i.source, i.chunk_count) for i in items],
        total=total,
        limit=limit,
        offset=offset,
    )
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


def get_knowledge_source(request: Request) -> JSONResponse:
    """GET /knowledge/sources/{source_id} — owner-scoped source detail.

    Foreign-owned and nonexistent sources return the identical 404.
    """
    store, error = _knowledge_store_or_error(request)
    if error is not None:
        return error

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    source_id = request.path_params.get("source_id", "")

    try:
        source = store.get_source(owner_user_id, source_id)
        if source is None:
            return error_json_response(
                404, "source_not_found", "Knowledge source not found."
            )
        chunk_count = store.count_chunks(owner_user_id, source_id)
    except PersistenceError:
        raise
    except Exception as exc:
        logger.warning(
            "Knowledge source lookup failed for owner '%s': %s",
            owner_user_id,
            type(exc).__name__,
        )
        return error_json_response(
            503,
            "knowledge_unavailable",
            "Knowledge source detail is temporarily unavailable.",
        )

    resp = _source_summary(source, chunk_count)
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


def ingest_knowledge_source(request: Request) -> JSONResponse:
    """POST /knowledge/sources — ingest a local doc/runbook.

    Owner-scoped, synchronous. Delegates the whole normalise → chunk →
    embed → transactional-upsert pipeline to the injected
    ``KnowledgeIngestionService``; this handler only validates the request,
    resolves identity and maps errors. Quotas are enforced inside the
    store transaction, never here.
    """
    service = getattr(request.app.state, "knowledge_ingestion_service", None)
    if service is None:
        return error_json_response(
            503,
            "knowledge_unavailable",
            "Knowledge ingestion is not available on this deployment.",
        )

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    body, error = _read_json_object_body(request)
    if error is not None:
        return error

    try:
        req_model = IngestKnowledgeSourceRequest.model_validate(body)
    except Exception as exc:
        return error_json_response(400, "invalid_request", sanitize_validation_error(exc))

    try:
        result = service.ingest_document(
            owner_user_id=owner_user_id,
            source_type=req_model.source_type,
            uri=req_model.uri,
            content=req_model.content,
            metadata=req_model.metadata,
        )
    except (
        KnowledgeInputError,
        KnowledgeUriError,
        KnowledgeEncodingError,
        KnowledgeEmptyDocumentError,
        KnowledgeInvalidCharacterError,
        KnowledgeDocumentTooLargeError,
        KnowledgeChunkLimitExceededError,
    ) as exc:
        return error_json_response(400, "invalid_request", str(exc))
    except KnowledgeSourceDeletedError as exc:
        return error_json_response(409, "source_deleted", str(exc))
    except KnowledgeQuotaExceededError:
        return error_json_response(
            409,
            "knowledge_quota_exceeded",
            "The knowledge source or chunk quota for this account "
            "has been reached.",
        )
    except KnowledgeError as exc:
        # Embedding/configuration failures are safe server errors: internal
        # messages (provider paths, model names) are never echoed.
        logger.warning(
            "Knowledge ingestion failed for owner '%s': %s",
            owner_user_id,
            type(exc).__name__,
        )
        return error_json_response(
            503,
            "knowledge_ingestion_unavailable",
            "Knowledge ingestion is temporarily unavailable.",
        )
    # PersistenceError propagates to the persistence exception handler.

    # Enrich with stored timestamps/metadata via the shared store when
    # available; the ingestion result alone is sufficient otherwise.
    store = _knowledge_store(request)
    source = None
    if store is not None:
        try:
            source = store.get_source(owner_user_id, result.source_id)
        except PersistenceError:
            raise
        except Exception as exc:
            logger.warning(
                "Knowledge source re-read after ingestion failed: %s",
                type(exc).__name__,
            )
    if source is not None:
        resp = _source_summary(source, result.chunk_count)
    else:
        resp = KnowledgeSourceSummaryResponse(
            source_id=result.source_id,
            source_type=result.source_type,
            uri=result.uri,
            status=result.source_status,
            content_hash=result.content_hash,
            chunk_count=result.chunk_count,
        )

    status_code = 201 if result.outcome == "created" else 200
    return JSONResponse(status_code=status_code, content=resp.model_dump(mode="json"))


def delete_knowledge_source(request: Request) -> Response:
    """DELETE /knowledge/sources/{source_id} — owner-scoped hard delete.

    Delegates to ``PostgresKnowledgeStore.delete_source``: a single
    owner-scoped DELETE whose chunks are removed by the composite-FK
    ``ON DELETE CASCADE``. Foreign-owned and nonexistent sources return the
    identical 404; the URI key is freed for re-ingestion. Historical
    investigation reference snapshots are untouched (they live in
    investigation state, not this table).
    """
    store, error = _knowledge_store_or_error(request)
    if error is not None:
        return error

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    source_id = request.path_params.get("source_id", "")

    try:
        deleted = store.delete_source(owner_user_id, source_id)
    except PersistenceError:
        raise
    except Exception as exc:
        logger.warning(
            "Knowledge source deletion failed for owner '%s': %s",
            owner_user_id,
            type(exc).__name__,
        )
        return error_json_response(
            503,
            "knowledge_unavailable",
            "Knowledge source deletion is temporarily unavailable.",
        )

    if not deleted:
        return error_json_response(
            404, "source_not_found", "Knowledge source not found."
        )
    return Response(status_code=204)


def _github_error_in_chain(exc: BaseException) -> Optional[GitHubError]:
    """Return the first GitHubError in an exception cause chain, if any."""
    seen = 0
    current: Optional[BaseException] = exc
    while current is not None and seen < 10:
        if isinstance(current, GitHubError):
            return current
        current = current.__cause__ or current.__context__
        seen += 1
    return None


def ingest_github_knowledge_sources(request: Request) -> JSONResponse:
    """POST /knowledge/sources/github — ingest docs from a connected repo.

    Owner-scoped end to end: the connection is resolved through the
    integration store with the authenticated owner (foreign and missing
    connections are indistinguishable), then the batch is delegated to the
    injected ``GitHubDocIngestionService``, which pins one commit SHA,
    enforces path/file/aggregate limits and writes per-file transactions
    through ``PostgresKnowledgeStore.upsert_source`` (quota-enforced).
    """
    service = getattr(
        request.app.state, "knowledge_github_ingestion_service", None
    )
    if service is None:
        return error_json_response(
            503,
            "knowledge_unavailable",
            "GitHub knowledge ingestion is not available on this deployment.",
        )

    owner_user_id, identity_error = current_user_id(request)
    if identity_error is not None:
        return identity_error

    body, error = _read_json_object_body(request)
    if error is not None:
        return error

    try:
        req_model = GitHubKnowledgeIngestRequest.model_validate(body)
    except Exception as exc:
        return error_json_response(400, "invalid_request", sanitize_validation_error(exc))

    # Ownership gate before any service/GitHub work: a foreign-owned
    # connection is indistinguishable from a missing one (404), and a
    # non-connected connection is rejected (409) — same conventions as the
    # investigation GitHub context resolution.
    connection, conn_error = _get_stored_connection(
        request, req_model.connection_id, owner_user_id
    )
    if conn_error is not None:
        return conn_error
    if connection.status != STATUS_CONNECTED:
        return error_json_response(
            409,
            "github_connection_unusable",
            f"GitHub connection '{req_model.connection_id}' is not usable "
            f"(status '{connection.status}').",
        )

    try:
        result = service.ingest_documents(
            owner_user_id=owner_user_id,
            connection_id=req_model.connection_id,
            paths=req_model.paths,
            ref=req_model.ref,
        )
    except (KnowledgeInputError, KnowledgeUriError) as exc:
        return error_json_response(400, "invalid_request", str(exc))
    except KnowledgeSourceDeletedError as exc:
        return error_json_response(409, "source_deleted", str(exc))
    except KnowledgeQuotaExceededError:
        return error_json_response(
            409,
            "knowledge_quota_exceeded",
            "The knowledge source or chunk quota for this account "
            "has been reached.",
        )
    except KnowledgeError as exc:
        github_exc = _github_error_in_chain(exc)
        if github_exc is not None:
            return _github_error_response(github_exc)
        logger.warning(
            "GitHub knowledge ingestion failed for owner '%s': %s",
            owner_user_id,
            type(exc).__name__,
        )
        return error_json_response(
            503,
            "knowledge_ingestion_unavailable",
            "GitHub knowledge ingestion is temporarily unavailable.",
        )
    # PersistenceError propagates to the persistence exception handler.

    # Enrich successful outcomes with the safe source-summary projection.
    # Bounded: at most MAX_GITHUB_DOC_FILES (20) sources per batch.
    store = _knowledge_store(request)
    file_responses: List[GitHubIngestedFileResponse] = []
    for f in result.files:
        summary = None
        if (
            store is not None
            and f.source_id
            and f.outcome
            in ("ingested", "updated", "unchanged", "metadata_refreshed")
        ):
            try:
                src = store.get_source(owner_user_id, f.source_id)
                if src is not None:
                    summary = _source_summary(
                        src, store.count_chunks(owner_user_id, f.source_id)
                    )
            except PersistenceError:
                raise
            except Exception as exc:
                logger.warning(
                    "Knowledge source enrichment failed: %s",
                    type(exc).__name__,
                )
        file_responses.append(GitHubIngestedFileResponse(
            path=f.path,
            outcome=f.outcome,
            source_id=f.source_id,
            content_hash=f.content_hash,
            detail=f.detail,
            source=summary,
        ))

    resp = GitHubKnowledgeIngestResponse(
        connection_id=result.connection_id,
        owner=result.owner,
        repo=result.repo,
        requested_ref=result.requested_ref,
        commit_sha=result.commit_sha,
        files=file_responses,
        outcome_counts=result.outcome_counts(),
    )
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))
