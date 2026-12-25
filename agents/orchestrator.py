"""Sentinel Orchestrator — integrates all pipeline stages into one investigation run.

Pipeline order:
    Incident dir
        ↓
    Stage 1: Logs Agent       (1 Groq call)
    Stage 2: Metrics Agent    (1 Groq call)
    Stage 3: Code Agent       (1 Groq call)
        ↓
    Stage 4: Evidence Fusion  (0 Groq calls — deterministic)
        ↓
    Stage 5: Hypothesis Engine (1 Groq call)
        ↓
    Stage 6: Verification Agent (0 Groq calls — deterministic)
        ↓
    Stage 7: Fix Proposal Agent (1 Groq call per CONFIRMED hypothesis)
        ↓
    Stage 8: Human Approval Gate (0 Groq calls)
        ↓
    Final Investigation Result

Orchestrator LLM calls: 0.
Total expected LLM calls for a complete run: 4–5 (3 evidence + 1 hypothesis + 1 fix proposal).

Optional GitHub enrichment (Mission 27.3.3, Phase 2):
- When a GitHub context dependency is injected, deterministic EV-CODE-* evidence
  retrieved from a connected repository is appended to the Code bundle after the
  Code stage returns, and is then fused like any other bundle evidence.
- Additive only: bundle-derived evidence is always preserved and the CodeAgent
  output schema is unchanged.
- Non-fatal: a GitHub failure never changes the status of a bundle stage. The
  GitHub snapshot is recorded in InvestigationState.metadata["github_context"].
- Runs at most once per investigation; a resumed investigation does not re-fetch.
  Instead, evidence already persisted in InvestigationState.evidence is restored
  into the recomputed fusion input so a resume never silently drops it
  (see IncidentOrchestrator._enrich_code_evidence_with_github).

Safety contract:
- Patches are NEVER automatically applied.
- Ground truth is NEVER read.
- Baseline results are NEVER read.
- Non-interactive mode defaults to REJECTED (never APPROVED).
- No subprocess / shell execution.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple, TYPE_CHECKING

import jsonschema

from agents.approval_gate import ApprovalGate
from agents.bundle_validator import (
    InvalidIncidentBundleError,
    require_valid_incident_bundle,
)
from agents.code_agent import CodeAgent
from agents.fix_proposal_agent import FixProposalAgent
from agents.fix_tools import HUMAN_APPROVAL_NOTICE, collect_all_evidence_ids
from agents.github_context import ERROR_UNEXPECTED, GitHubContextProducer
from agents.hypothesis_engine import HypothesisEngine
from agents.logs_agent import LogsAgent
from agents.metrics_agent import MetricsAgent
from agents.verification_agent import VerificationAgent
from core.domain.models import IncidentStatus, StageStatus
from core.domain.state import InvestigationState
from core.integrations.github_client import redact_secret
from core.llm import LLMError, get_llm_client
from core.persistence.repository import (
    PersistenceError,
    PersistenceRepository,
    check_persistence_safety,
)
from core.events.base import DomainEvent
from core.events.bus import EventBus
from core.events.events import (
    InvestigationCompleted,
    InvestigationResumed,
    InvestigationStarted,
    StageCached,
    StageCompleted,
    StageFailed,
    StageSkipped,
    StageStarted,
)
from core.knowledge.reference import (
    DEFAULT_REFERENCE_TOP_K,
    KNOWLEDGE_REFERENCES_METADATA_KEY,
    build_retrieval_query,
    knowledge_rag_enabled as _env_knowledge_rag_enabled,
    references_from_response,
)

RESULT_SCHEMA_PATH = Path(__file__).parent.parent / "schemas" / "orchestrator_result_schema.json"

logger = logging.getLogger(__name__)

# Stage status constants
STATUS_SUCCEEDED = "SUCCEEDED"
STATUS_FAILED = "FAILED"
STATUS_SKIPPED = "SKIPPED"
STATUS_REUSED = "REUSED"

# Pipeline status constants
PIPELINE_COMPLETED = "COMPLETED"
PIPELINE_PARTIAL = "PARTIAL"
PIPELINE_FAILED = "FAILED"

# Canonical stage execution order
CANONICAL_STAGE_ORDER = [
    "logs",
    "metrics",
    "code",
    "evidence_fusion",
    "hypotheses",
    "verification",
    "fix_proposals",
    "approvals",
]


def _find_resume_stage(state: InvestigationState) -> Optional[str]:
    """Find the first incomplete or retryable stage in canonical order.

    Rules:
    - SUCCEEDED -> skip
    - REUSED / CACHED -> skip
    - FAILED -> resume from here
    - RUNNING -> resume from here
    - SKIPPED -> resume from here
    - missing -> first incomplete stage
    - If all stages completed -> None
    """
    for stage_name in CANONICAL_STAGE_ORDER:
        sr = state.stages.get(stage_name)
        if sr is None:
            return stage_name
        status = sr.status if isinstance(sr.status, str) else sr.status.value
        if status in (STATUS_SUCCEEDED, STATUS_REUSED, "CACHED"):
            continue
        return stage_name
    return None


def _load_result_schema() -> Dict[str, Any]:
    with open(RESULT_SCHEMA_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _stage_result(
    status: str,
    output: Any = None,
    error: Optional[str] = None,
    llm_calls: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cache_hit: bool = False,
) -> Dict[str, Any]:
    r: Dict[str, Any] = {
        "status": status,
        "llm_calls": llm_calls,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }
    if output is not None:
        r["output"] = output
    if error is not None:
        r["error"] = error
    if cache_hit:
        r["cache_hit"] = True
    return r


def _validate_incident_dir(incident_dir: Path) -> None:
    """Run the deterministic incident-bundle preflight before any stage starts.

    Raises:
        FileNotFoundError: the incident bundle directory does not exist.
        NotADirectoryError: the incident bundle path is not a directory.
        InvalidIncidentBundleError: the bundle violates the documented contract.
    """
    require_valid_incident_bundle(incident_dir)


def _collect_evidence_ids_from_bundle(bundle: Optional[Dict[str, Any]]) -> Set[str]:
    ids: Set[str] = set()
    if not isinstance(bundle, dict):
        return ids
    for ev in bundle.get("evidence") or []:
        if isinstance(ev, dict) and isinstance(ev.get("evidence_id"), str):
            ids.add(ev["evidence_id"])
    return ids


def _fuse_evidence(
    incident_id: str,
    logs: Optional[Dict[str, Any]],
    metrics: Optional[Dict[str, Any]],
    code: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Merge three evidence bundles into a unified list, preserving all IDs."""
    all_evidence: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    for bundle in (logs, metrics, code):
        if not isinstance(bundle, dict):
            continue
        for ev in bundle.get("evidence") or []:
            if not isinstance(ev, dict):
                continue
            eid = ev.get("evidence_id")
            if not isinstance(eid, str):
                continue
            if eid in seen_ids:
                continue
            seen_ids.add(eid)
            all_evidence.append(ev)

    return {
        "incident_id": incident_id,
        "evidence": all_evidence,
        "evidence_ids": sorted(seen_ids),
        "sources": {
            "logs": bool(logs and logs.get("evidence")),
            "metrics": bool(metrics and metrics.get("evidence")),
            "code": bool(code and code.get("evidence")),
        },
    }


def _validate_evidence_fusion(fused: Dict[str, Any]) -> List[str]:
    """Return a list of validation errors (empty = clean)."""
    errors: List[str] = []
    ids = [ev.get("evidence_id") for ev in fused.get("evidence", [])]
    if len(ids) != len(set(ids)):
        errors.append("Evidence IDs are not unique after fusion.")
    for ev in fused.get("evidence", []):
        eid = ev.get("evidence_id", "")
        if not (eid.startswith("EV-LOG-") or eid.startswith("EV-MET-") or eid.startswith("EV-CODE-")):
            errors.append(f"Unexpected evidence ID format: {eid!r}")
    return errors


# ============================================================================
# Optional GitHub repository context enrichment (Mission 27.3.3, Phase 2)
# ============================================================================

#: Key under ``InvestigationState.metadata`` holding the GitHub context snapshot.
GITHUB_CONTEXT_METADATA_KEY = "github_context"

#: Key under ``InvestigationState.metadata`` recording the *requested* GitHub
#: association (connection ID + ref) for the investigation. It is written once,
#: at the start of a run, and is never overwritten on resume, so a recovered
#: investigation always re-attaches to the same connection and ref instead of
#: silently switching repository. It contains no credential — only the
#: non-secret connection identifier and the requested ref.
GITHUB_ASSOCIATION_METADATA_KEY = "github_association"

# GitHub context snapshot status values.
GITHUB_STATUS_SUCCESS = "success"
GITHUB_STATUS_PARTIAL = "partial"
GITHUB_STATUS_FAILURE = "failure"

_CODE_EVIDENCE_ID_RE = re.compile(r"^EV-CODE-(\d+)$")


if TYPE_CHECKING:  # pragma: no cover - typing only
    from core.integrations.repository_store import GitHubConnection


@dataclass(frozen=True)
class GitHubContextSource:
    """Optional GitHub enrichment dependency for the orchestrator.

    Bundles the already-configured, read-only pieces the deterministic
    :class:`~agents.github_context.GitHubContextProducer` needs. The
    orchestrator never creates or closes the client: the caller owns the
    credential and the client lifecycle, mirroring how ``llm_client`` and
    ``repository`` are injected.
    """

    #: A configured read-only ``GitHubClient`` (owned by the caller).
    client: Any
    #: A validated, non-secret ``GitHubConnection`` record to read from.
    connection: "GitHubConnection"
    #: Optional branch, tag or commit SHA. Defaults to the connection's branch.
    ref: Optional[str] = None


