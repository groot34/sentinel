"""Deterministic fix-proposal conflict/relationship detection (Mission 30.3).

Pure, read-time derivation — no LLM, no I/O, no state mutation. Compares the
persisted proposals pairwise and emits advisory relationships:

- ``conflict``         — strong deterministic evidence of incompatible
                         recommendations (same parameter, different values;
                         fixed vs exponential back-off; jitter on vs off).
- ``possible_conflict``— meaningful overlap that needs engineer review
                         (same affected file, overlapping line ranges, or a
                         confirmed-root-cause proposal paired with a
                         symptom-level one).
- ``related``          — shared hypothesis or evidence context only.
                         Never presented as compatibility or conflict.

Conservative by design: absence of a relationship is NOT proof the proposals
are compatible, weak similarities never escalate to ``conflict``, and nothing
here merges, ranks, blocks or applies proposals.
"""

from __future__ import annotations

import re
from itertools import combinations
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from core.domain.explanation import causal_role_of

CLASSIFICATION_CONFLICT = "conflict"
CLASSIFICATION_POSSIBLE_CONFLICT = "possible_conflict"
CLASSIFICATION_RELATED = "related"

_SEVERITY_ORDER = {
    CLASSIFICATION_RELATED: 0,
    CLASSIFICATION_POSSIBLE_CONFLICT: 1,
    CLASSIFICATION_CONFLICT: 2,
}

# ---------------------------------------------------------------------------
# Input normalisation helpers (dict- and attribute-agnostic, never raises)
# ---------------------------------------------------------------------------


def _as_dict(item: Any) -> Dict[str, Any]:
    if isinstance(item, dict):
        return item
    if item is None:
        return {}
    try:
        dumped = item.to_dict()
        return dumped if isinstance(dumped, dict) else {}
    except Exception:
        pass
    out: Dict[str, Any] = {}
    for key in (
        "proposal_id", "hypothesis_id", "summary", "rationale", "patch",
        "expected_effect", "changes", "evidence_ids", "risks",
        "validation_plan", "rollback_plan", "status",
    ):
        try:
            value = getattr(item, key, None)
        except Exception:
            value = None
        if value is not None:
            out[key] = value
    return out


