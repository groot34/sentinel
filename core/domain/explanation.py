"""Deterministic investigation explanation and certainty projection.

Mission 30 WP-M30.1: pure, read-time derivation over data already persisted
in ``InvestigationState``. No LLM calls, no I/O, no state mutation, no
orchestration changes — the same inputs always produce the same projection,
so resumed or replayed investigations explain identically.

Three concerns live here:

1. ``select_root_cause`` — the single shared root-cause selection used by
   both the product API projection and the evaluation harness
   (``eval/run_sentinel_eval.py``). It preserves the historical selection
   semantics exactly: prefer CONFIRMED hypotheses labelled
   ``causal_role == "root_cause"``, then highest confidence within that
   pool, then the previous highest-confidence CONFIRMED behaviour, then the
   legacy fallbacks for records without verdicts.

2. ``build_explanation`` — certainty grouping (confirmed findings, likely
   causes, contributing factors, symptoms, rejected hypotheses) plus
   deterministic unresolved questions. ``causal_role`` is an LLM-generated
   *label*, never proof; it is reported verbatim (validated) and never used
   to promote a hypothesis.

3. ``project_knowledge_references`` — the knowledge-reference marker
   persisted in ``state.metadata`` projected onto an allowlisted,
   clearly-non-evidence shape. References are contextual background only:
   they never become ``EV-*`` identifiers, never satisfy verification and
   are never counted as incident evidence.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

#: Causal-role labels the hypothesis engine may emit (validated upstream in
#: ``agents/hypothesis_engine._VALID_CAUSAL_ROLES``; duplicated here so this
#: module stays dependency-free).
CAUSAL_ROLE_ROOT_CAUSE = "root_cause"
CAUSAL_ROLE_CONTRIBUTING_FACTOR = "contributing_factor"
CAUSAL_ROLE_SYMPTOM = "symptom"
CAUSAL_ROLE_UNLABELED = "unlabeled"

_VALID_CAUSAL_ROLES = frozenset(
    {CAUSAL_ROLE_ROOT_CAUSE, CAUSAL_ROLE_CONTRIBUTING_FACTOR, CAUSAL_ROLE_SYMPTOM}
)

VERDICT_CONFIRMED = "CONFIRMED"
VERDICT_REJECTED = "REJECTED"
VERDICT_INCONCLUSIVE = "INCONCLUSIVE"

#: Allowlisted keys carried from a persisted knowledge reference into the
#: API projection. Mirrors ``core.knowledge.reference`` — no embeddings,
#: no raw metadata blobs, no credential references.
_KNOWLEDGE_REFERENCE_KEYS = (
    "source_id",
    "chunk_id",
    "source_type",
    "uri",
    "content",
    "rank",
    "rrf_score",
    "heading_path",
    "start_line",
    "end_line",
    "repo_full_name",
    "commit_sha",
    "path",
    "requested_ref",
    "blob_url",
    "connection_id",
    "file_sha",
)


def _as_dict(item: Any) -> Dict[str, Any]:
    """Normalise a dict or pydantic domain model to a plain dict."""
    if isinstance(item, dict):
        return item
    if hasattr(item, "model_dump"):
        try:
            dumped = item.model_dump(mode="json")
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    if hasattr(item, "to_dict"):
        try:
            dumped = item.to_dict()
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    return {}


def _get(item: Any, key: str, default: Any = None) -> Any:
    """Read *key* from a dict or an attribute-bearing object."""
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def causal_role_of(hypothesis: Any) -> str:
    """Return the validated causal-role label, or ``"unlabeled"``.

    ``causal_role`` is an optional LLM-generated classification. Missing,
    non-string or unrecognised values all project as ``unlabeled`` — a role
    is never inferred for legacy records.
    """
    role = _get(hypothesis, "causal_role")
    if isinstance(role, str) and role in _VALID_CAUSAL_ROLES:
        return role
    return CAUSAL_ROLE_UNLABELED


def _hypothesis_claim(hyp: Dict[str, Any]) -> str:
    claim = hyp.get("claim")
    return claim if isinstance(claim, str) else ""


def _hypothesis_role(hyp: Dict[str, Any]) -> str:
    """Raw causal_role value as stored (unvalidated) for selection parity."""
    role = hyp.get("causal_role")
    return role if isinstance(role, str) else ""


def select_root_cause(
    hypotheses: Iterable[Any],
    verification_results: Iterable[Any],
) -> Optional[Dict[str, Any]]:
    """Select the primary root-cause candidate, deterministically.

    This is the single implementation shared by the product API projection
    and ``eval/run_sentinel_eval._extract_sentinel_root_cause``. The
    selection semantics are identical to the historical evaluation logic:

    1. CONFIRMED hypotheses labelled ``causal_role == "root_cause"`` are
       preferred; within that pool the highest ``confidence`` wins
       (first max wins on ties — input order is preserved).
    2. If no CONFIRMED hypothesis carries the root_cause label, all
       CONFIRMED hypotheses form the pool (legacy fallback).
    3. If nothing is CONFIRMED, the first verification result of any
       verdict supplies the candidate.
    4. If there are no verification results, the first hypothesis with a
       claim is used.
    5. Otherwise ``None``.

    Returns a dict with ``hypothesis_id``, ``claim``, ``causal_role``,
    ``verdict``, ``confidence``, ``evidence_ids``, ``supporting_reasoning``,
    ``reasoning`` and ``text`` — ``text`` is the legacy string the
    evaluation harness reports (hypothesis claim, falling back to the
    verification reasoning when no hypothesis record exists).
    """
    hyps = [_as_dict(h) for h in hypotheses or []]
    results = [_as_dict(r) for r in verification_results or []]

    hyp_by_id: Dict[str, Dict[str, Any]] = {}
    for h in hyps:
        hid = h.get("hypothesis_id")
        if isinstance(hid, str):
            hyp_by_id[hid] = h

    def _selection(hid: Any, verdict_result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        hyp = hyp_by_id.get(hid) if isinstance(hid, str) else None
        reasoning = ""
        confidence = None
        verdict = None
        if verdict_result is not None:
            verdict = verdict_result.get("verdict")
            confidence = verdict_result.get("confidence")
            r_reasoning = verdict_result.get("reasoning")
            reasoning = r_reasoning if isinstance(r_reasoning, str) else ""
        claim = _hypothesis_claim(hyp) if hyp is not None else ""
        return {
            "hypothesis_id": hid if isinstance(hid, str) else "",
            "claim": claim,
            "causal_role": causal_role_of(hyp) if hyp is not None else CAUSAL_ROLE_UNLABELED,
            "verdict": verdict if isinstance(verdict, str) else None,
            "confidence": confidence if isinstance(confidence, (int, float)) else None,
            "evidence_ids": list(hyp.get("evidence_ids") or []) if hyp is not None else [],
            "supporting_reasoning": (
                hyp.get("supporting_reasoning")
                if hyp is not None and isinstance(hyp.get("supporting_reasoning"), str)
                else None
            ),
            "reasoning": reasoning or None,
            # Legacy evaluation text: claim when the hypothesis is known,
            # otherwise the verification reasoning — identical to the
            # historical ``hyp_by_id.get(hid, best.get("reasoning", ""))``.
            "text": claim if hyp is not None else reasoning,
        }

    confirmed = [
        r for r in results
        if isinstance(r.get("verdict"), str) and r.get("verdict") == VERDICT_CONFIRMED
    ]
    if confirmed:
        role_by_id = {hid: _hypothesis_role(h) for hid, h in hyp_by_id.items()}
        root_confirmed = [
            r for r in confirmed
            if role_by_id.get(r.get("hypothesis_id")) == CAUSAL_ROLE_ROOT_CAUSE
        ]
        pool = root_confirmed or confirmed
        best = max(pool, key=lambda r: r.get("confidence", 0.0))
        return _selection(best.get("hypothesis_id"), best)

    if results:
        first = results[0]
        return _selection(first.get("hypothesis_id"), first)

    for h in hyps:
        if _hypothesis_claim(h):
            return _selection(h.get("hypothesis_id"), None)

    return None


def _verification_by_hypothesis(
    verification_results: Iterable[Any],
) -> Dict[str, Dict[str, Any]]:
    """Index verification results by hypothesis_id (first wins, order kept)."""
    by_id: Dict[str, Dict[str, Any]] = {}
    for r in verification_results or []:
        d = _as_dict(r)
        hid = d.get("hypothesis_id")
        if isinstance(hid, str) and hid not in by_id:
            by_id[hid] = d
    return by_id


def _explained_hypothesis(
    hyp: Dict[str, Any],
    verification: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Project one hypothesis into the certainty-group item shape."""
    verdict = None
    confidence = None
    reasoning = None
    if verification is not None:
        v = verification.get("verdict")
        verdict = v if isinstance(v, str) else None
        c = verification.get("confidence")
        confidence = c if isinstance(c, (int, float)) else None
        r = verification.get("reasoning")
        reasoning = r if isinstance(r, str) else None
    evidence_ids = hyp.get("evidence_ids")
    return {
        "hypothesis_id": hyp.get("hypothesis_id")
        if isinstance(hyp.get("hypothesis_id"), str)
        else "",
        "claim": _hypothesis_claim(hyp),
        "causal_role": causal_role_of(hyp),
        "verdict": verdict,
        "confidence": confidence,
        "evidence_ids": [e for e in evidence_ids if isinstance(e, str)]
        if isinstance(evidence_ids, list)
        else [],
        "verification_reasoning": reasoning,
    }


