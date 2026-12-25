"""Mission 37.1 — offline verification replay over cached evaluations.

Re-runs the *current* deterministic ``VerificationAgent`` against every
hypothesis stored in the ten cached ``eval/results/sentinel/*/sentinel_final.json``
records. This isolates the verification component: hypotheses and evidence
bundles are frozen historical LLM outputs — nothing is regenerated and no
LLM provider is invoked (0 calls, 0 tokens by construction).

Output is written to ``eval/results/benchmarks/m37_current_verification/``
(manifest.json, replay/inc_XX.json, summary.json). Historical caches are
opened read-only and never modified.

This is a verification-component evaluation, NOT a fresh investigation
benchmark: replayed verdicts must not be reported as end-to-end pipeline
results.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agents.verification_agent import VerificationAgent  # noqa: E402
from eval.quality import (  # noqa: E402
    _hyp_text,
    _match_labels,
    git_sha,
    load_labels,
)

MISSION_ID = "m37.1-verification-replay"
DEFAULT_RESULTS_DIR = REPO_ROOT / "eval" / "results" / "sentinel"
DEFAULT_INCIDENTS_DIR = REPO_ROOT / "incidents"
DEFAULT_OUT_DIR = (
    REPO_ROOT / "eval" / "results" / "benchmarks" / "m37_current_verification"
)
DATASET_VERSION = "sentinel-cached-eval-v1"

INC10_STITCHED_CAVEAT = (
    "inc_10 stage data is stitched across runs (most stages REUSED from an "
    "earlier investigation; fix_proposals ran fresh and hit a Groq 429). "
    "Its cached record has incomplete single-run provenance."
)

EMPTY_BUNDLE: Dict[str, Any] = {"evidence": []}


# ---------------------------------------------------------------------------
# Loading / extraction (read-only)
# ---------------------------------------------------------------------------

def discover_cached_incidents(results_dir: Path) -> List[str]:
    """Return sorted incident IDs that have a cached orchestrator result."""
    if not results_dir.is_dir():
        return []
    ids = []
    for path in sorted(results_dir.glob("*/sentinel_final.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data.get("_orchestrator_result"), dict):
            ids.append(path.parent.name)
    return ids


def load_cached_result(results_dir: Path, incident_id: str) -> Optional[Dict[str, Any]]:
    path = results_dir / incident_id / "sentinel_final.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    orch = data.get("_orchestrator_result")
    if not isinstance(orch, dict):
        return None
    return {"record": data, "orchestrator": orch}


def _stage_output(result: Dict[str, Any], stage: str) -> Dict[str, Any]:
    out = ((result.get("stages") or {}).get(stage) or {}).get("output") or {}
    return out if isinstance(out, dict) else EMPTY_BUNDLE


def extract_hypotheses(orchestrator: Dict[str, Any]) -> List[Dict[str, Any]]:
    hyps = _stage_output(orchestrator, "hypotheses").get("hypotheses") or []
    return [h for h in hyps if isinstance(h, dict)]


def extract_original_verdicts(orchestrator: Dict[str, Any]) -> Dict[str, str]:
    """Historical verdicts stored in the cached verification stage output."""
    results = _stage_output(orchestrator, "verification").get("results") or []
    return {
        str(r.get("hypothesis_id")): str(r.get("verdict"))
        for r in results
        if isinstance(r, dict) and r.get("hypothesis_id")
    }


def extract_original_checks(orchestrator: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    results = _stage_output(orchestrator, "verification").get("results") or []
    return {
        str(r.get("hypothesis_id")): [c for c in (r.get("checks") or []) if isinstance(c, dict)]
        for r in results
        if isinstance(r, dict) and r.get("hypothesis_id")
    }


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------

def replay_incident(
    incident_id: str,
    incident_dir: Path,
    cached: Dict[str, Any],
    agent: Optional[VerificationAgent] = None,
) -> Dict[str, Any]:
    """Replay current verification for one incident's cached hypotheses.

    One ``verify`` call per incident (matching pipeline behaviour — the agent
    iterates hypotheses internally). Returns a JSON-serialisable record.
    """
    agent = agent or VerificationAgent()
    orchestrator = cached["orchestrator"]
    hypotheses = extract_hypotheses(orchestrator)
    original_verdicts = extract_original_verdicts(orchestrator)
    original_checks = extract_original_checks(orchestrator)

    record: Dict[str, Any] = {
        "incident_id": incident_id,
        "mode": "verification_replay",
        "source": "historical_cached_results",
        "pipeline_status": orchestrator.get("pipeline_status"),
        "hypotheses_total": len(hypotheses),
        "results": [],
        "errors": [],
    }
    if incident_id == "inc_10_multi_symptom_cascade":
        record["provenance_caveat"] = INC10_STITCHED_CAVEAT

    if not hypotheses:
        record["errors"].append("no hypotheses found in cached orchestrator result")
        return record

    try:
        out = agent.verify(
            incident_dir,
            {"hypotheses": hypotheses},
            logs_evidence=_stage_output(orchestrator, "logs"),
            metrics_evidence=_stage_output(orchestrator, "metrics"),
            code_evidence=_stage_output(orchestrator, "code"),
        )
    except Exception as exc:  # verification failure is data, not a crash
        record["errors"].append(f"{type(exc).__name__}: {exc}")
        for h in hypotheses:
            record["results"].append(_hyp_record(
                incident_id, h, original_verdicts, original_checks,
                replay_status="error", error=f"{type(exc).__name__}: {exc}",
            ))
        return record

    replayed = {
        str(r.get("hypothesis_id")): r
        for r in (out.get("results") or [])
        if isinstance(r, dict) and r.get("hypothesis_id")
    }
    for h in hypotheses:
        hyp_id = str(h.get("hypothesis_id") or "")
        rep = replayed.get(hyp_id)
        if rep is None:
            record["results"].append(_hyp_record(
                incident_id, h, original_verdicts, original_checks,
                replay_status="unreplayable",
                error="VerificationAgent returned no result for this hypothesis",
            ))
            continue
        record["results"].append(_hyp_record(
            incident_id, h, original_verdicts, original_checks,
            replay_status="success",
            replay=rep,
        ))
    return record


def _hyp_record(
    incident_id: str,
    hyp: Dict[str, Any],
    original_verdicts: Dict[str, str],
    original_checks: Dict[str, List[Dict[str, Any]]],
    replay_status: str,
    replay: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    hyp_id = str(hyp.get("hypothesis_id") or "")
    original = original_verdicts.get(hyp_id)
    replay_verdict = (replay or {}).get("verdict")
    return {
        "incident_id": incident_id,
        "hypothesis_id": hyp_id,
        "claim": hyp.get("claim"),
        "evidence_ids": hyp.get("evidence_ids") or [],
        "original_verdict": original,
        "replay_verdict": replay_verdict,
        "verdict_changed": (
            original is not None
            and replay_verdict is not None
            and original != replay_verdict
        ),
        "replay_status": replay_status,
        "error": error,
        "original_checks": original_checks.get(hyp_id) or [],
        "replayed_checks": (replay or {}).get("checks") or [],
        "replay_reasoning": (replay or {}).get("reasoning"),
        "replay_confidence": (replay or {}).get("confidence"),
    }


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def _label_class(
    hyp: Dict[str, Any],
    incident_labels: Dict[str, Any],
) -> Dict[str, Any]:
    """Join a hypothesis to human-authored labels (same matcher as quality)."""
    expected_confirmed = incident_labels.get("expected_confirmed") or []
    expected_rejected = incident_labels.get("expected_rejected") or []
    match = _match_labels(_hyp_text(hyp), expected_confirmed, expected_rejected)
    if match["confirmed_label"]:
        kind = "expected_confirmed"
    elif match["rejected_labels"]:
        kind = "expected_rejected"
    else:
        kind = "unlabelled"
    return {
        "label_kind": kind,
        "confirmed_label": match["confirmed_label"],
        "rejected_labels": match["rejected_labels"],
    }


def _verdict_counts(rows: List[Dict[str, Any]], key: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for r in rows:
        v = r.get(key) or "NONE"
        counts[v] = counts.get(v, 0) + 1
    return counts


def compute_summary(
    replay_records: List[Dict[str, Any]],
    hypotheses_by_incident: Dict[str, List[Dict[str, Any]]],
    labels: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Aggregate replay metrics. Hypothesis-level only — never incident
    root-cause accuracy."""
    labels = labels or {"incidents": {}}
    rows: List[Dict[str, Any]] = []
    for rec in replay_records:
        iid = rec["incident_id"]
        incident_labels = (labels.get("incidents") or {}).get(iid) or {}
        hyps = {str(h.get("hypothesis_id")): h for h in hypotheses_by_incident.get(iid, [])}
        for r in rec.get("results") or []:
            row = dict(r)
            row.update(_label_class(hyps.get(r["hypothesis_id"]) or {}, incident_labels))
            rows.append(row)

    successful = [r for r in rows if r.get("replay_status") == "success"]
    failed = [r for r in rows if r.get("replay_status") != "success"]

    def _rate(num: int, den: int) -> Optional[float]:
        return round(num / den, 4) if den else None

    expected_conf = [r for r in successful if r["label_kind"] == "expected_confirmed"]
    distractors = [r for r in successful if r["label_kind"] == "expected_rejected"]
    # Expected-hypothesis coverage: per incident, did at least one
    # expected_confirmed-labelled hypothesis replay to CONFIRMED?
    coverage_hits = 0
    coverage_total = 0
    for iid in {r["incident_id"] for r in rows}:
        incident_labels = (labels.get("incidents") or {}).get(iid) or {}
        if not (incident_labels.get("expected_confirmed")):
            continue
        coverage_total += 1
        inc_rows = [r for r in successful if r["incident_id"] == iid]
        if any(
            r["label_kind"] == "expected_confirmed" and r["replay_verdict"] == "CONFIRMED"
            for r in inc_rows
        ):
            coverage_hits += 1

    by_label: Dict[str, Any] = {}
    for kind in ("expected_confirmed", "expected_rejected", "unlabelled"):
        subset = [r for r in successful if r["label_kind"] == kind]
        by_label[kind] = {
            "total": len(subset),
            "original_confirmed": sum(
                1 for r in subset if r.get("original_verdict") == "CONFIRMED"
            ),
            "replay_verdicts": _verdict_counts(subset, "replay_verdict"),
        }

    return {
        "hypotheses_discovered": len(rows),
        "replayed_successfully": len(successful),
        "failed_or_unreplayable": len(failed),
        "incidents_processed": len(replay_records),
        "historical_verdicts": _verdict_counts(rows, "original_verdict"),
        "replay_verdicts": _verdict_counts(successful, "replay_verdict"),
        "verdict_changes": sum(1 for r in successful if r.get("verdict_changed")),
        "by_incident": {
            rec["incident_id"]: {
                "hypotheses": len(rec.get("results") or []),
                "errors": len(rec.get("errors") or []),
                "replay_verdicts": _verdict_counts(
                    [r for r in (rec.get("results") or []) if r.get("replay_status") == "success"],
                    "replay_verdict",
                ),
            }
            for rec in replay_records
        },
        "by_label_kind": by_label,
        "true_mechanism_confirmation_rate": _rate(
            sum(1 for r in expected_conf if r["replay_verdict"] == "CONFIRMED"),
            len(expected_conf),
        ),
        "distractor_confirmation_rate": _rate(
            sum(1 for r in distractors if r["replay_verdict"] == "CONFIRMED"),
            len(distractors),
        ),
        "expected_hypothesis_coverage": {
            "incidents_with_expected_labels": coverage_total,
            "incidents_with_confirmed_expected": coverage_hits,
            "rate": _rate(coverage_hits, coverage_total),
            "note": (
                "Incident-level: at least one expected_confirmed-labelled "
                "hypothesis replayed to CONFIRMED. Not root-cause accuracy."
            ),
        },
        "limitations": [
            "Verification-component replay only — hypotheses/evidence are frozen "
            "historical LLM outputs; says nothing about fresh-generation quality.",
            "Label matching is keyword-based (AND-of-OR groups); paraphrases may "
            "be under-credited.",
            "inc_10 cached record is stitched across runs (see manifest caveat).",
        ],
    }


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def run_replay(
    results_dir: Path = DEFAULT_RESULTS_DIR,
    incidents_dir: Path = DEFAULT_INCIDENTS_DIR,
    out_dir: Path = DEFAULT_OUT_DIR,
    labels: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Execute the full offline replay and write artefacts. Returns summary."""
    labels = labels if labels is not None else load_labels()
    incident_ids = discover_cached_incidents(results_dir)
    agent = VerificationAgent()

    replay_records: List[Dict[str, Any]] = []
    hypotheses_by_incident: Dict[str, List[Dict[str, Any]]] = {}
    replay_dir = out_dir / "replay"
    replay_dir.mkdir(parents=True, exist_ok=True)

    for iid in incident_ids:
        cached = load_cached_result(results_dir, iid)
        if cached is None:
            continue
        hypotheses_by_incident[iid] = extract_hypotheses(cached["orchestrator"])
        rec = replay_incident(iid, incidents_dir / iid, cached, agent=agent)
        replay_records.append(rec)
        (replay_dir / f"{iid}.json").write_text(
            json.dumps(rec, indent=2, default=str), encoding="utf-8"
        )

    summary = compute_summary(replay_records, hypotheses_by_incident, labels=labels)
    manifest = {
        "mission": MISSION_ID,
        "run_id": f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}-replay-{uuid.uuid4().hex[:6]}",
        "git_sha": git_sha(REPO_ROOT),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "dataset_version": DATASET_VERSION,
        "labels_dataset_version": labels.get("dataset_version"),
        "verification_implementation": "agents/verification_agent.py + agents/verification_tools.py",
        "mode": "verification_replay",
        "source": "historical_cached_results",
        "llm_calls": 0,
        "estimated_tokens": 0,
        "incidents": incident_ids,
        "inc10_provenance_caveat": INC10_STITCHED_CAVEAT,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    parser.add_argument("--incidents-dir", type=Path, default=DEFAULT_INCIDENTS_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()
    summary = run_replay(
        results_dir=args.results_dir,
        incidents_dir=args.incidents_dir,
        out_dir=args.out_dir,
    )
    print(f"[replay] incidents={summary['incidents_processed']} "
          f"hyps={summary['hypotheses_discovered']} "
          f"ok={summary['replayed_successfully']} "
          f"failed={summary['failed_or_unreplayable']} "
          f"changes={summary['verdict_changes']}")
    print(f"[replay] historical={summary['historical_verdicts']} "
          f"replay={summary['replay_verdicts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