def _get(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    try:
        return getattr(item, key, default)
    except Exception:
        return default


def _str_list(value: Any) -> List[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [v for v in value if isinstance(v, str) and v]


def _norm_file(path: Any) -> Optional[str]:
    if not isinstance(path, str) or not path.strip():
        return None
    norm = path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _norm_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


# ---------------------------------------------------------------------------
# Proposal signal extraction
# ---------------------------------------------------------------------------


def _proposal_text(prop: Dict[str, Any]) -> str:
    """Bounded natural-language surface used for parameter extraction."""
    parts: List[str] = []
    for key in ("summary", "rationale", "expected_effect"):
        value = prop.get(key)
        if isinstance(value, str):
            parts.append(value)
    changes = prop.get("changes")
    if isinstance(changes, list):
        for change in changes:
            if isinstance(change, dict):
                desc = change.get("description")
                if isinstance(desc, str):
                    parts.append(desc)
            else:
                desc = _get(change, "description")
                if isinstance(desc, str):
                    parts.append(desc)
    return "\n".join(parts)[:8000]


def _sentences(text: str) -> List[str]:
    return [s for s in re.split(r"[\n.!?]+", text) if s.strip()]


# Bounded parameter patterns: (parameter key, regex with one numeric group).
# Each pattern must name the parameter explicitly — bare numbers are never
# treated as configuration values.
_NUMERIC_PARAM_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = (
    ("retry_limit", re.compile(
        r"\b(?:max[_\s-]?retries|retry[_\s-]?limit|retry[_\s-]?count|"
        r"retries|retry attempts|max[_\s-]?attempts)\b"
        r"[^\d\n]{0,30}(\d+)", re.IGNORECASE)),
    ("timeout", re.compile(
        r"\btimeouts?\b[^\d\n]{0,30}(\d+)", re.IGNORECASE)),
    ("ttl", re.compile(
        r"\b(?:ttl|time[_\s-]?to[_\s-]?live)\b[^\d\n]{0,30}(\d+)",
        re.IGNORECASE)),
)

_BACKOFF_STRATEGIES = ("exponential", "fixed", "linear", "constant", "none")
_BACKOFF_RE = re.compile(r"back[_\s-]?offs?", re.IGNORECASE)

# Jitter toggles: explicit enable/disable phrasing only. Bare "jitter on"
# (e.g. "jitter on the retry path") is ambiguous and yields no signal.
_JITTER_DISABLED_RE = re.compile(
    r"\b(?:disable[ds]?|disabled|without|remove[ds]?|turn\s+off|"
    r"turning\s+off)\b[^.\n]{0,30}\bjitter\b|"
    r"\bjitter\b[^.\n]{0,20}\b(?:disabled|no)\b|"
    r"\bjitter\s*[:=]\s*off\b",
    re.IGNORECASE)
_JITTER_ENABLED_RE = re.compile(
    r"\b(?:enable[ds]?|enabled|with|add[sd]?|turn\s+on|turning\s+on)\b"
    r"[^.\n]{0,30}\bjitter\b|"
    r"\bjitter\b[^.\n]{0,20}\b(?:enabled|yes)\b|"
    r"\bjitter\s*[:=]\s*on\b",
    re.IGNORECASE)


def _jitter_value(sentence: str) -> Optional[str]:
    disabled = _JITTER_DISABLED_RE.search(sentence)
    enabled = _JITTER_ENABLED_RE.search(sentence)
    if disabled and enabled:
        return None  # ambiguous phrasing — no signal
    if disabled:
        return "disabled"
    if enabled:
        return "enabled"
    return None


def _extract_params(text: str) -> Dict[str, Set[str]]:
    """Extract explicit parameter→value claims from proposal prose.

    Only fires on unambiguous key/value phrasing; ambiguous text yields no
    parameter and therefore no conflict signal.
    """
    params: Dict[str, Set[str]] = {}
    sentences = _sentences(text)

    for key, pattern in _NUMERIC_PARAM_PATTERNS:
        for sentence in sentences:
            for match in pattern.finditer(sentence):
                params.setdefault(key, set()).add(match.group(1))

    for sentence in sentences:
        if not _BACKOFF_RE.search(sentence):
            continue
        lowered = sentence.lower()
        for strategy in _BACKOFF_STRATEGIES:
            if re.search(rf"\b{strategy}\b", lowered):
                params.setdefault("backoff_strategy", set()).add(strategy)

        jitter = _jitter_value(sentence)
        if jitter:
            params.setdefault("jitter", set()).add(jitter)

    return params


def _proposal_files(prop: Dict[str, Any]) -> Dict[str, List[Tuple[Optional[int], Optional[int]]]]:
    """Map normalised file path → declared line ranges (may contain Nones)."""
    files: Dict[str, List[Tuple[Optional[int], Optional[int]]]] = {}
    changes = prop.get("changes")
    if not isinstance(changes, list):
        return files
    for change in changes:
        raw = change if isinstance(change, dict) else _as_dict(change)
        path = _norm_file(raw.get("file"))
        if not path:
            continue
        start = _norm_int(raw.get("start_line"))
        end = _norm_int(raw.get("end_line"))
        files.setdefault(path, []).append((start, end))
    return files


def _ranges_overlap(
    a: List[Tuple[Optional[int], Optional[int]]],
    b: List[Tuple[Optional[int], Optional[int]]],
) -> bool:
    """True when any pair of declared ranges on the same file intersects."""
    for a_start, a_end in a:
        for b_start, b_end in b:
            if None in (a_start, a_end, b_start, b_end):
                continue
            if a_start <= b_end and b_start <= a_end:  # type: ignore[operator]
                return True
    return False


# ---------------------------------------------------------------------------
# Causal context
# ---------------------------------------------------------------------------


def _hypothesis_index(
    hypotheses: Optional[Iterable[Any]],
) -> Dict[str, Dict[str, Any]]:
    index: Dict[str, Dict[str, Any]] = {}
    for hyp in hypotheses or []:
        d = _as_dict(hyp)
        hid = d.get("hypothesis_id")
        if isinstance(hid, str) and hid and hid not in index:
            index[hid] = d
    return index


def _verdict_index(
    verification_results: Optional[Iterable[Any]],
) -> Dict[str, str]:
    index: Dict[str, str] = {}
    for res in verification_results or []:
        d = _as_dict(res)
        hid = d.get("hypothesis_id")
        verdict = d.get("verdict") or d.get("status")
        if isinstance(hid, str) and hid and hid not in index:
            index[hid] = verdict if isinstance(verdict, str) else ""
    return index


def _proposal_causal_context(
    prop: Dict[str, Any],
    hyp_index: Dict[str, Dict[str, Any]],
    verdict_index: Dict[str, str],
) -> Tuple[Optional[str], str]:
    """Return (causal_role, verdict) for the hypothesis a proposal targets."""
    hid = prop.get("hypothesis_id")
    if not isinstance(hid, str) or not hid:
        return None, ""
    hyp = hyp_index.get(hid)
    if hyp is None:
        return None, verdict_index.get(hid, "")
    return causal_role_of(hyp), verdict_index.get(hid, "")


# ---------------------------------------------------------------------------
# Pairwise comparison
# ---------------------------------------------------------------------------


def _relationship_id(a: str, b: str) -> str:
    lo, hi = sorted((a, b))
    return f"rel-{lo}-{hi}"


def _compare_pair(
    a: Dict[str, Any],
    b: Dict[str, Any],
    *,
    a_id: str,
    b_id: str,
    hyp_index: Dict[str, Dict[str, Any]],
    verdict_index: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    reasons: List[str] = []
    affected_files: Set[str] = set()
    affected_params: Set[str] = set()
    classification = CLASSIFICATION_RELATED

    # Rule 1/2 — explicit parameter incompatibility (conflict).
    a_params = _extract_params(_proposal_text(a))
    b_params = _extract_params(_proposal_text(b))
    for key in sorted(set(a_params) & set(b_params)):
        a_vals = a_params[key] - b_params[key]
        b_vals = b_params[key] - a_vals
        # Conflict requires each side to assert a *different* value: both
        # sides must contribute at least one value the other lacks, and the
        # value sets must be disjoint.
        if a_vals and b_vals and not (a_vals & b_vals):
            affected_params.add(key)
            reasons.append(
                f"Both proposals set '{key}' to different values "
                f"({', '.join(sorted(a_vals))} vs {', '.join(sorted(b_vals))})."
            )

    # Rule 3 — overlapping file changes.
    a_files = _proposal_files(a)
    b_files = _proposal_files(b)
    shared_files = sorted(set(a_files) & set(b_files))
    line_overlap = any(
        _ranges_overlap(a_files[f], b_files[f]) for f in shared_files
    )
    unknown_ranges = any(
        any(s is None or e is None for s, e in a_files[f] + b_files[f])
        for f in shared_files
    )
    if shared_files:
        affected_files.update(shared_files)
        if line_overlap:
            reasons.append(
                "Both proposals modify "
                + ", ".join(shared_files[:3])
                + " in overlapping line ranges."
            )
        elif unknown_ranges:
            reasons.append(
                "Both proposals modify "
                + ", ".join(shared_files[:3])
                + "; change regions are not fully specified."
            )
        else:
            reasons.append(
                "Both proposals modify "
                + ", ".join(shared_files[:3])
                + " in different regions."
            )

    # Rule 4 — confirmed root cause vs symptom-level proposal.
    a_role, a_verdict = _proposal_causal_context(a, hyp_index, verdict_index)
    b_role, b_verdict = _proposal_causal_context(b, hyp_index, verdict_index)

    def _is_confirmed_root(role: Optional[str], verdict: str) -> bool:
        return role == "root_cause" and verdict.upper() == "CONFIRMED"

    def _is_active_symptom(role: Optional[str], verdict: str) -> bool:
        return role == "symptom" and verdict.upper() != "REJECTED"

    causal_warning = (
        (_is_confirmed_root(a_role, a_verdict) and _is_active_symptom(b_role, b_verdict))
        or (_is_confirmed_root(b_role, b_verdict) and _is_active_symptom(a_role, a_verdict))
    )
    if causal_warning:
        reasons.append(
            "One proposal targets the confirmed root cause while the other "
            "addresses a symptom-level hypothesis; review whether both are "
            "needed."
        )

    # Rule 5 — shared hypothesis / evidence is context, never a conflict.
    a_hyp = a.get("hypothesis_id")
    b_hyp = b.get("hypothesis_id")
    shared_hyp = (
        isinstance(a_hyp, str) and a_hyp and a_hyp == b_hyp
    )
    a_ev = set(_str_list(a.get("evidence_ids")))
    b_ev = set(_str_list(b.get("evidence_ids")))
    shared_ev = sorted(a_ev & b_ev)
    related_reasons: List[str] = []
    if shared_hyp:
        related_reasons.append("Both proposals address the same hypothesis.")
    if shared_ev:
        related_reasons.append(
            "Both proposals cite the same evidence ("
            + ", ".join(shared_ev[:3])
            + ")."
        )

    if affected_params:
        classification = CLASSIFICATION_CONFLICT
    elif shared_files or causal_warning:
        classification = CLASSIFICATION_POSSIBLE_CONFLICT
    elif related_reasons:
        classification = CLASSIFICATION_RELATED
    else:
        return None

    # Shared hypothesis/evidence context is always reported when a
    # relationship exists — it explains *why* the pair is being shown.
    reasons.extend(related_reasons)

    return {
        "relationship_id": _relationship_id(a_id, b_id),
        "proposal_ids": sorted([a_id, b_id]),
        "classification": classification,
        "reasons": reasons,
        "affected_files": affected_files and sorted(affected_files) or [],
        "affected_parameters": sorted(affected_params),
        "human_review_required": classification != CLASSIFICATION_RELATED,
    }


def detect_proposal_relationships(
    proposals: Optional[Iterable[Any]],
    hypotheses: Optional[Iterable[Any]] = None,
    verification_results: Optional[Iterable[Any]] = None,
) -> List[Dict[str, Any]]:
    """Detect deterministic relationships between fix proposals.

    Args:
        proposals: Persisted proposal records (domain objects or dicts).
        hypotheses: Optional hypothesis records used only for causal-role
            context (WP-M30.1 ``causal_role`` labels and verdicts).
        verification_results: Optional verification records for verdicts.

    Returns a list of relationship dicts in deterministic pair order
    (input order, ``itertools.combinations``). Malformed proposals are
    skipped individually; the function never raises on bad input.
    """
    props: List[Tuple[str, Dict[str, Any]]] = []
    for raw in proposals or []:
        d = _as_dict(raw)
        pid = d.get("proposal_id")
        if isinstance(pid, str) and pid:
            props.append((pid, d))

    if len(props) < 2:
        return []

    hyp_index = _hypothesis_index(hypotheses)
    verdict_index = _verdict_index(verification_results)

    relationships: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for (a_id, a), (b_id, b) in combinations(props, 2):
        rel = _compare_pair(
            a, b, a_id=a_id, b_id=b_id,
            hyp_index=hyp_index, verdict_index=verdict_index,
        )
        if rel is None or rel["relationship_id"] in seen:
            continue
        seen.add(rel["relationship_id"])
        relationships.append(rel)
    return relationships