def build_explanation(
    hypotheses: Iterable[Any],
    verification_results: Iterable[Any],
    evidence_ids: Iterable[str],
    stages: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Build the deterministic investigation explanation projection.

    Args:
        hypotheses: Persisted hypothesis records (dicts or domain models).
        verification_results: Persisted verification records exposing
            ``hypothesis_id``, ``verdict``/``status``, ``confidence`` and
            ``reasoning``.
        evidence_ids: Evidence identifiers present in the investigation —
            used only to detect *missing* citations, never to add evidence.
        stages: Optional mapping of stage name → status string, used to
            surface incomplete stages as unresolved questions.

    Returns a JSON-serialisable dict; every list is deterministic in input
    order. Nothing here calls an LLM or invents content — unresolved
    questions are derived only from observable state.
    """
    hyps = [_as_dict(h) for h in hypotheses or []]
    ver_by_id = _verification_by_hypothesis(verification_results)
    present_evidence = {e for e in (evidence_ids or []) if isinstance(e, str)}

    # Accept both spellings: stage outputs use ``verdict``; the normalised
    # domain ``VerificationResult`` uses ``status`` for the same value.
    for hid, v in ver_by_id.items():
        if v.get("verdict") is None and isinstance(v.get("status"), str):
            v["verdict"] = v["status"]

    explained = [
        _explained_hypothesis(h, ver_by_id.get(h.get("hypothesis_id")))
        for h in hyps
        if isinstance(h.get("hypothesis_id"), str) and h.get("hypothesis_id")
    ]

    def _of_verdict(verdict: str) -> List[Dict[str, Any]]:
        return [e for e in explained if e["verdict"] == verdict]

    confirmed = _of_verdict(VERDICT_CONFIRMED)
    rejected = _of_verdict(VERDICT_REJECTED)
    inconclusive = _of_verdict(VERDICT_INCONCLUSIVE)
    unverified = [e for e in explained if e["verdict"] is None]

    # Role groups exclude rejected hypotheses — a rejected claim is never
    # presented as an active contributing factor or symptom; its role is
    # still visible on the rejected item itself.
    contributing = [
        e for e in explained
        if e["causal_role"] == CAUSAL_ROLE_CONTRIBUTING_FACTOR
        and e["verdict"] != VERDICT_REJECTED
    ]
    symptoms = [
        e for e in explained
        if e["causal_role"] == CAUSAL_ROLE_SYMPTOM
        and e["verdict"] != VERDICT_REJECTED
    ]

    # Root cause: the shared selection, surfaced only when it is actually
    # CONFIRMED. Fallback selections (unverified/first-result candidates)
    # are evaluation-harness semantics, not product claims — they stay out
    # of the explanation and appear under unresolved questions instead.
    selection = select_root_cause(hyps, list(ver_by_id.values()))
    root_cause = None
    if selection is not None and selection.get("verdict") == VERDICT_CONFIRMED:
        root_cause = {
            "hypothesis_id": selection["hypothesis_id"],
            "claim": selection["claim"],
            "causal_role": selection["causal_role"],
            "verdict": selection["verdict"],
            "confidence": selection["confidence"],
            "evidence_ids": selection["evidence_ids"],
            "supporting_reasoning": selection["supporting_reasoning"],
        }

    unresolved: List[Dict[str, Any]] = []
    for e in inconclusive:
        unresolved.append({
            "kind": "inconclusive_verification",
            "hypothesis_id": e["hypothesis_id"],
            "detail": e["claim"],
        })
    for e in unverified:
        unresolved.append({
            "kind": "missing_verification",
            "hypothesis_id": e["hypothesis_id"],
            "detail": e["claim"],
        })
    for e in explained:
        missing = [eid for eid in e["evidence_ids"] if eid not in present_evidence]
        if missing:
            unresolved.append({
                "kind": "missing_evidence",
                "hypothesis_id": e["hypothesis_id"],
                "detail": e["claim"],
                "evidence_ids": missing,
            })
    for stage_name, status in (stages or {}).items():
        status_str = status if isinstance(status, str) else str(status)
        if status_str in ("FAILED", "SKIPPED", "PENDING", "RUNNING"):
            unresolved.append({
                "kind": "stage_incomplete",
                "stage": stage_name,
                "detail": f"Pipeline stage '{stage_name}' ended with status {status_str}.",
            })

    return {
        "root_cause": root_cause,
        "confirmed_findings": confirmed,
        "likely_causes": inconclusive,
        "contributing_factors": contributing,
        "symptoms": symptoms,
        "rejected": rejected,
        "unresolved_questions": unresolved,
    }


def _clean_reference_value(value: Any) -> Any:
    """Keep only JSON-safe scalar/list shapes from untrusted reference data."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [v for v in value if isinstance(v, str)]
    return None


def project_knowledge_references(marker: Any) -> Dict[str, Any]:
    """Project the persisted knowledge-retrieval marker for the API.

    ``marker`` is the value stored under
    ``KNOWLEDGE_REFERENCES_METADATA_KEY`` in ``state.metadata`` — normally
    ``{"status": ..., "references": [...], ...}``. Anything absent or
    malformed degrades to an empty ``"none"`` collection; a malformed
    reference entry is skipped rather than crashing the projection.

    References are contextual background documentation. This projection
    never assigns them ``EV-*`` identifiers and they must never be treated
    as incident evidence or verification inputs.
    """
    empty = {"status": "none", "reason": None, "references": []}
    if not isinstance(marker, dict):
        return empty

    status = marker.get("status")
    status_str = status if isinstance(status, str) and status else "unknown"
    reason = marker.get("reason")
    reason_str = reason if isinstance(reason, str) else None

    references: List[Dict[str, Any]] = []
    seen = set()
    raw_refs = marker.get("references")
    for ref in raw_refs if isinstance(raw_refs, list) else []:
        if not isinstance(ref, dict):
            continue
        projected = {
            key: _clean_reference_value(ref.get(key))
            for key in _KNOWLEDGE_REFERENCE_KEYS
            if ref.get(key) is not None
        }
        # Drop keys whose cleaned value is unusable (e.g. nested objects).
        projected = {k: v for k, v in projected.items() if v is not None}
        if not projected:
            continue
        dedupe_key = (
            projected.get("source_id")
            or projected.get("chunk_id")
            or projected.get("uri")
        )
        if dedupe_key is not None:
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
        references.append(projected)

    return {"status": status_str, "reason": reason_str, "references": references}


__all__ = [
    "CAUSAL_ROLE_CONTRIBUTING_FACTOR",
    "CAUSAL_ROLE_ROOT_CAUSE",
    "CAUSAL_ROLE_SYMPTOM",
    "CAUSAL_ROLE_UNLABELED",
    "VERDICT_CONFIRMED",
    "VERDICT_INCONCLUSIVE",
    "VERDICT_REJECTED",
    "build_explanation",
    "causal_role_of",
    "project_knowledge_references",
    "select_root_cause",
]