def _iter_evidence_items(source: Any) -> Iterator[Any]:
    """Yield evidence items from a bundle dict, a list, or a single item."""
    if isinstance(source, dict):
        items = source.get("evidence")
        if isinstance(items, list):
            yield from items
    elif isinstance(source, (list, tuple)):
        yield from source
    elif source is not None:
        yield source


def _evidence_id_index(evidence_id: Any) -> Optional[int]:
    """Return the numeric suffix of an ``EV-CODE-NNN`` id, else None."""
    if not isinstance(evidence_id, str):
        return None
    match = _CODE_EVIDENCE_ID_RE.match(evidence_id.strip())
    if match is None:
        return None
    return int(match.group(1))


def _next_code_evidence_index(*sources: Any) -> int:
    """Return the next free ``EV-CODE-*`` index after every *source*.

    Numbering is derived from existing bundle-derived evidence rather than a
    hardcoded starting number, so GitHub evidence appended afterwards continues
    the bundle's sequence and stays unique.
    """
    highest = 0
    for source in sources:
        for item in _iter_evidence_items(source):
            evidence_id = (
                item.get("evidence_id") if isinstance(item, dict)
                else getattr(item, "evidence_id", None)
            )
            index = _evidence_id_index(evidence_id)
            if index is not None and index > highest:
                highest = index
    return highest + 1


def _bundle_evidence(code_output: Any) -> Optional[List[Dict[str, Any]]]:
    """Return the validated evidence list of a Code-stage bundle.

    Returns an empty list when the bundle carries no evidence, and ``None`` when
    the bundle is not enrichable: the value is present but is not a list, or the
    list contains a non-mapping entry. Malformed values are never coerced into
    evidence items.
    """
    if not isinstance(code_output, dict):
        return None
    raw = code_output.get("evidence")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    if not all(isinstance(item, dict) for item in raw):
        return None
    return list(raw)


def _github_provenance(item: Any) -> Optional[Dict[str, Any]]:
    """Return the nested ``github`` provenance object of an evidence item.

    GitHub-derived evidence is identified by its provenance, never by the
    ``EV-CODE-*`` prefix alone, because bundle-derived code evidence shares that
    prefix.
    """
    if isinstance(item, dict):
        provenance = item.get("github")
    else:
        provenance = getattr(item, "github", None)
        if provenance is None:
            extras = getattr(item, "model_extra", None)
            if isinstance(extras, dict):
                provenance = extras.get("github")
    return provenance if isinstance(provenance, dict) else None


