"""Deterministic verification-plan quality classification.

Mission 37.2/37.3: cached verification plans are dominated by operational
instructions ("deploy the prior version", "run a load test", "instrument the
consumer") that deterministic checkers cannot execute against the supplied
incident bundle. This module classifies each plan step so evaluation can
measure plan quality without changing verification verdicts.

Classification is advisory only — it never affects CONFIRMED/REJECTED/
INCONCLUSIVE decisions and never discards hypotheses.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

STEP_KINDS = (
    "artifact_grounded",
    "operational",
    "generic",
    "unmapped_language",
)

# Steps requiring infrastructure, deployment, instrumentation or observation
# of future/live systems — none are executable against the static incident
# bundle by deterministic checkers.
_OPERATIONAL_PATTERNS = (
    r"\bdeploy",
    r"\broll ?back",
    r"\brestart\b",
    r"\breboot\b",
    r"\binstrument\b",
    r"\badd (a |the |more )?(logging|log|metric|metrics|counter|tracing|probe|alert)\b",
    r"\b(load|stress)[ -]?test",
    r"\bcanary\b",
    r"\bproduction (environment|system|cluster|database|server|deployment)\b",
    r"\blive (environment|system|cluster|production|database|server|config|service)\b",
    r"\bquery (the )?(running|live|production|deployed|current) (container|service|environment|config|database)",
    r"\brunning container",
    r"\bcontainer environment\b",
    r"\bhelm\b",
    r"\bkubectl\b",
    r"\bdocker (exec|restart|run|inspect|logs)\b",
    r"\b(re)?deploy (a |the |new |replacement )?pod\b",
    r"\bobserve (future|upcoming|real|live) traffic\b",
    r"\bfuture traffic\b",
    r"\bmonitor (real|live|production|upcoming) traffic\b",
    r"\btemporarily (raise|increase|disable|enable|set|remove|add)\b",
    r"\braise the pool size\b",
    r"\bscale (up|out|down|the)\b",
    r"\bintroduce artificial\b",
    r"\bforce [a-z ]* to respond\b",
    r"\btrigger (an? )?(explicit |full |garbage |manual )*(gc|collection|garbage collection)\b",
    r"\bre-?enable\b",
    r"\bapply (the |this )?(migration|patch|fix|change) (to|in|on) production\b",
    r"\bwait for (the )?(next|upcoming|next occurrence)",
    r"\bsynthetic (load|traffic|workload|upload|request)\b",
    r"\bcontrolled (load|experiment|test)\b",
    r"\brepeat the (same )?workload\b",
    r"\bunder (a )?(controlled|synthetic|simulated)",
    r"\brollback\b",
    r"\bhotfix\b",
    r"\bemit counters\b",
    r"\btemporary logging\b",
)
_OPERATIONAL_RE = re.compile("|".join(_OPERATIONAL_PATTERNS), re.IGNORECASE)

# Fallback / tautological language that asserts nothing testable.
_GENERIC_PATTERNS = (
    r"cross.?check",
    r"\bevidence chain\b",
    r"\b(verify|check|validate|review|ensure|confirm|inspect|examine|analyse|analyze)"
    r"[^.]*\bevidence\b",
    r"\bevidence[^.]*\b(is|are|was|were) (valid|correct|consistent|supported|accurate)\b",
    r"\bvalidate (the )?(hypothesis|claim) against (the )?evidence\b",
    r"\breview (the )?verification\b",
)
_GENERIC_RE = re.compile("|".join(_GENERIC_PATTERNS), re.IGNORECASE)

# Signals that a step names something inspectable inside the supplied bundle:
# source files, migrations, schemas, config, constants, logs, metrics, commits.
_ARTIFACT_PATTERNS = (
    r"\.(py|sql|json|ya?ml|toml|ini|cfg|env|patch|diff|log)\b",
    r"\bmigrations?\b",
    r"\bschema\b",
    r"\bconfig(uration)?\b",
    r"\bconstant",
    r"\bgit_diff",
    r"\bcommit\b",
    r"\bsource code\b",
    r"\bservice/",
    r"\bidx_[a-z0-9_]+",
    r"\b[A-Z][A-Z0-9_]{3,}\b",  # SCREAMING_CASE constants e.g. MAX_RETRIES
    r"\blogs?\b",
    r"\bmetrics?\b",
    r"\bevidence (bundle|items?|entries|ids?)\b",
    r"\bline \d+",
)
_ARTIFACT_RE = re.compile("|".join(_ARTIFACT_PATTERNS), re.IGNORECASE)

# Signals that the step states an observable property or action on the
# artifact — presence/absence, counts, ordering, values, comparisons.
_OBSERVABLE_PATTERNS = (
    r"\binspect\b",
    r"\bcheck\b",
    r"\bverify\b",
    r"\bconfirm\b",
    r"\bdetermine\b",
    r"\bpresence\b",
    r"\babsen",
    r"\bexist",
    r"\bcount\b",
    r"\bscan\b",
    r"\bcompare\b",
    r"\bcorrelat",
    r"\bmeasure\b",
    r"\bvalue\b",
    r"\bthreshold\b",
    r"\bcontains?\b",
    r"\bincludes?\b",
    r"\bmatch",
    r"\bpattern\b",
    r"\boccur",
    r"\bpaired?\b",
    r"\brelease\b",
    r"\bacquire\b",
    r"\bloop\b",
    r"\bretry\b",
    r"\bbackoff\b",
    r"\bindex\b",
)
_OBSERVABLE_RE = re.compile("|".join(_OBSERVABLE_PATTERNS), re.IGNORECASE)


def classify_plan_step(step: Any) -> Dict[str, str]:
    """Classify one verification-plan step.

    Returns ``{"kind": ..., "reason": ...}`` where kind is one of
    ``artifact_grounded`` (names a bundle artifact and an observable),
    ``operational`` (requires deployment/instrumentation/live observation),
    ``generic`` (tautological evidence language), or ``unmapped_language``
    (neither operational nor artifact-grounded).
    """
    text = str(step or "").strip()
    if not text:
        return {"kind": "unmapped_language", "reason": "empty step"}
    if _OPERATIONAL_RE.search(text):
        return {
            "kind": "operational",
            "reason": "requires deployment, instrumentation, live-system "
                      "observation or future traffic — not executable "
                      "against the supplied incident bundle",
        }
    if _GENERIC_RE.search(text):
        return {
            "kind": "generic",
            "reason": "tautological evidence language — asserts no "
                      "testable mechanism property",
        }
    has_artifact = bool(_ARTIFACT_RE.search(text))
    has_observable = bool(_OBSERVABLE_RE.search(text))
    if has_artifact and has_observable:
        return {
            "kind": "artifact_grounded",
            "reason": "names a bundle artifact and an observable property",
        }
    if has_artifact or has_observable:
        return {
            "kind": "unmapped_language",
            "reason": "partially specified — names an artifact or an "
                      "observable but not both",
        }
    return {
        "kind": "unmapped_language",
        "reason": "no identifiable artifact or observable property",
    }


def assess_plan_steps(plan: Any) -> Dict[str, Any]:
    """Classify every step of one verification plan.

    Returns counts per kind plus per-step diagnostics. ``weak`` is True when
    the plan contains no artifact-grounded step — i.e. no step a deterministic
    checker could plausibly execute against the incident bundle.
    """
    steps = [s for s in (plan or []) if isinstance(s, str)]
    classified = [classify_plan_step(s) for s in steps]
    counts = {kind: 0 for kind in STEP_KINDS}
    for c in classified:
        counts[c["kind"]] += 1
    return {
        "steps_total": len(steps),
        "counts": counts,
        "has_executable_candidate": counts["artifact_grounded"] > 0,
        "weak": len(steps) == 0 or counts["artifact_grounded"] == 0,
        "steps": [
            {"index": i, "kind": c["kind"], "reason": c["reason"]}
            for i, c in enumerate(classified)
        ],
    }


def summarize_plans(hypotheses: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate plan-quality counts across a list of hypothesis dicts."""
    totals = {kind: 0 for kind in STEP_KINDS}
    steps_total = 0
    weak_hypotheses = 0
    for h in hypotheses or []:
        if not isinstance(h, dict):
            continue
        a = assess_plan_steps(h.get("verification_plan"))
        steps_total += a["steps_total"]
        if a["weak"]:
            weak_hypotheses += 1
        for kind in STEP_KINDS:
            totals[kind] += a["counts"][kind]
    return {
        "hypotheses_assessed": sum(
            1 for h in (hypotheses or []) if isinstance(h, dict)
        ),
        "steps_total": steps_total,
        "counts": totals,
        "weak_hypotheses": weak_hypotheses,
        "artifact_grounded_ratio": (
            round(totals["artifact_grounded"] / steps_total, 4)
            if steps_total else None
        ),
    }