def _with_github_evidence(
    code_output: Optional[Dict[str, Any]],
    github_evidence: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Return a copy of *code_output* with any new *github_evidence* appended.

    Bundle-derived evidence is preserved, the original bundle object is never
    mutated (so GitHub evidence is never written into the cached bundle
    Code-stage output), and items whose ``evidence_id`` is already present are
    not appended again, so repeated enrichment stays idempotent. A malformed
    evidence value leaves the bundle untouched.
    """
    if not github_evidence or not isinstance(code_output, dict):
        return code_output
    existing = _bundle_evidence(code_output)
    if existing is None:
        return code_output
    seen = {item.get("evidence_id") for item in existing}
    additions = [
        item
        for item in github_evidence
        if isinstance(item, dict) and item.get("evidence_id") not in seen
    ]
    if not additions:
        return code_output
    merged = dict(code_output)
    merged["evidence"] = existing + additions
    return merged


def _persisted_github_evidence(state: Any) -> List[Dict[str, Any]]:
    """Return previously persisted GitHub evidence, deduplicated by ID.

    Items are identified by their ``github`` provenance, so bundle-derived
    ``EV-CODE-*`` evidence is never mistaken for GitHub evidence.
    """
    collected: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for item in getattr(state, "evidence", None) or []:
        if _github_provenance(item) is None:
            continue
        if isinstance(item, dict):
            data: Any = dict(item)
        else:
            to_dict = getattr(item, "to_dict", None)
            data = to_dict() if callable(to_dict) else None
        if not isinstance(data, dict):
            continue
        evidence_id = data.get("evidence_id")
        if not isinstance(evidence_id, str) or evidence_id in seen:
            continue
        seen.add(evidence_id)
        collected.append(data)
    return collected


def _reference_marker_unsafe(marker: Dict[str, Any]) -> bool:
    """True when the reference marker alone would trip persistence safety.

    Runs the real ``check_persistence_safety`` scan against the serialised
    marker so a rejection can be attributed to untrusted reference content
    rather than to a genuine database or state failure.
    """
    try:
        check_persistence_safety(
            json.dumps(marker, ensure_ascii=False, default=str)
        )
    except PersistenceError:
        return True
    except Exception:
        return False
    return False


def _restore_reference_marker(
    state: InvestigationState, had_marker: bool, previous: Any
) -> None:
    "Undo a failed reference-marker write, preserving prior metadata."""
    if had_marker:
        state.metadata[KNOWLEDGE_REFERENCES_METADATA_KEY] = previous
    else:
        state.metadata.pop(KNOWLEDGE_REFERENCES_METADATA_KEY, None)


def _github_snapshot_from_result(result: Any) -> Dict[str, Any]:
    """Build the serialisable ``metadata["github_context"]`` snapshot."""
    evidence = list(getattr(result, "evidence", None) or [])
    skipped = [item.to_dict() for item in (getattr(result, "skipped", None) or [])]
    error = getattr(result, "error", None)
    truncated = bool(getattr(result, "truncated", False))
    if error is not None:
        status = GITHUB_STATUS_FAILURE
    elif truncated or skipped:
        status = GITHUB_STATUS_PARTIAL
    else:
        status = GITHUB_STATUS_SUCCESS
    return {
        "provider": "github",
        "connection_id": getattr(result, "connection_id", ""),
        "owner": getattr(result, "owner", ""),
        "repo": getattr(result, "repo", ""),
        "requested_ref": getattr(result, "requested_ref", None),
        "commit_sha": getattr(result, "commit_sha", None),
        "retrieved_at": getattr(result, "retrieved_at", None),
        "retrieved_file_count": len(getattr(result, "files", None) or []),
        "evidence_count": len(evidence),
        "skipped": skipped,
        "truncated": truncated,
        "truncation_reason": getattr(result, "truncation_reason", None),
        "total_bytes": int(getattr(result, "total_bytes", 0) or 0),
        "status": status,
        "error": error.to_dict() if error is not None else None,
    }


def _github_failure_snapshot(source: GitHubContextSource, exc: BaseException) -> Dict[str, Any]:
    """Build a sanitised snapshot for an unexpected producer failure."""
    connection = source.connection
    return {
        "provider": "github",
        "connection_id": getattr(connection, "connection_id", ""),
        "owner": getattr(connection, "owner", ""),
        "repo": getattr(connection, "repo", ""),
        "requested_ref": source.ref or getattr(connection, "default_branch", None),
        "commit_sha": None,
        "retrieved_at": None,
        "retrieved_file_count": 0,
        "evidence_count": 0,
        "skipped": [],
        "truncated": False,
        "truncation_reason": None,
        "total_bytes": 0,
        "status": GITHUB_STATUS_FAILURE,
        "error": {
            "reason": ERROR_UNEXPECTED,
            "message": redact_secret(f"{type(exc).__name__}: {exc}"),
        },
    }


# ---------------------------------------------------------------------------
# Stage-cache provenance (Mission 37.6)
#
# Cache files are envelopes::
#
#     {"_cache_version": 1,
#      "_provenance": {"provider": ..., "model": ..., "pipeline_fingerprint": ...},
#      "output": <stage output dict>}
#
# A cached stage output is reused only when the recorded provider, model and
# pipeline fingerprint all match the current execution environment. Files
# written before this format (flat stage output, no envelope) are treated as
# incompatible and re-run — their provenance is unknowable, so reuse would be
# unsafe. ``pipeline_fingerprint`` hashes the prompt-bearing and
# verification-relevant source trees (agents/, core/llm/) so prompt or
# checker-logic changes also invalidate stale stage caches.
# ---------------------------------------------------------------------------

_CACHE_VERSION = 1
_CACHE_SOURCE_DIRS = ("agents", "core/llm")


@functools.lru_cache(maxsize=1)
def _pipeline_fingerprint() -> str:
    """Hash of pipeline-relevant source files (prompts, checkers, agents)."""
    repo_root = Path(__file__).resolve().parent.parent
    h = hashlib.sha256()
    for rel in _CACHE_SOURCE_DIRS:
        base = repo_root / rel
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            h.update(str(p.relative_to(repo_root)).replace("\\", "/").encode())
            h.update(b"\0")
            try:
                h.update(p.read_bytes())
            except OSError:
                h.update(b"<unreadable>")
            h.update(b"\0")
    return h.hexdigest()[:16]


def _cache_provenance() -> Dict[str, Any]:
    """Identity under which stage caches are written and validated."""
    # Local import keeps agents/ free of a hard eval-package dependency.
    from eval.quality import benchmark_model, benchmark_provider

    return {
        "provider": benchmark_provider(),
        "model": benchmark_model(),
        "pipeline_fingerprint": _pipeline_fingerprint(),
    }


def _load_cache(path: Path, incident_id: str) -> Optional[Dict[str, Any]]:
    """Load a cached stage output if it exists, belongs to this incident, and
    was produced under a compatible provider/model/pipeline fingerprint."""
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        print(f"  [cache-skip] {path.name}: unreadable cache file — re-running stage")
        return None
    if not isinstance(data, dict):
        print(f"  [cache-skip] {path.name}: malformed cache — re-running stage")
        return None
    # Legacy flat stage output (pre-Mission-37.6): no provenance envelope.
    if data.get("_cache_version") != _CACHE_VERSION or not isinstance(
        data.get("_provenance"), dict
    ):
        print(
            f"  [cache-skip] {path.name}: legacy cache without provenance "
            "metadata — re-running stage"
        )
        return None
    cached_incident = data.get("incident_id")
    output = data.get("output")
    if not isinstance(output, dict):
        print(f"  [cache-skip] {path.name}: cache envelope missing output — re-running stage")
        return None
    # incident_id may live inside the output payload for stage outputs.
    effective_id = cached_incident or output.get("incident_id")
    if effective_id is not None and effective_id != incident_id:
        print(f"  [cache-skip] {path.name}: cache belongs to {effective_id}, not {incident_id}")
        return None
    expected = _cache_provenance()
    prov = data["_provenance"]
    mismatches = {
        k: {"cached": prov.get(k), "current": expected[k]}
        for k in ("provider", "model", "pipeline_fingerprint")
        if prov.get(k) != expected[k]
    }
    if mismatches:
        print(
            f"  [cache-skip] {path.name}: incompatible provenance {mismatches} "
            "— re-running stage"
        )
        return None
    return output


def _save_cache(path: Path, data: Dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        envelope = {
            "_cache_version": _CACHE_VERSION,
            "_provenance": _cache_provenance(),
            "output": data,
        }
        path.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
    except Exception:
        pass  # cache write failure is not fatal


def _get_token_usage_snapshot(client: Any) -> Dict[str, int]:
    if client is not None and hasattr(client, "get_session_token_usage"):
        try:
            return client.get_session_token_usage()
        except Exception:
            pass
    return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "llm_calls": 0}


def _calc_token_delta(before: Dict[str, int], after: Dict[str, int]) -> Dict[str, int]:
    return {
        "prompt_tokens": max(0, (after.get("prompt_tokens") or 0) - (before.get("prompt_tokens") or 0)),
        "completion_tokens": max(0, (after.get("completion_tokens") or 0) - (before.get("completion_tokens") or 0)),
        "total_tokens": max(0, (after.get("total_tokens") or 0) - (before.get("total_tokens") or 0)),
        "llm_calls": max(0, (after.get("llm_calls") or 0) - (before.get("llm_calls") or 0)),
    }


class IncidentOrchestrator:
    """Coordinates the full Sentinel investigation pipeline.

    The Orchestrator makes ZERO direct LLM calls. All reasoning is delegated
    to specialist agents. It is purely a coordinator.
    """

    def __init__(
        self,
        llm_client=None,
        sleep_between_stages: float = 0.0,
        non_interactive: bool = True,
        output_dir: Optional[Path] = None,
        repository: Optional[PersistenceRepository] = None,
        event_bus: Optional[EventBus] = None,
        worker_id: Optional[str] = None,
        lease_ttl: int = 300,
        github_context: Optional[GitHubContextSource] = None,
        owner_user_id: Optional[str] = None,
        knowledge_retriever=None,
        knowledge_rag_enabled: Optional[bool] = None,
    ) -> None:
        """
        Args:
            llm_client: Shared LLM client for all agents (avoids N client inits).
            sleep_between_stages: Seconds to sleep between LLM-heavy stages (rate-limit guard).
            non_interactive: If True, approval gate auto-rejects (non-interactive mode).
            output_dir: Directory for caching per-stage outputs (enables resumability).
            repository: Optional PersistenceRepository for durable InvestigationState persistence.
            event_bus: Optional EventBus for domain event publication. Defaults to None (disabled).
            worker_id: Unique worker/process ID for execution leasing.
            lease_ttl: Execution lease duration in seconds (default 300).
            github_context: Optional GitHub enrichment dependency (read-only client,
                validated connection, optional ref). When omitted, investigations run
                exactly as before and the producer is never called.
            owner_user_id: Sentinel user that owns investigations created by this
                orchestrator (Mission 28.1.2). Only applied when a brand-new
                InvestigationState is created; an existing persisted state's
                owner is never overwritten.
            knowledge_retriever: Optional KnowledgeRetriever (or compatible
                object exposing ``search(owner_user_id=, query=, top_k=)``)
                for Mission 29.5.2 reference-knowledge retrieval. Retrieved
                chunks are untrusted reference documentation — never incident
                evidence. ``None`` disables retrieval even when the feature
                flag is on.
            knowledge_rag_enabled: Feature flag override. When None the
                ``SENTINEL_KNOWLEDGE_RAG_ENABLED`` environment variable is
                read (default off). Disabled means no embedding calls and no
                retrieval queries.
        """
        self._llm_client = llm_client
        self.sleep_between_stages = float(sleep_between_stages)
        self.non_interactive = non_interactive
        self.output_dir = output_dir
        self.repository = repository
        self._repository = repository
        self._event_bus = event_bus
        self._worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self._lease_ttl = int(lease_ttl)
        self._github_context = github_context
        self._owner_user_id = owner_user_id
        self._knowledge_retriever = knowledge_retriever
        self._knowledge_rag_enabled = (
            _env_knowledge_rag_enabled()
            if knowledge_rag_enabled is None
            else bool(knowledge_rag_enabled)
        )
        self._result_schema = _load_result_schema()
        self.state: Optional[InvestigationState] = None
        self.last_state: Optional[InvestigationState] = None
        self._pending_events: List[DomainEvent] = []

    def _persist(self, state: InvestigationState) -> None:
        """Persist investigation state if repository is configured.

        Never swallows persistence exceptions.
        """
        if self._repository is not None:
            # Renew execution lease if investigation is active
            status_val = state.status if isinstance(state.status, str) else state.status.value
            if status_val in (IncidentStatus.RUNNING, "RUNNING"):
                state.renew_lease(owner_id=self._worker_id, ttl_seconds=self._lease_ttl)
            # Pass pending events to repository for atomic persistence
            events = list(self._pending_events) if self._pending_events else None
            self._repository.save(state, events=events)
            # After successful persistence, publish events to EventBus for backward compatibility
            if self._event_bus is not None and events:
                for event in events:
                    self._event_bus.publish(event)
            # Clear pending events after successful persistence
            self._pending_events.clear()

    def _record_github_association(self, state: InvestigationState) -> None:
        """Record the requested GitHub association on *state* exactly once.

        The association (non-secret connection ID + requested ref) is captured
        before the first persist so a resumed investigation can re-attach to the
        same connection and ref. It is never overwritten once present, so a
        resume can never silently switch to a different repository or ref.
        """
        if self._github_context is None or not isinstance(state.metadata, dict):
            return
        if GITHUB_ASSOCIATION_METADATA_KEY in state.metadata:
            return
        state.metadata[GITHUB_ASSOCIATION_METADATA_KEY] = {
            "connection_id": str(
                getattr(self._github_context.connection, "connection_id", "") or ""
            ),
            "ref": self._github_context.ref,
        }

    def _emit(self, event: DomainEvent) -> None:
        """Collect a domain event for atomic persistence with state.

        Events are accumulated in _pending_events and persisted atomically
        with state in _persist(). If no repository is configured, events are
        published directly to EventBus for backward compatibility.
        """
        if self._repository is not None:
            # Collect event for atomic persistence with state
            self._pending_events.append(event)
        elif self._event_bus is not None:
            # Backward compatibility: publish directly to EventBus
            self._event_bus.publish(event)

    def _make_completed_event(
        self,
        state: InvestigationState,
        pipeline_status: str,
        error: Optional[str] = None,
    ) -> InvestigationCompleted:
        """Build InvestigationCompleted from current state without altering state."""
        stages = state.stages
        ver_output = (stages.get("verification") or None)
        fix_output = (stages.get("fix_proposals") or None)
        approval_output = (stages.get("approvals") or None)

        ver_results = (ver_output.output or {}) if ver_output else {}
        fix_results = (fix_output.output or {}) if fix_output else {}
        appr_results = (approval_output.output or {}) if approval_output else {}

        confirmed = sum(
            1 for r in (ver_results.get("results") or [])
            if r.get("verdict") == "CONFIRMED"
        )
        n_proposals = len((fix_results.get("proposals") or []))
        n_approved = (appr_results.get("summary") or {}).get("approved", 0)
        total_llm_calls = sum(s.llm_calls or 0 for s in stages.values())
        total_tokens = sum(s.total_tokens or 0 for s in stages.values())

        return InvestigationCompleted(
            investigation_id=state.incident_id,
            status=pipeline_status,
            total_llm_calls=total_llm_calls,
            total_tokens=total_tokens,
            confirmed_hypotheses=confirmed,
            proposals_generated=n_proposals,
            proposals_approved=n_approved,
            error=error or state.error,
        )

    def _find_resume_stage(self, state: InvestigationState) -> Optional[str]:
        """Find the first incomplete or retryable stage in canonical order."""
        return _find_resume_stage(state)

    def _get_llm_client(self):
        if self._llm_client is None:
            self._llm_client = get_llm_client()
        return self._llm_client

    def _stage_cache_path(self, incident_id: str, stage: str) -> Optional[Path]:
        if self.output_dir is None:
            return None
        # output_dir may or may not already include incident_id.
        # If the last path component equals incident_id, don't double-nest.
        base = self.output_dir
        if base.name != incident_id:
            base = base / incident_id
        return base / f"{stage}.json"

    def _sleep(self) -> None:
        if self.sleep_between_stages > 0:
            time.sleep(self.sleep_between_stages)

    # ------------------------------------------------------------------
    # Main entry points
    # ------------------------------------------------------------------

    def investigate(self, incident_dir: Path | str) -> Dict[str, Any]:
        """Run the full pipeline for one incident.

        Returns a validated OrchestratorResult dict.
        Raises: FileNotFoundError if incident_dir does not exist.
        """
        incident_path = Path(incident_dir)
        _validate_incident_dir(incident_path)
        incident_id = incident_path.name

        # Check if an initial state was already prepared and leased by dispatch
        state: Optional[InvestigationState] = None
        if self._repository is not None:
            existing = self._repository.load(incident_id)
            if existing is not None:
                status_val = existing.status.value if hasattr(existing.status, "value") else str(existing.status)
                if status_val in ("RUNNING", IncidentStatus.RUNNING) and existing.lease_owner == self._worker_id:
                    state = existing
                    state.renew_lease(owner_id=self._worker_id, ttl_seconds=self._lease_ttl)

        if state is None:
            # Create exactly one InvestigationState for this investigation
            state = InvestigationState(
                incident_id=incident_id, owner_user_id=self._owner_user_id
            )
            # Acquire execution lease
            state.acquire_lease(owner_id=self._worker_id, ttl_seconds=self._lease_ttl)

        self.state = state
        self.last_state = state
        # Clear any pending events from previous investigation
        self._pending_events.clear()
        # Record the requested GitHub association once, before the first persist.
        self._record_github_association(state)
        # Emit InvestigationStarted before first persistence so it's in the first outbox batch
        self._emit(InvestigationStarted(
            investigation_id=incident_id,
            initial_stage="logs",
        ))
        self._persist(state)

        return self._run_pipeline(incident_path=incident_path, state=state, resume_stage="logs")

    def resume(self, investigation_id: str, incident_dir: Path | str) -> Dict[str, Any]:
        """Resume an incomplete or failed investigation from durable state.

        Args:
            investigation_id: Identifier of the investigation to resume.
            incident_dir: Path to the incident bundle directory.

        Returns:
            Validated OrchestratorResult dict.

        Raises:
            PersistenceError: If repository is unconfigured, state missing, or state completed.
            FileNotFoundError: If incident_dir does not exist.
        """
        if self._repository is None:
            raise PersistenceError("Persistence repository is required for resume")

        incident_path = Path(incident_dir)
        _validate_incident_dir(incident_path)
        if incident_path.name != investigation_id:
            raise PersistenceError(
                f"Incident directory name '{incident_path.name}' does not match investigation ID '{investigation_id}'"
            )

        state = self._repository.load(investigation_id)
        if state is None:
            raise PersistenceError(f"No persisted state found for investigation '{investigation_id}'")

        status_val = state.status if isinstance(state.status, str) else state.status.value
        if status_val in (IncidentStatus.COMPLETED, "COMPLETED"):
            raise PersistenceError(f"Cannot resume completed investigation '{investigation_id}'")

        if state.is_lease_active() and state.lease_owner != self._worker_id:
            raise PersistenceError(
                f"Cannot resume investigation '{investigation_id}': active lease held by '{state.lease_owner}'"
            )

        if not state.acquire_lease(owner_id=self._worker_id, ttl_seconds=self._lease_ttl):
            raise PersistenceError(
                f"Failed to acquire lease for investigation '{investigation_id}'"
            )

        # Reset active stage and error state for clean resumption
        state.current_stage = None
        if status_val in (IncidentStatus.FAILED, IncidentStatus.PARTIAL, "FAILED", "PARTIAL", IncidentStatus.RUNNING, "RUNNING"):
            state.status = IncidentStatus.RUNNING
            state.error = None

        self.state = state
        self.last_state = state
        # Clear any pending events from previous investigation
        self._pending_events.clear()
        # Preserve the original GitHub association (never overwritten on resume).
        self._record_github_association(state)

        resume_stage = self._find_resume_stage(state)

        orig_status = (
            state.metadata.get("resumed_from_status")
            if (hasattr(state, "metadata") and isinstance(state.metadata, dict))
            else None
        )
        resumed_from_status = orig_status or (status_val if isinstance(status_val, str) else status_val.value)
        # Emit InvestigationResumed before persistence so it's in the outbox batch
        self._emit(InvestigationResumed(
            investigation_id=investigation_id,
            resume_stage=resume_stage,
            resumed_from_status=resumed_from_status,
        ))
        # Persist the cleaned-up resume state with the InvestigationResumed event
        self._persist(state)

        return self._run_pipeline(incident_path=incident_path, state=state, resume_stage=resume_stage)

    def _run_pipeline(
        self,
        incident_path: Path,
        state: InvestigationState,
        resume_stage: Optional[str] = "logs",
    ) -> Dict[str, Any]:
        incident_id = incident_path.name

        def should_run(stage_name: str) -> bool:
            if resume_stage is None:
                return False
            resume_idx = CANONICAL_STAGE_ORDER.index(resume_stage)
            stage_idx = CANONICAL_STAGE_ORDER.index(stage_name)
            return stage_idx >= resume_idx

        def _get_stage_output(s_name: str) -> Any:
            sr = state.stages.get(s_name)
            if sr is not None and sr.status in (STATUS_SUCCEEDED, STATUS_REUSED, "CACHED"):
                return sr.output
            return None

        # Reinject previously completed outputs for downstream stages
        logs_output = _get_stage_output("logs")
        metrics_output = _get_stage_output("metrics")
        code_output = _get_stage_output("code")
        fused = _get_stage_output("evidence_fusion")
        hypotheses_output = _get_stage_output("hypotheses")
        verification_output = _get_stage_output("verification")
        proposals_bundle = _get_stage_output("fix_proposals")
        approval_output = _get_stage_output("approvals")

        # ── Stage 1: Logs ─────────────────────────────────────────────
        if should_run("logs"):
            logs_output, logs_calls, logs_stage = self._run_evidence_stage(
                stage_name="logs",
                incident_id=incident_id,
                incident_path=incident_path,
                run_fn=lambda: LogsAgent(llm_client=self._get_llm_client()).extract_evidence(incident_path),
                expected_llm_calls=1,
            )
            if logs_stage.get("status") == STATUS_REUSED:
                state.mark_cached("logs", output=logs_output)
                if logs_output:
                    state.add_evidence(logs_output)
                self._emit(StageCached(investigation_id=incident_id, stage="logs"))
                self._persist(state)
            elif logs_stage.get("status") == STATUS_SUCCEEDED:
                state.start_stage("logs")
                self._emit(StageStarted(investigation_id=incident_id, stage="logs"))
                state.complete_stage(
                    "logs",
                    output=logs_output,
                    llm_calls=logs_stage.get("llm_calls", 0),
                    prompt_tokens=logs_stage.get("prompt_tokens", 0),
                    completion_tokens=logs_stage.get("completion_tokens", 0),
                    total_tokens=logs_stage.get("total_tokens", 0),
                )
                if logs_output:
                    state.add_evidence(logs_output)
                self._emit(StageCompleted(
                    investigation_id=incident_id,
                    stage="logs",
                    llm_calls=logs_stage.get("llm_calls", 0),
                    prompt_tokens=logs_stage.get("prompt_tokens", 0),
                    completion_tokens=logs_stage.get("completion_tokens", 0),
                    total_tokens=logs_stage.get("total_tokens", 0),
                ))
                self._persist(state)
            else:
                state.start_stage("logs")
                self._emit(StageStarted(investigation_id=incident_id, stage="logs"))
                state.fail_stage("logs", error=logs_stage.get("error", "Unknown error"), output=logs_output)
                if logs_output:
                    state.add_evidence(logs_output)
                self._emit(StageFailed(
                    investigation_id=incident_id,
                    stage="logs",
                    error=logs_stage.get("error", "Unknown error"),
                ))
                self._persist(state)

        # ── Stage 2: Metrics ──────────────────────────────────────────
        if should_run("metrics"):
            self._sleep()
            metrics_output, metrics_calls, metrics_stage = self._run_evidence_stage(
                stage_name="metrics",
                incident_id=incident_id,
                incident_path=incident_path,
                run_fn=lambda: MetricsAgent(llm_client=self._get_llm_client()).extract_evidence(incident_path),
                expected_llm_calls=1,
            )
            if metrics_stage.get("status") == STATUS_REUSED:
                state.mark_cached("metrics", output=metrics_output)
                if metrics_output:
                    state.add_evidence(metrics_output)
                self._emit(StageCached(investigation_id=incident_id, stage="metrics"))
                self._persist(state)
            elif metrics_stage.get("status") == STATUS_SUCCEEDED:
                state.start_stage("metrics")
                self._emit(StageStarted(investigation_id=incident_id, stage="metrics"))
                state.complete_stage(
                    "metrics",
                    output=metrics_output,
                    llm_calls=metrics_stage.get("llm_calls", 0),
                    prompt_tokens=metrics_stage.get("prompt_tokens", 0),
                    completion_tokens=metrics_stage.get("completion_tokens", 0),
                    total_tokens=metrics_stage.get("total_tokens", 0),
                )
                if metrics_output:
                    state.add_evidence(metrics_output)
                self._emit(StageCompleted(
                    investigation_id=incident_id,
                    stage="metrics",
                    llm_calls=metrics_stage.get("llm_calls", 0),
                    prompt_tokens=metrics_stage.get("prompt_tokens", 0),
                    completion_tokens=metrics_stage.get("completion_tokens", 0),
                    total_tokens=metrics_stage.get("total_tokens", 0),
                ))
                self._persist(state)
            else:
                state.start_stage("metrics")
                self._emit(StageStarted(investigation_id=incident_id, stage="metrics"))
                state.fail_stage("metrics", error=metrics_stage.get("error", "Unknown error"), output=metrics_output)
                if metrics_output:
                    state.add_evidence(metrics_output)
                self._emit(StageFailed(
                    investigation_id=incident_id,
                    stage="metrics",
                    error=metrics_stage.get("error", "Unknown error"),
                ))
                self._persist(state)

        # ── Stage 3: Code ─────────────────────────────────────────────
        if should_run("code"):
            self._sleep()
            code_output, code_calls, code_stage = self._run_evidence_stage(
                stage_name="code",
                incident_id=incident_id,
                incident_path=incident_path,
                run_fn=lambda: CodeAgent(llm_client=self._get_llm_client()).extract_evidence(incident_path),
                expected_llm_calls=1,
            )
            if code_stage.get("status") == STATUS_REUSED:
                state.mark_cached("code", output=code_output)
                if code_output:
                    state.add_evidence(code_output)
                self._emit(StageCached(investigation_id=incident_id, stage="code"))
                self._persist(state)
            elif code_stage.get("status") == STATUS_SUCCEEDED:
                state.start_stage("code")
                self._emit(StageStarted(investigation_id=incident_id, stage="code"))
                state.complete_stage(
                    "code",
                    output=code_output,
                    llm_calls=code_stage.get("llm_calls", 0),
                    prompt_tokens=code_stage.get("prompt_tokens", 0),
                    completion_tokens=code_stage.get("completion_tokens", 0),
                    total_tokens=code_stage.get("total_tokens", 0),
                )
                if code_output:
                    state.add_evidence(code_output)
                self._emit(StageCompleted(
                    investigation_id=incident_id,
                    stage="code",
                    llm_calls=code_stage.get("llm_calls", 0),
                    prompt_tokens=code_stage.get("prompt_tokens", 0),
                    completion_tokens=code_stage.get("completion_tokens", 0),
                    total_tokens=code_stage.get("total_tokens", 0),
                ))
                self._persist(state)
            else:
                state.start_stage("code")
                self._emit(StageStarted(investigation_id=incident_id, stage="code"))
                state.fail_stage("code", error=code_stage.get("error", "Unknown error"), output=code_output)
                if code_output:
                    state.add_evidence(code_output)
                self._emit(StageFailed(
                    investigation_id=incident_id,
                    stage="code",
                    error=code_stage.get("error", "Unknown error"),
                ))
                self._persist(state)

        # ── Optional GitHub context enrichment (Phase 2) ──────────────
        # Runs immediately after the Code stage returns and outside
        # _run_evidence_stage's run_fn, so a GitHub failure can never mark an
        # otherwise successful bundle Code stage as FAILED. Only the local
        # bundle used by downstream stages is enriched; the persisted/cached
        # Code-stage output is left untouched.
        code_output, github_recorded = self._enrich_code_evidence_with_github(
            incident_path=incident_path,
            code_output=code_output,
            state=state,
        )
        if github_recorded:
            self._persist(state)

        # ── Stage 4: Evidence Fusion ──────────────────────────────────
        if should_run("evidence_fusion"):
            state.start_stage("evidence_fusion")
            self._emit(StageStarted(investigation_id=incident_id, stage="evidence_fusion"))
            fused = _fuse_evidence(incident_id, logs_output, metrics_output, code_output)
            fusion_errors = _validate_evidence_fusion(fused)
            if fusion_errors:
                err_msg = "; ".join(fusion_errors)
                state.fail_stage("evidence_fusion", error=err_msg, output=fused)
                state.fail(error=f"Evidence fusion failed: {err_msg}")
                self._emit(StageFailed(
                    investigation_id=incident_id,
                    stage="evidence_fusion",
                    error=err_msg,
                ))
                self._emit(self._make_completed_event(state, PIPELINE_FAILED, error=f"Evidence fusion failed: {err_msg}"))
                self._persist(state)
                return self._build_result_from_state(
                    state=state,
                    pipeline_status=PIPELINE_FAILED,
                    error=f"Evidence fusion failed: {err_msg}",
                )
            state.complete_stage("evidence_fusion", output=fused)
            cache_path = self._stage_cache_path(incident_id, "evidence_fusion")
            if cache_path:
                _save_cache(cache_path, fused)
            self._emit(StageCompleted(investigation_id=incident_id, stage="evidence_fusion"))
            self._persist(state)

        # Require at least some evidence to continue
        if not fused or not fused.get("evidence"):
            state.skip_stage("hypotheses", reason="No evidence collected; cannot generate hypotheses.")
            state.mark_partial()
            self._emit(StageSkipped(
                investigation_id=incident_id,
                stage="hypotheses",
                reason="No evidence collected; cannot generate hypotheses.",
            ))
            self._emit(self._make_completed_event(state, PIPELINE_PARTIAL, error="No evidence extracted from any source."))
            self._persist(state)
            return self._build_result_from_state(
                state=state,
                pipeline_status=PIPELINE_PARTIAL,
                error="No evidence extracted from any source.",
            )

        # ── Reference knowledge retrieval (Mission 29.5.2, optional) ──
        # Runs once, after evidence collection and before hypothesis
        # generation. The result is persisted in state.metadata so resumed
        # investigations reuse the identical context. Disabled by default;
        # failures degrade to no references and never affect the pipeline.
        reference_knowledge = self._ensure_reference_knowledge(
            state, logs_output, metrics_output, code_output
        )

        # ── Stage 5: Hypothesis Engine ────────────────────────────────
        if should_run("hypotheses"):
            self._sleep()
            hyp_cache_path = self._stage_cache_path(incident_id, "hypotheses")
            hyp_cached = _load_cache(hyp_cache_path, incident_id) if hyp_cache_path else None
            if hyp_cached is not None:
                print(f"  [reuse] hypotheses (cached)")
                hypotheses_output = hyp_cached
                state.mark_cached("hypotheses", output=hyp_cached)
                state.add_hypotheses(hypotheses_output)
                self._emit(StageCached(investigation_id=incident_id, stage="hypotheses"))
                self._persist(state)
            else:
                state.start_stage("hypotheses")
                self._emit(StageStarted(investigation_id=incident_id, stage="hypotheses"))
                hypotheses_output, hyp_calls, hyp_stage = self._run_hypothesis_stage(
                    incident_id=incident_id,
                    logs_output=logs_output,
                    metrics_output=metrics_output,
                    code_output=code_output,
                    reference_knowledge=reference_knowledge,
                )
                if hyp_stage.get("status") == STATUS_SUCCEEDED:
                    if hyp_cache_path:
                        _save_cache(hyp_cache_path, hypotheses_output)
                    state.complete_stage(
                        "hypotheses",
                        output=hypotheses_output,
                        llm_calls=hyp_stage.get("llm_calls", 0),
                        prompt_tokens=hyp_stage.get("prompt_tokens", 0),
                        completion_tokens=hyp_stage.get("completion_tokens", 0),
                        total_tokens=hyp_stage.get("total_tokens", 0),
                    )
                    state.add_hypotheses(hypotheses_output)
                    self._emit(StageCompleted(
                        investigation_id=incident_id,
                        stage="hypotheses",
                        llm_calls=hyp_stage.get("llm_calls", 0),
                        prompt_tokens=hyp_stage.get("prompt_tokens", 0),
                        completion_tokens=hyp_stage.get("completion_tokens", 0),
                        total_tokens=hyp_stage.get("total_tokens", 0),
                    ))
                    self._persist(state)
                else:
                    state.fail_stage("hypotheses", error=hyp_stage.get("error", "Hypothesis stage failed"), output=hypotheses_output)
                    self._emit(StageFailed(
                        investigation_id=incident_id,
                        stage="hypotheses",
                        error=hyp_stage.get("error", "Hypothesis stage failed"),
                    ))
                    self._persist(state)

        if state.stages.get("hypotheses") and state.stages["hypotheses"].status == STATUS_FAILED:
            state.skip_stage("verification", reason="Hypothesis stage failed; cannot verify.")
            state.mark_partial()
            self._emit(StageSkipped(
                investigation_id=incident_id,
                stage="verification",
                reason="Hypothesis stage failed; cannot verify.",
            ))
            self._emit(self._make_completed_event(state, PIPELINE_PARTIAL))
            self._persist(state)
            return self._build_result_from_state(
                state=state,
                pipeline_status=PIPELINE_PARTIAL,
            )

        # ── Stage 6: Verification ─────────────────────────────────────
        if should_run("verification"):
            ver_cache_path = self._stage_cache_path(incident_id, "verification")
            ver_cached = _load_cache(ver_cache_path, incident_id) if ver_cache_path else None
            if ver_cached is not None:
                print(f"  [reuse] verification (cached)")
                verification_output = ver_cached
                state.mark_cached("verification", output=ver_cached)
                state.add_verification_results(verification_output)
                self._emit(StageCached(investigation_id=incident_id, stage="verification"))
                self._persist(state)
            else:
                state.start_stage("verification")
                self._emit(StageStarted(investigation_id=incident_id, stage="verification"))
                verification_output, ver_stage = self._run_verification_stage(
                    incident_id=incident_id,
                    incident_path=incident_path,
                    hypotheses=hypotheses_output,
                    logs_output=logs_output,
                    metrics_output=metrics_output,
                    code_output=code_output,
                )
                if ver_stage.get("status") == STATUS_SUCCEEDED:
                    if ver_cache_path:
                        _save_cache(ver_cache_path, verification_output)
                    state.complete_stage(
                        "verification",
                        output=verification_output,
                        llm_calls=0,
                        prompt_tokens=0,
                        completion_tokens=0,
                        total_tokens=0,
                    )
                    state.add_verification_results(verification_output)
                    self._emit(StageCompleted(investigation_id=incident_id, stage="verification"))
                    self._persist(state)
                else:
                    state.fail_stage("verification", error=ver_stage.get("error", "Verification stage failed"), output=verification_output)
                    self._emit(StageFailed(
                        investigation_id=incident_id,
                        stage="verification",
                        error=ver_stage.get("error", "Verification stage failed"),
                    ))
                    self._persist(state)

        if state.stages.get("verification") and state.stages["verification"].status == STATUS_FAILED:
            state.skip_stage("fix_proposals", reason="Verification stage failed; cannot propose fixes.")
            state.mark_partial()
            self._emit(StageSkipped(
                investigation_id=incident_id,
                stage="fix_proposals",
                reason="Verification stage failed; cannot propose fixes.",
            ))
            self._emit(self._make_completed_event(state, PIPELINE_PARTIAL))
            self._persist(state)
            return self._build_result_from_state(
                state=state,
                pipeline_status=PIPELINE_PARTIAL,
            )

        # Reuse the references retrieved before the Hypothesis stage (the
        # stored marker makes this a no-op retrieval-wise). Needed here so a
        # resume that skips straight to fix_proposals still gets context.
        reference_knowledge = self._ensure_reference_knowledge(
            state, logs_output, metrics_output, code_output
        )

        # ── Stage 7: Fix Proposals ────────────────────────────────────
        if should_run("fix_proposals"):
            self._sleep()
            proposals_bundle, fix_calls, fix_stage = self._run_fix_proposal_stage(
                incident_id=incident_id,
                incident_path=incident_path,
                hypotheses=hypotheses_output,
                verification=verification_output,
                logs_output=logs_output,
                metrics_output=metrics_output,
                code_output=code_output,
                reference_knowledge=reference_knowledge,
            )
            if fix_stage.get("status") == STATUS_REUSED:
                state.mark_cached("fix_proposals", output=proposals_bundle)
                state.add_proposals(proposals_bundle)
                self._emit(StageCached(investigation_id=incident_id, stage="fix_proposals"))
                self._persist(state)
            elif fix_stage.get("status") == STATUS_SUCCEEDED:
                state.start_stage("fix_proposals")
                self._emit(StageStarted(investigation_id=incident_id, stage="fix_proposals"))
                state.complete_stage(
                    "fix_proposals",
                    output=proposals_bundle,
                    llm_calls=fix_stage.get("llm_calls", 0),
                    prompt_tokens=fix_stage.get("prompt_tokens", 0),
                    completion_tokens=fix_stage.get("completion_tokens", 0),
                    total_tokens=fix_stage.get("total_tokens", 0),
                )
                state.add_proposals(proposals_bundle)
                self._emit(StageCompleted(
                    investigation_id=incident_id,
                    stage="fix_proposals",
                    llm_calls=fix_stage.get("llm_calls", 0),
                    prompt_tokens=fix_stage.get("prompt_tokens", 0),
                    completion_tokens=fix_stage.get("completion_tokens", 0),
                    total_tokens=fix_stage.get("total_tokens", 0),
                ))
                self._persist(state)
            else:
                state.start_stage("fix_proposals")
                self._emit(StageStarted(investigation_id=incident_id, stage="fix_proposals"))
                state.fail_stage("fix_proposals", error=fix_stage.get("error", "Fix proposal failed"), output=proposals_bundle)
                if proposals_bundle:
                    state.add_proposals(proposals_bundle)
                self._emit(StageFailed(
                    investigation_id=incident_id,
                    stage="fix_proposals",
                    error=fix_stage.get("error", "Fix proposal failed"),
                ))
                self._persist(state)

        # ── Stage 8: Human Approval ───────────────────────────────────
        if should_run("approvals"):
            state.start_stage("approvals")
            self._emit(StageStarted(investigation_id=incident_id, stage="approvals"))
            approval_output, approval_stage = self._run_approval_stage(
                proposals_bundle=proposals_bundle,
            )
            if approval_stage.get("status") == STATUS_SUCCEEDED:
                state.complete_stage(
                    "approvals",
                    output=approval_output,
                    llm_calls=0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                )
                state.record_approval(approval_output)
                self._emit(StageCompleted(investigation_id=incident_id, stage="approvals"))
                self._persist(state)
            else:
                state.fail_stage("approvals", error=approval_stage.get("error", "Approval stage failed"), output=approval_output)
                if approval_output:
                    state.record_approval(approval_output)
                self._emit(StageFailed(
                    investigation_id=incident_id,
                    stage="approvals",
                    error=approval_stage.get("error", "Approval stage failed"),
                ))
                self._persist(state)

        # ── Build final result ────────────────────────────────────────
        all_failed = all(
            s.status == STATUS_FAILED
            for s in state.stages.values()
            if s.status != STATUS_SKIPPED
        )
        has_any_failure = any(s.status == STATUS_FAILED for s in state.stages.values())
        pipeline_status = (
            PIPELINE_FAILED if all_failed
            else PIPELINE_PARTIAL if has_any_failure
            else PIPELINE_COMPLETED
        )
        if pipeline_status == PIPELINE_COMPLETED:
            state.complete()
        elif pipeline_status == PIPELINE_PARTIAL:
            state.mark_partial()
        else:
            state.fail()

        # Emit terminal InvestigationCompleted before persistence for outbox pattern
        self._emit(self._make_completed_event(state, pipeline_status))
        self._persist(state)

        return self._build_result_from_state(
            state=state,
            pipeline_status=pipeline_status,
        )

    # ------------------------------------------------------------------
    # Optional GitHub context enrichment
    # ------------------------------------------------------------------

    def _ensure_reference_knowledge(
        self,
        state: InvestigationState,
        logs_output: Optional[Dict[str, Any]],
        metrics_output: Optional[Dict[str, Any]],
        code_output: Optional[Dict[str, Any]],
    ) -> Optional[List[Dict[str, Any]]]:
        """Return reference-knowledge context for Hypothesis/Fix agents.

        Mission 29.5.2: retrieval runs at most once per investigation. The
        outcome — references, or a skip/unavailable marker — is persisted in
        ``state.metadata`` so a resumed run reuses exactly the same context
        and never retrieves a different set halfway through. Retrieved
        chunks are untrusted reference documentation: they are never added
        to ``state.evidence``, never receive ``EV-*`` identifiers, and are
        never seen by deterministic verification.

        Failure behaviour: any retrieval error is logged safely (exception
        type only — never messages that could carry paths or content), an
        optional StageSkipped event is emitted, and the investigation
        continues with ``None``. Retrieval is never on the critical path.
        """
        if not self._knowledge_rag_enabled or self._knowledge_retriever is None:
            return None
        if not isinstance(state.metadata, dict):
            state.metadata = {}
        stored = state.metadata.get(KNOWLEDGE_REFERENCES_METADATA_KEY)
        if isinstance(stored, dict):
            refs = stored.get("references")
            return refs if isinstance(refs, list) else None

        owner = state.owner_user_id or self._owner_user_id
        query = build_retrieval_query(
            state.incident_id, logs_output, metrics_output, code_output
        )
        references: Optional[List[Dict[str, Any]]] = None
        if not owner:
            marker: Dict[str, Any] = {"status": "skipped", "reason": "no_owner"}
        elif query is None:
            marker = {"status": "skipped", "reason": "no_query"}
        else:
            try:
                response = self._knowledge_retriever.search(
                    owner_user_id=owner,
                    query=query,
                    top_k=DEFAULT_REFERENCE_TOP_K,
                )
                references = references_from_response(response)
                marker = {
                    "status": "ok",
                    "query": query,
                    "references": references,
                }
            except Exception as exc:  # noqa: BLE001 - RAG is optional by design
                logger.warning(
                    "Knowledge retrieval failed for investigation '%s' (%s); "
                    "continuing without reference knowledge.",
                    state.incident_id,
                    type(exc).__name__,
                )
                self._emit(StageSkipped(
                    investigation_id=state.incident_id,
                    stage="knowledge_retrieval",
                    reason="reference retrieval unavailable",
                ))
                marker = {"status": "unavailable", "reason": type(exc).__name__}

        # Persist the marker so resumes reuse it. Reference content is
        # untrusted: if persisting it trips the safety scan, degrade to a
        # minimal unavailable marker instead of failing the investigation.
        # Any other persistence failure — database outage, concurrency,
        # unrelated unsafe state — is restored and re-raised unchanged.
        had_marker = KNOWLEDGE_REFERENCES_METADATA_KEY in state.metadata
        previous_marker = state.metadata.get(KNOWLEDGE_REFERENCES_METADATA_KEY)
        state.metadata[KNOWLEDGE_REFERENCES_METADATA_KEY] = marker
        try:
            self._persist(state)
        except Exception as exc:
            _restore_reference_marker(state, had_marker, previous_marker)
            if isinstance(exc, PersistenceError) and _reference_marker_unsafe(marker):
                degraded = {
                    "status": "unavailable",
                    "reason": "PersistenceSafetyRejected",
                }
                state.metadata[KNOWLEDGE_REFERENCES_METADATA_KEY] = degraded
                try:
                    self._persist(state)
                except Exception:
                    _restore_reference_marker(state, had_marker, previous_marker)
                    raise
                logger.warning(
                    "Reference knowledge rejected by persistence safety for "
                    "investigation '%s'; continuing without reference knowledge.",
                    state.incident_id,
                )
                return None
            raise
        return references

    def _enrich_code_evidence_with_github(
        self,
        incident_path: Path,
        code_output: Optional[Dict[str, Any]],
        state: InvestigationState,
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Append deterministic GitHub-derived evidence to the Code bundle.

        Returns the (possibly enriched) Code bundle and whether a GitHub context
        snapshot was newly recorded in ``state.metadata``.

        Two responsibilities are kept separate:

        * **Fetch at most once.** When no snapshot exists yet the producer is
          called and the resulting snapshot is recorded. When a snapshot already
          exists (an earlier attempt within this run, or a previous resume) the
          producer is *not* called again, so repeated enrichment is idempotent
          and the revision recorded for the investigation never changes.
        * **Always restore.** Whenever a snapshot exists, the GitHub evidence
          already persisted in ``state.evidence`` is re-appended to a copy of the
          Code-stage fusion input. ``_fuse_evidence`` reads only the stage
          outputs, so without this a resume at or before ``evidence_fusion``
          would silently drop previously retrieved GitHub evidence from the
          recomputed fusion and every downstream hypothesis.

        A GitHub failure is never fatal: the client interaction, the snapshot
        derivation and the evidence extraction are all contained, and a failure
        snapshot is recorded instead. The returned bundle and the status of the
        bundle Code stage are never changed by a GitHub error. When no GitHub
        context dependency is configured, nothing is called and the bundle is
        returned unchanged.

        The ``metadata`` and ``evidence`` writes are local, deterministic
        persistence steps and deliberately sit *outside* the GitHub exception
        handler: they are structurally guaranteed to run for every outcome, and
        a genuine persistence or programming error is never silently swallowed.
        """
        if self._github_context is None:
            return code_output, False

        # Validate the bundle before treating it as enrichable. A malformed
        # ``evidence`` value (a non-list, or a list containing non-mappings) is
        # never coerced into evidence items; the bundle is returned untouched.
        if _bundle_evidence(code_output) is None:
            return code_output, False

        if GITHUB_CONTEXT_METADATA_KEY in state.metadata:
            # A snapshot already exists: never re-fetch, but do restore the
            # previously persisted GitHub evidence into the fusion input.
            restored = _persisted_github_evidence(state)
            return _with_github_evidence(code_output, restored), False

        start_index = _next_code_evidence_index(code_output, state.evidence)
        github_evidence: List[Dict[str, Any]] = []
        try:
            producer = GitHubContextProducer(
                self._github_context.client, start_index=start_index
            )
            result = producer.collect(
                self._github_context.connection,
                incident_path,
                ref=self._github_context.ref,
            )
            snapshot = _github_snapshot_from_result(result)
            github_evidence = [dict(item) for item in (result.evidence or [])]
        except Exception as exc:  # noqa: BLE001 - a GitHub failure is never fatal
            snapshot = _github_failure_snapshot(self._github_context, exc)
            github_evidence = []
            print(f"  [gh   ] github context failed: {snapshot['error']['reason']}")
        else:
            print(
                f"  [gh   ] github context {snapshot['status']}: "
                f"{snapshot['evidence_count']} evidence, "
                f"{snapshot['retrieved_file_count']} files "
                f"@ {snapshot['commit_sha'] or 'unresolved'}"
            )

        state.metadata[GITHUB_CONTEXT_METADATA_KEY] = snapshot
        if github_evidence:
            state.add_evidence(github_evidence)
        return _with_github_evidence(code_output, github_evidence), True

    # ------------------------------------------------------------------
    # Stage runners
    # ------------------------------------------------------------------

    def _run_evidence_stage(
        self,
        stage_name: str,
        incident_id: str,
        incident_path: Path,
        run_fn,
        expected_llm_calls: int,
    ):
        """Run one evidence-extraction stage with optional caching."""
        cache_path = self._stage_cache_path(incident_id, stage_name)
        if cache_path:
            cached = _load_cache(cache_path, incident_id)
            if cached is not None:
                print(f"  [reuse] {stage_name} (cached)")
                return cached, 0, _stage_result(
                    STATUS_REUSED,
                    output=cached,
                    llm_calls=0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cache_hit=True,
                )

        client = self._get_llm_client()
        tok_before = _get_token_usage_snapshot(client)
        try:
            print(f"  [run  ] {stage_name}...")
            output = run_fn()
            tok_after = _get_token_usage_snapshot(client)
            delta = _calc_token_delta(tok_before, tok_after)
            calls = delta["llm_calls"] or expected_llm_calls
            if cache_path:
                _save_cache(cache_path, output)
            return output, calls, _stage_result(
                STATUS_SUCCEEDED,
                output=output,
                llm_calls=calls,
                prompt_tokens=delta["prompt_tokens"],
                completion_tokens=delta["completion_tokens"],
                total_tokens=delta["total_tokens"],
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"  [FAIL ] {stage_name}: {err}")
            return None, 0, _stage_result(STATUS_FAILED, error=err)

    def _run_hypothesis_stage(
        self,
        incident_id: str,
        logs_output: Optional[Dict[str, Any]],
        metrics_output: Optional[Dict[str, Any]],
        code_output: Optional[Dict[str, Any]],
        reference_knowledge: Optional[List[Dict[str, Any]]] = None,
    ):
        client = self._get_llm_client()
        tok_before = _get_token_usage_snapshot(client)
        try:
            print("  [run  ] hypothesis_engine...")
            engine = HypothesisEngine(llm_client=client)
            hyps = engine.generate_hypotheses(
                incident_id=incident_id,
                logs_evidence=logs_output,
                metrics_evidence=metrics_output,
                code_evidence=code_output,
                reference_knowledge=reference_knowledge,
            )
            tok_after = _get_token_usage_snapshot(client)
            delta = _calc_token_delta(tok_before, tok_after)
            calls = delta["llm_calls"] or 1
            return hyps, calls, _stage_result(
                STATUS_SUCCEEDED,
                output=hyps,
                llm_calls=calls,
                prompt_tokens=delta["prompt_tokens"],
                completion_tokens=delta["completion_tokens"],
                total_tokens=delta["total_tokens"],
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"  [FAIL ] hypothesis_engine: {err}")
            return None, 0, _stage_result(STATUS_FAILED, error=err)

    def _run_verification_stage(
        self,
        incident_id: str,
        incident_path: Path,
        hypotheses: Optional[Dict[str, Any]],
        logs_output: Optional[Dict[str, Any]],
        metrics_output: Optional[Dict[str, Any]],
        code_output: Optional[Dict[str, Any]],
    ):
        try:
            print("  [run  ] verification_agent (zero Groq)...")
            agent = VerificationAgent()
            result = agent.verify(
                incident_dir=incident_path,
                hypotheses=hypotheses,
                logs_evidence=logs_output,
                metrics_evidence=metrics_output,
                code_evidence=code_output,
            )
            return result, _stage_result(
                STATUS_SUCCEEDED,
                output=result,
                llm_calls=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"  [FAIL ] verification_agent: {err}")
            return None, _stage_result(STATUS_FAILED, error=err)

    def _run_fix_proposal_stage(
        self,
        incident_id: str,
        incident_path: Path,
        hypotheses: Optional[Dict[str, Any]],
        verification: Optional[Dict[str, Any]],
        logs_output: Optional[Dict[str, Any]],
        metrics_output: Optional[Dict[str, Any]],
        code_output: Optional[Dict[str, Any]],
        reference_knowledge: Optional[List[Dict[str, Any]]] = None,
    ):
        cache_path = self._stage_cache_path(incident_id, "fix_proposals")
        if cache_path:
            cached = _load_cache(cache_path, incident_id)
            if cached is not None and isinstance(cached.get("proposals"), list):
                print(f"  [reuse] fix_proposals (cached)")
                return cached, 0, _stage_result(
                    STATUS_REUSED,
                    output=cached,
                    llm_calls=0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    cache_hit=True,
                )

        client = self._get_llm_client()
        tok_before = _get_token_usage_snapshot(client)
        try:
            print("  [run  ] fix_proposal_agent...")
            agent = FixProposalAgent(llm_client=client)
            bundle = agent.propose_fix(
                incident_dir=incident_path,
                hypotheses=hypotheses,
                verification_results=verification,
                logs_evidence=logs_output,
                metrics_evidence=metrics_output,
                code_evidence=code_output,
                reference_knowledge=reference_knowledge,
            )
            tok_after = _get_token_usage_snapshot(client)
            delta = _calc_token_delta(tok_before, tok_after)
            n_proposals = len(bundle.get("proposals") or [])
            calls = delta["llm_calls"] or n_proposals
            if cache_path and bundle.get("proposals"):
                _save_cache(cache_path, bundle)
            return bundle, calls, _stage_result(
                STATUS_SUCCEEDED,
                output=bundle,
                llm_calls=calls,
                prompt_tokens=delta["prompt_tokens"],
                completion_tokens=delta["completion_tokens"],
                total_tokens=delta["total_tokens"],
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"  [FAIL ] fix_proposal_agent: {err}")
            empty_bundle = {
                "incident_id": incident_id,
                "proposals": [],
                "validation_errors": {},
                "skipped_hypotheses": [],
            }
            return empty_bundle, 0, _stage_result(STATUS_FAILED, error=err, output=empty_bundle)

    def _run_approval_stage(self, proposals_bundle: Optional[Dict[str, Any]]):
        try:
            print("  [run  ] approval_gate...")
            if not proposals_bundle or not proposals_bundle.get("proposals"):
                result = {
                    "incident_id": proposals_bundle.get("incident_id", "unknown") if proposals_bundle else "unknown",
                    "approval_records": [],
                    "summary": {"total": 0, "approved": 0, "rejected": 0},
                }
                return result, _stage_result(
                    STATUS_SUCCEEDED,
                    output=result,
                    llm_calls=0,
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                )

            # Always non-interactive in the orchestrator unless overridden
            gate = ApprovalGate(interactive=not self.non_interactive)
            result = gate.review_all(proposals_bundle)
            return result, _stage_result(
                STATUS_SUCCEEDED,
                output=result,
                llm_calls=0,
                prompt_tokens=0,
                completion_tokens=0,
                total_tokens=0,
            )
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            print(f"  [FAIL ] approval_gate: {err}")
            fallback = {
                "incident_id": "unknown",
                "approval_records": [],
                "summary": {"total": 0, "approved": 0, "rejected": 0},
            }
            return fallback, _stage_result(STATUS_FAILED, error=err, output=fallback)

    # ------------------------------------------------------------------
    # Result builder
    # ------------------------------------------------------------------

    def _build_result_from_state(
        self,
        state: InvestigationState,
        pipeline_status: str,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Convert an InvestigationState into a backward-compatible OrchestratorResult dict."""
        stages_dict: Dict[str, Dict[str, Any]] = {}
        stage_names = [
            "logs",
            "metrics",
            "code",
            "evidence_fusion",
            "hypotheses",
            "verification",
            "fix_proposals",
            "approvals",
        ]
        for name in stage_names:
            if name in state.stages:
                st = state.stages[name]
                st_dict: Dict[str, Any] = {
                    "status": st.status if isinstance(st.status, str) else st.status.value,
                    "llm_calls": st.llm_calls,
                    "prompt_tokens": st.prompt_tokens,
                    "completion_tokens": st.completion_tokens,
                    "total_tokens": st.total_tokens,
                }
                if st.output is not None:
                    st_dict["output"] = st.output
                if st.error is not None:
                    st_dict["error"] = st.error
                if st.cache_hit:
                    st_dict["cache_hit"] = True
                stages_dict[name] = st_dict
            else:
                stages_dict[name] = _stage_result(STATUS_SKIPPED)

        total_llm_calls = sum((s.get("llm_calls") or 0) for s in stages_dict.values())
        return self._build_result(
            incident_id=state.incident_id,
            pipeline_status=pipeline_status,
            stages=stages_dict,
            total_llm_calls=total_llm_calls,
            error=error or state.error,
        )

    def _build_result(
        self,
        incident_id: str,
        pipeline_status: str,
        stages: Dict[str, Dict[str, Any]],
        total_llm_calls: int,
        error: Optional[str] = None,
    ) -> Dict[str, Any]:
        # Compute summary from stage outputs
        ver_output = (stages.get("verification") or {}).get("output") or {}
        fix_output = (stages.get("fix_proposals") or {}).get("output") or {}
        approval_output = (stages.get("approvals") or {}).get("output") or {}

        confirmed = sum(
            1 for r in (ver_output.get("results") or [])
            if r.get("verdict") == "CONFIRMED"
        )
        rejected_h = sum(
            1 for r in (ver_output.get("results") or [])
            if r.get("verdict") == "REJECTED"
        )
        inconclusive = sum(
            1 for r in (ver_output.get("results") or [])
            if r.get("verdict") == "INCONCLUSIVE"
        )
        n_proposals = len(fix_output.get("proposals") or [])
        approval_summary = approval_output.get("summary") or {}
        n_approved = approval_summary.get("approved", 0)
        n_rejected_proposals = approval_summary.get("rejected", 0)

        total_prompt_tokens = sum((s.get("prompt_tokens") or 0) for s in stages.values())
        total_completion_tokens = sum((s.get("completion_tokens") or 0) for s in stages.values())
        total_tokens = sum((s.get("total_tokens") or 0) for s in stages.values())

        result: Dict[str, Any] = {
            "incident_id": incident_id,
            "pipeline_status": pipeline_status,
            "human_approval_notice": HUMAN_APPROVAL_NOTICE,
            "llm_call_count": total_llm_calls,
            "prompt_tokens": total_prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "total_tokens": total_tokens,
            "stages": stages,
            "summary": {
                "confirmed_hypotheses": confirmed,
                "rejected_hypotheses": rejected_h,
                "inconclusive_hypotheses": inconclusive,
                "proposals_generated": n_proposals,
                "proposals_approved": n_approved,
                "proposals_rejected": n_rejected_proposals,
            },
        }
        if error:
            result["error"] = error
        else:
            result["error"] = None

        try:
            jsonschema.validate(instance=result, schema=self._result_schema)
        except jsonschema.ValidationError as exc:
            # Schema validation failure is not fatal for the result itself;
            # record it but still return the result so callers can inspect it.
            result["schema_validation_error"] = exc.message

        return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_output_dir(incident_id: str, base: Optional[Path]) -> Optional[Path]:
    if base is None:
        return None
    return base / incident_id


def _cli() -> None:
    parser = argparse.ArgumentParser(
        description="Sentinel Orchestrator — complete incident investigation pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python -m agents.orchestrator incidents/inc_01_n_plus_one_query
  python -m agents.orchestrator incidents/inc_04_memory_leak --non-interactive --sleep 2
  python -m agents.orchestrator incidents/inc_07_retry_storm --output result.json
        """,
    )
    parser.add_argument(
        "incident_dir",
        type=Path,
        help="Path to the incident bundle directory (e.g., incidents/inc_01_n_plus_one_query)",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        default=True,
        help="Run approval gate in non-interactive mode (default: True, auto-rejects all proposals).",
    )
    parser.add_argument(
        "--skip-approval",
        action="store_true",
        default=False,
        help="Skip the approval gate display. Proposals remain REJECTED. Does NOT mean auto-approve.",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help="Sleep between LLM-heavy stages to respect rate limits (default: 0).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Path to write the final JSON result.",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="Directory for caching per-stage outputs (enables resumability). E.g. eval/results/sentinel",
    )
    args = parser.parse_args()

    incident_path = args.incident_dir.resolve()
    incident_id = incident_path.name

    cache_dir: Optional[Path] = None
    if args.cache_dir:
        cache_dir = args.cache_dir / incident_id

    print(f"\n{'='*70}")
    print(f"  SENTINEL ORCHESTRATOR")
    print(f"  Incident: {incident_id}")
    print(f"  Non-interactive: {args.non_interactive}")
    print(f"  Stage sleep: {args.sleep}s")
    print(f"{'='*70}")

    orchestrator = IncidentOrchestrator(
        sleep_between_stages=args.sleep,
        non_interactive=True,  # always non-interactive from CLI; use ApprovalGate directly for interactive
        output_dir=cache_dir,
    )

    try:
        result = orchestrator.investigate(incident_path)
    except (FileNotFoundError, NotADirectoryError, InvalidIncidentBundleError) as exc:
        print(f"\n[ERROR] {exc}")
        raise SystemExit(1)

    # Print summary
    summary = result.get("summary") or {}
    print(f"\n{'='*70}")
    print(f"  RESULT: {result['pipeline_status']}")
    print(f"  LLM calls: {result['llm_call_count']}")
    print(f"  Confirmed hypotheses: {summary.get('confirmed_hypotheses', 0)}")
    print(f"  Proposals generated:  {summary.get('proposals_generated', 0)}")
    print(f"  Proposals approved:   {summary.get('proposals_approved', 0)}")
    print(f"  {HUMAN_APPROVAL_NOTICE}")
    print(f"{'='*70}\n")

    # Stage status summary
    for stage_name, stage in result.get("stages", {}).items():
        status = stage.get("status", "?")
        err = stage.get("error") or ""
        err_str = f" — {err[:80]}" if err else ""
        llm = stage.get("llm_calls", 0)
        llm_str = f" [{llm} LLM call(s)]" if llm else ""
        cache_str = " (cached)" if stage.get("cache_hit") else ""
        print(f"  {stage_name:20s} {status}{llm_str}{cache_str}{err_str}")

    # Save result
    text = json.dumps(result, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text, encoding="utf-8")
        print(f"\n[Orchestrator] Saved result to: {args.output}")
    else:
        print("\n=== ORCHESTRATOR RESULT ===")
        print(text[:3000])
        if len(text) > 3000:
            print(f"  ... [{len(text) - 3000} chars truncated — use --output to save full result]")


if __name__ == "__main__":
    _cli()
