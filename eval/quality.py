"""Deterministic evaluation-quality metrics for Sentinel investigation runs.

Mission 31: measures *how well* the pipeline investigated, beyond the
single root-cause verdict produced by ``eval.evaluator``. Everything here is
pure, offline and deterministic — no LLM judge, no network, no database.

Metric groups:

* **Hypothesis quality** — generated hypotheses are matched against the
  human-authored labels in ``eval/incident_labels.json`` (derived from each
  incident's ``ground_truth.md``). Reports expected-label coverage,
  confirmed-hypothesis precision, distractor confirmations and verdict
  agreement. Unmatched hypotheses are reported, never auto-failed.
* **Evidence citation quality** — every ``evidence_ids`` reference in
  hypotheses, verification checks and fix proposals is checked against the
  union of evidence items produced by the evidence stages. Knowledge-RAG
  references are a separate channel and are never counted as citations.
* **Verification quality** — check coverage per hypothesis and verdict
  distribution.
* **Operational metrics** — LLM calls, token usage (when the orchestrator
  recorded it), stage failures, cache hits and wall-clock latency.

All functions accept the plain ``OrchestratorResult`` dict shape produced by
``IncidentOrchestrator.investigate()`` (also what ``sentinel_final.json``
persists under ``_orchestrator_result``), so cached runs can be rescored
without re-running the pipeline.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.domain.plan_quality import summarize_plans

EVAL_VERSION = "m31-quality-v1"
DEFAULT_LABELS_PATH = Path(__file__).parent / "incident_labels.json"

# Verdicts emitted by the deterministic verification stage.
VERDICT_CONFIRMED = "CONFIRMED"
VERDICT_REJECTED = "REJECTED"
VERDICT_INCONCLUSIVE = "INCONCLUSIVE"

_DASH_RE = re.compile(r"[‐‑‒–—―−]")


def _norm(text: Any) -> str:
    """Lowercase and normalise typographic dashes, mirroring evaluator.py."""
    return _DASH_RE.sub("-", str(text or "").lower())


def load_labels(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load incident evaluation labels; returns ``{"incidents": {...}}``."""
    p = path or DEFAULT_LABELS_PATH
    if not p.exists():
        return {"dataset_version": "none", "incidents": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"dataset_version": "unreadable", "incidents": {}}
    if not isinstance(data, dict):
        return {"dataset_version": "unreadable", "incidents": {}}
    data.setdefault("incidents", {})
    return data


def groups_match(text: str, groups: List[List[str]]) -> bool:
    """AND-of-OR keyword-group match (same semantics as evaluator criteria).

    Every group must contain at least one keyword present in ``text``.
    Empty group list matches nothing (conservative).
    """
    if not groups:
        return False
    norm = _norm(text)
    for group in groups:
        if not any(_norm(kw) in norm for kw in group):
            return False
    return True


def _stage_output(result: Dict[str, Any], stage: str) -> Dict[str, Any]:
    stages = result.get("stages") or {}
    out = ((stages.get(stage) or {}).get("output") or {})
    return out if isinstance(out, dict) else {}


def _hypotheses(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    hyps = _stage_output(result, "hypotheses").get("hypotheses") or []
    return [h for h in hyps if isinstance(h, dict)]


def _verification_results(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    res = _stage_output(result, "verification").get("results") or []
    return [r for r in res if isinstance(r, dict)]


def _proposals(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    props = _stage_output(result, "fix_proposals").get("proposals") or []
    return [p for p in props if isinstance(p, dict)]


def _hyp_text(hyp: Dict[str, Any]) -> str:
    parts = [
        hyp.get("claim") or "",
        hyp.get("supporting_reasoning") or "",
        " ".join(hyp.get("falsification_criteria") or []),
    ]
    return " ".join(p for p in parts if p)


def verdict_by_hypothesis(verification_results: List[Dict[str, Any]]) -> Dict[str, str]:
    """Map hypothesis_id -> verification verdict (last result wins)."""
    out: Dict[str, str] = {}
    for r in verification_results:
        hid = r.get("hypothesis_id")
        verdict = r.get("verdict")
        if hid and verdict:
            out[str(hid)] = str(verdict)
    return out


def collect_evidence_ids(result: Dict[str, Any]) -> set:
    """Union of evidence IDs produced by all pipeline stages.

    The evidence stages (logs/metrics/code) emit ``output.evidence`` lists;
    evidence_fusion may re-emit or subset them. Union across stages is the
    honest 'known evidence' universe for citation validation.
    """
    ids: set = set()
    for stage in ("logs", "metrics", "code", "evidence_fusion"):
        out = _stage_output(result, stage)
        for item in out.get("evidence") or []:
            if isinstance(item, dict):
                eid = item.get("evidence_id") or item.get("id")
                if eid:
                    ids.add(str(eid))
    return ids


def cited_evidence_ids(result: Dict[str, Any]) -> Dict[str, set]:
    """Evidence IDs cited by hypotheses, verification checks and proposals.

    Returns ``{"hypotheses": set, "verification": set, "proposals": set}``.
    Knowledge-RAG references live in a separate metadata channel and are
    intentionally not collected here.
    """
    hyp_ids: set = set()
    for h in _hypotheses(result):
        for eid in h.get("evidence_ids") or []:
            if eid:
                hyp_ids.add(str(eid))

    ver_ids: set = set()
    for r in _verification_results(result):
        for chk in r.get("checks") or []:
            if isinstance(chk, dict):
                for eid in chk.get("evidence_ids") or []:
                    if eid:
                        ver_ids.add(str(eid))

    prop_ids: set = set()
    for p in _proposals(result):
        for eid in p.get("evidence_ids") or []:
            if eid:
                prop_ids.add(str(eid))
        for change in p.get("changes") or []:
            if isinstance(change, dict):
                for eid in change.get("evidence_ids") or []:
                    if eid:
                        prop_ids.add(str(eid))

    return {"hypotheses": hyp_ids, "verification": ver_ids, "proposals": prop_ids}


def _match_labels(
    text: str,
    expected_confirmed: List[Dict[str, Any]],
    expected_rejected: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Match one hypothesis text against an incident's label sets."""
    confirmed_id = None
    for label in expected_confirmed:
        if groups_match(text, label.get("keywords") or []):
            confirmed_id = label.get("id")
            break
    rejected_ids = [
        label.get("id")
        for label in expected_rejected
        if groups_match(text, label.get("keywords") or [])
    ]
    return {"confirmed_label": confirmed_id, "rejected_labels": rejected_ids}


def compute_incident_quality(
    result: Optional[Dict[str, Any]],
    incident_id: str,
    labels: Optional[Dict[str, Any]] = None,
    latency_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute all deterministic quality metrics for one investigation.

    ``result`` is the orchestrator result dict (may be ``None`` for failed
    runs). ``labels`` is the parsed incident-labels document. Returns a
    JSON-serialisable dict; missing inputs degrade to zero/None metrics,
    never raise.
    """
    labels = labels or {"incidents": {}}
    incident_labels = (labels.get("incidents") or {}).get(incident_id) or {}
    expected_confirmed = incident_labels.get("expected_confirmed") or []
    expected_rejected = incident_labels.get("expected_rejected") or []

    quality: Dict[str, Any] = {
        "eval_version": EVAL_VERSION,
        "labels_dataset_version": labels.get("dataset_version"),
        "incident_id": incident_id,
        "has_labels": bool(expected_confirmed or expected_rejected),
        "pipeline_status": None,
        "hypotheses": {},
        "verification": {},
        "evidence_citations": {},
        "operational": {},
    }

    if not isinstance(result, dict):
        quality["hypotheses"] = {
            "total": 0, "with_verdict": 0, "verification_coverage": None,
            "confirmed": 0, "rejected": 0, "inconclusive": 0, "unverified": 0,
            "expected_labels_total": len(
                {str(l.get("id")) for l in expected_confirmed if l.get("id")}
            ),
            "expected_labels_covered": 0,
            "expected_coverage": 0.0 if expected_confirmed else None,
            "confirmed_precision": None,
            "distractor_confirmed": 0, "distractor_confirmed_ids": [],
            "unsupported_confirmed": 0, "unsupported_confirmed_ids": [],
            "label_agreement_rate": None, "label_outcomes": [], "rows": [],
            "plan_quality": summarize_plans([]),
        }
        quality["verification"] = {
            "results_total": 0, "checks_total": 0, "checks_with_evidence": 0,
            "legacy_checks": 0, "legacy_decided_results": 0,
            "verdicts": {VERDICT_CONFIRMED: 0, VERDICT_REJECTED: 0,
                         VERDICT_INCONCLUSIVE: 0},
        }
        quality["evidence_citations"] = {
            "evidence_items": 0, "cited_total": 0, "cited_valid": 0,
            "cited_invalid": [], "citation_precision": None,
            "by_channel": {"hypotheses": 0, "verification": 0, "proposals": 0},
        }
        quality["operational"] = {
            "llm_call_count": 0, "prompt_tokens": 0, "completion_tokens": 0,
            "total_tokens": 0, "stage_failures": 0, "cache_hits": 0,
            "latency_seconds": latency_seconds,
        }
        return quality

    quality["pipeline_status"] = result.get("pipeline_status")

    # -- Hypotheses ---------------------------------------------------------
    hyps = _hypotheses(result)
    ver_results = _verification_results(result)
    verdicts = verdict_by_hypothesis(ver_results)

    hyp_rows: List[Dict[str, Any]] = []
    for h in hyps:
        hid = str(h.get("hypothesis_id") or "")
        verdict = verdicts.get(hid)
        match = _match_labels(_hyp_text(h), expected_confirmed, expected_rejected)
        hyp_rows.append({
            "hypothesis_id": hid,
            "verdict": verdict,
            "confirmed_label": match["confirmed_label"],
            "rejected_labels": match["rejected_labels"],
        })

    n_hyp = len(hyp_rows)
    n_verified = sum(1 for r in hyp_rows if r["verdict"])
    confirmed_rows = [r for r in hyp_rows if r["verdict"] == VERDICT_CONFIRMED]
    rejected_rows = [r for r in hyp_rows if r["verdict"] == VERDICT_REJECTED]
    inconclusive_rows = [r for r in hyp_rows if r["verdict"] == VERDICT_INCONCLUSIVE]

    matched_labels = {r["confirmed_label"] for r in hyp_rows if r["confirmed_label"]}
    expected_label_ids = {str(l.get("id")) for l in expected_confirmed if l.get("id")}
    covered_labels = matched_labels & expected_label_ids

    confirmed_with_label = [r for r in confirmed_rows if r["confirmed_label"]]
    # Precision is only meaningful when expected_confirmed labels exist;
    # without them every confirmed hypothesis would score as "unmatched".
    confirmed_precision = (
        round(len(confirmed_with_label) / len(confirmed_rows), 4)
        if confirmed_rows and expected_label_ids else None
    )
    distractor_confirmed = [
        r for r in confirmed_rows if r["rejected_labels"]
    ]
    has_any_labels = bool(expected_confirmed or expected_rejected)
    unsupported_confirmed = [
        r for r in confirmed_rows
        if has_any_labels and not r["confirmed_label"] and not r["rejected_labels"]
    ]

    # Verdict agreement: expected_confirmed labels should end CONFIRMED;
    # expected_rejected labels should end REJECTED (or never be generated).
    agreement_total = 0
    agreement_hits = 0
    label_outcomes: List[Dict[str, Any]] = []
    for label in expected_confirmed:
        lid = str(label.get("id"))
        rows = [r for r in hyp_rows if r["confirmed_label"] == lid]
        if not rows:
            label_outcomes.append({"label": lid, "kind": "expected_confirmed",
                                   "outcome": "not_generated", "agrees": False})
            agreement_total += 1
            continue
        # A hypothesis matching BOTH an expected_confirmed and an
        # expected_rejected label is ambiguous evidence: it must not be
        # credited as clean agreement for the expected label. Prefer a
        # matching row that is CONFIRMED and matches no distractor label.
        clean_confirmed = [
            r for r in rows
            if r["verdict"] == VERDICT_CONFIRMED and not r["rejected_labels"]
        ]
        if clean_confirmed:
            agrees = True
            outcome = VERDICT_CONFIRMED
        elif any(r["verdict"] == VERDICT_CONFIRMED for r in rows):
            agrees = False
            outcome = "ambiguous_confirmed"
        else:
            best = rows[0]
            agrees = False
            outcome = best["verdict"] or "unverified"
        agreement_total += 1
        agreement_hits += int(agrees)
        label_outcomes.append({"label": lid, "kind": "expected_confirmed",
                               "outcome": outcome, "agrees": agrees})
    for label in expected_rejected:
        lid = str(label.get("id"))
        rows = [r for r in hyp_rows if lid in r["rejected_labels"]]
        if not rows:
            # Distractor never generated — acceptable outcome.
            label_outcomes.append({"label": lid, "kind": "expected_rejected",
                                   "outcome": "not_generated", "agrees": True})
            agreement_total += 1
            agreement_hits += 1
            continue
        # Agree if every generated distractor-matching hypothesis was rejected
        # or stayed inconclusive; a CONFIRMED distractor disagrees.
        agrees = all(r["verdict"] != VERDICT_CONFIRMED for r in rows)
        agreement_total += 1
        agreement_hits += int(agrees)
        label_outcomes.append({"label": lid, "kind": "expected_rejected",
                               "outcome": ",".join(sorted({r["verdict"] or "unverified" for r in rows})),
                               "agrees": agrees})

    quality["hypotheses"] = {
        "total": n_hyp,
        "with_verdict": n_verified,
        "verification_coverage": round(n_verified / n_hyp, 4) if n_hyp else None,
        "confirmed": len(confirmed_rows),
        "rejected": len(rejected_rows),
        "inconclusive": len(inconclusive_rows),
        "unverified": n_hyp - n_verified,
        "expected_labels_total": len(expected_label_ids),
        "expected_labels_covered": len(covered_labels),
        "expected_coverage": (
            round(len(covered_labels) / len(expected_label_ids), 4)
            if expected_label_ids else None
        ),
        "confirmed_precision": confirmed_precision,
        "distractor_confirmed": len(distractor_confirmed),
        "distractor_confirmed_ids": [
            r["hypothesis_id"] for r in distractor_confirmed
        ],
        "unsupported_confirmed": len(unsupported_confirmed),
        "unsupported_confirmed_ids": [
            r["hypothesis_id"] for r in unsupported_confirmed
        ],
        "label_agreement_rate": (
            round(agreement_hits / agreement_total, 4) if agreement_total else None
        ),
        "label_outcomes": label_outcomes,
        "rows": hyp_rows,
        "plan_quality": summarize_plans(hyps),
    }

    # -- Verification --------------------------------------------------------
    check_count = 0
    checks_with_evidence = 0
    legacy_checks = 0
    legacy_decided_results = 0
    for r in ver_results:
        result_checks = [c for c in (r.get("checks") or []) if isinstance(c, dict)]
        # Records persisted before discriminating-check gating (Mission
        # 26.1) carry no ``discriminating``/``check_type`` fields; their
        # CONFIRMED/REJECTED verdicts were decided by evidence-grounding
        # PASSes and are not comparable to current-rule verdicts.
        is_legacy = any("discriminating" not in c for c in result_checks)
        if is_legacy and r.get("verdict") in (VERDICT_CONFIRMED, VERDICT_REJECTED):
            legacy_decided_results += 1
        for chk in result_checks:
            check_count += 1
            if "discriminating" not in chk:
                legacy_checks += 1
            if chk.get("evidence_ids"):
                checks_with_evidence += 1
    quality["verification"] = {
        "results_total": len(ver_results),
        "checks_total": check_count,
        "checks_with_evidence": checks_with_evidence,
        "legacy_checks": legacy_checks,
        "legacy_decided_results": legacy_decided_results,
        "verdicts": {
            VERDICT_CONFIRMED: sum(1 for r in ver_results if r.get("verdict") == VERDICT_CONFIRMED),
            VERDICT_REJECTED: sum(1 for r in ver_results if r.get("verdict") == VERDICT_REJECTED),
            VERDICT_INCONCLUSIVE: sum(1 for r in ver_results if r.get("verdict") == VERDICT_INCONCLUSIVE),
        },
    }

    # -- Evidence citations ---------------------------------------------------
    universe = collect_evidence_ids(result)
    cited = cited_evidence_ids(result)
    all_cited = cited["hypotheses"] | cited["verification"] | cited["proposals"]
    invalid = sorted(all_cited - universe)
    # When the pipeline produced no evidence at all, every citation is
    # unverifiable — reported as invalid rather than silently trusted.
    quality["evidence_citations"] = {
        "evidence_items": len(universe),
        "cited_total": len(all_cited),
        "cited_valid": len(all_cited & universe),
        "cited_invalid": invalid,
        "citation_precision": (
            round(len(all_cited & universe) / len(all_cited), 4) if all_cited else None
        ),
        "by_channel": {
            ch: len(ids) for ch, ids in cited.items()
        },
    }

    # -- Operational -----------------------------------------------------------
    stages = result.get("stages") or {}
    stage_failures = sum(
        1 for s in stages.values()
        if isinstance(s, dict) and str(s.get("status", "")).upper()
        in ("FAILED", "ERROR", "RATE_LIMITED")
    )
    cache_hits = sum(
        1 for s in stages.values()
        if isinstance(s, dict) and s.get("cache_hit")
    )
    # Token usage: orchestrator records top-level totals; older cached runs
    # only carry per-stage fields, so fall back to summing stages.
    def _tok(key: str) -> int:
        top = result.get(key)
        if isinstance(top, int) and top:
            return top
        return sum(
            int(s.get(key) or 0)
            for s in stages.values() if isinstance(s, dict)
        )

    quality["operational"] = {
        "llm_call_count": result.get("llm_call_count") or 0,
        "prompt_tokens": _tok("prompt_tokens"),
        "completion_tokens": _tok("completion_tokens"),
        "total_tokens": _tok("total_tokens"),
        "stage_failures": stage_failures,
        "cache_hits": cache_hits,
        "latency_seconds": latency_seconds,
    }

    return quality


def aggregate_quality(qualities: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate per-incident quality dicts into run-level metrics.

    Averages use only incidents where the metric is not None, so failed or
    unlabelled runs do not silently drag scores to zero.
    """
    def _avg(values: List[Optional[float]]) -> Optional[float]:
        vals = [v for v in values if v is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    hyp = [q.get("hypotheses") or {} for q in qualities]
    ver = [q.get("verification") or {} for q in qualities]
    cit = [q.get("evidence_citations") or {} for q in qualities]
    ops = [q.get("operational") or {} for q in qualities]

    labelled = [h for h in hyp if h.get("expected_labels_total")]

    return {
        "incidents": len(qualities),
        "labelled_incidents": len(labelled),
        "hypothesis_generation": {
            "total": sum(h.get("total") or 0 for h in hyp),
            "avg_per_incident": _avg([h.get("total") for h in hyp]),
            "confirmed": sum(h.get("confirmed") or 0 for h in hyp),
            "rejected": sum(h.get("rejected") or 0 for h in hyp),
            "inconclusive": sum(h.get("inconclusive") or 0 for h in hyp),
            "unverified": sum(h.get("unverified") or 0 for h in hyp),
        },
        "hypothesis_label_quality": {
            "expected_coverage": _avg([h.get("expected_coverage") for h in hyp]),
            "confirmed_precision": _avg([h.get("confirmed_precision") for h in hyp]),
            "label_agreement_rate": _avg([h.get("label_agreement_rate") for h in hyp]),
            "distractor_confirmed_total": sum(
                h.get("distractor_confirmed") or 0 for h in hyp
            ),
            "unsupported_confirmed_total": sum(
                h.get("unsupported_confirmed") or 0 for h in hyp
            ),
        },
        "plan_quality": {
            "steps_total": sum(
                (h.get("plan_quality") or {}).get("steps_total") or 0
                for h in hyp
            ),
            "weak_hypotheses": sum(
                (h.get("plan_quality") or {}).get("weak_hypotheses") or 0
                for h in hyp
            ),
            "artifact_grounded_ratio": _avg(
                [(h.get("plan_quality") or {}).get("artifact_grounded_ratio")
                 for h in hyp]
            ),
            "counts": {
                kind: sum(
                    ((h.get("plan_quality") or {}).get("counts") or {})
                    .get(kind) or 0
                    for h in hyp
                )
                for kind in (
                    "artifact_grounded", "operational", "generic",
                    "unmapped_language",
                )
            },
        },
        "verification": {
            "results_total": sum(v.get("results_total") or 0 for v in ver),
            "checks_total": sum(v.get("checks_total") or 0 for v in ver),
            "checks_with_evidence": sum(v.get("checks_with_evidence") or 0 for v in ver),
            "legacy_checks": sum(v.get("legacy_checks") or 0 for v in ver),
            "legacy_decided_results": sum(
                v.get("legacy_decided_results") or 0 for v in ver
            ),
            "avg_coverage": _avg(
                [(v.get("checks_with_evidence") or 0) / v["checks_total"]
                 if v.get("checks_total") else None for v in ver]
            ),
        },
        "evidence_citations": {
            "cited_total": sum(c.get("cited_total") or 0 for c in cit),
            "cited_valid": sum(c.get("cited_valid") or 0 for c in cit),
            "invalid_citations_total": sum(
                len(c.get("cited_invalid") or []) for c in cit
            ),
            "avg_citation_precision": _avg(
                [c.get("citation_precision") for c in cit]
            ),
        },
        "operational": {
            "total_llm_calls": sum(o.get("llm_call_count") or 0 for o in ops),
            "total_prompt_tokens": sum(o.get("prompt_tokens") or 0 for o in ops),
            "total_completion_tokens": sum(o.get("completion_tokens") or 0 for o in ops),
            "total_tokens": sum(o.get("total_tokens") or 0 for o in ops),
            "total_stage_failures": sum(o.get("stage_failures") or 0 for o in ops),
            "avg_latency_seconds": _avg([o.get("latency_seconds") for o in ops]),
        },
    }


def default_model() -> str:
    """Resolve the configured Groq model without instantiating a client
    (instantiation would require GROQ_API_KEY and defeat offline rescoring)."""
    try:
        from core.llm.groq import GroqLLMClient
        return os.getenv("GROQ_MODEL") or GroqLLMClient.DEFAULT_MODEL
    except Exception:
        return os.getenv("GROQ_MODEL") or "unknown"


def benchmark_provider() -> str:
    """Provider key the eval run would use, mirroring get_llm_client()."""
    return (os.getenv("SENTINEL_LLM_PROVIDER") or "groq").strip().lower() or "groq"


def benchmark_model(provider: Optional[str] = None) -> str:
    """Resolve the configured model id for the active provider without
    instantiating a client (avoids requiring API keys / model downloads)."""
    provider = provider or benchmark_provider()
    if provider in ("hf", "huggingface"):
        try:
            from core.llm.hf import HuggingFaceLLMClient
            return os.getenv("SENTINEL_HF_MODEL") or HuggingFaceLLMClient.DEFAULT_MODEL
        except Exception:
            return os.getenv("SENTINEL_HF_MODEL") or "unknown"
    return default_model()


def _git_dir(repo_root: Path) -> Optional[Path]:
    dotgit = repo_root / ".git"
    if dotgit.is_dir():
        return dotgit
    if dotgit.is_file():
        # Worktree/submodule: ".git" file contains "gitdir: <path>".
        try:
            for line in dotgit.read_text(encoding="utf-8").splitlines():
                if line.startswith("gitdir:"):
                    candidate = Path(line.split(":", 1)[1].strip())
                    if not candidate.is_absolute():
                        candidate = (repo_root / candidate).resolve()
                    return candidate
        except OSError:
            return None
    return None


def git_sha(repo_root: Path) -> str:
    """Read HEAD commit SHA without shelling out (eval runner policy)."""
    git_dir = _git_dir(repo_root)
    if git_dir is None:
        return "unknown"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"
    if not head.startswith("ref:"):
        return head or "unknown"
    ref = head.split(":", 1)[1].strip()
    # Loose ref first, then packed-refs.
    loose = git_dir / ref
    try:
        if loose.exists():
            return loose.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    try:
        packed = git_dir / "packed-refs"
        if packed.exists():
            for line in packed.read_text(encoding="utf-8").splitlines():
                if line.endswith(" " + ref):
                    return line.split(" ", 1)[0].strip()
    except OSError:
        pass
    return "unknown"


def git_state(repo_root: Path) -> Dict[str, Any]:
    """Working-tree provenance: HEAD SHA, dirty flag and a deterministic
    hash of the tracked diff plus untracked file names.

    ``git_sha`` alone cannot identify uncommitted source — the fingerprint
    prompt changes live in the working tree. The diff hash covers content
    changes to tracked files; untracked paths are hashed by name only
    (contents are not read, keeping secrets in e.g. an untracked env file
    out of the hash input — ``.env`` is gitignored regardless).
    """
    state: Dict[str, Any] = {
        "git_sha": git_sha(repo_root),
        "git_dirty": None,
        "git_diff_sha256": None,
    }
    try:
        status = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root, capture_output=True, text=True, timeout=15,
        )
        if status.returncode != 0:
            return state
        porcelain = status.stdout
        state["git_dirty"] = bool(porcelain.strip())
        if not state["git_dirty"]:
            return state
        diff = subprocess.run(
            ["git", "diff", "HEAD", "--binary"],
            cwd=repo_root, capture_output=True, text=True, timeout=30,
        )
        untracked = subprocess.run(
            ["git", "ls-files", "--others", "--exclude-standard"],
            cwd=repo_root, capture_output=True, text=True, timeout=15,
        )
        material = (
            (diff.stdout or "")
            + "\0"
            + "\n".join(sorted((untracked.stdout or "").splitlines()))
        )
        state["git_diff_sha256"] = _sha256_text(material)
    except Exception:
        pass  # provenance degrades to git_sha only; never fails a run
    return state


def _sha256_text(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def build_benchmark(
    repo_root: Path,
    incidents_dir: Path,
    labels: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
    prompt_fingerprint: Optional[str] = None,
) -> Dict[str, Any]:
    """Benchmark provenance block recorded in every eval summary.

    Tracks provider/model/dataset/git identity so two runs can be compared
    meaningfully. Prompt text is not versioned — prompts live inside agent
    code; ``git_sha`` is the prompt-version proxy until prompts are
    externalised.
    """
    import uuid

    labels = labels if labels is not None else load_labels()
    inc_names = []
    try:
        inc_names = sorted(
            d.name for d in incidents_dir.iterdir()
            if d.is_dir() and d.name.startswith("inc_")
        )
    except OSError:
        pass
    return {
        "run_id": run_id or (
            f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:6]}"
        ),
        "eval_version": EVAL_VERSION,
        "provider": benchmark_provider(),
        "model": benchmark_model(),
        "model_config": {
            "source": (
                "env SENTINEL_HF_MODEL or HuggingFaceLLMClient.DEFAULT_MODEL"
                if benchmark_provider() in ("hf", "huggingface")
                else "env GROQ_MODEL or GroqLLMClient.DEFAULT_MODEL"
            )
        },
        "prompt_version": "unversioned (git_sha is the proxy)",
        # Mission 37.6: real prompt fingerprint for live runs; None means
        # unavailable (e.g. offline rescoring of historical records) — never
        # back-filled with the current fingerprint.
        "prompt_fingerprint": prompt_fingerprint,
        "prompt_fingerprint_source": (
            "agents/hypothesis_engine.py rules+system prompt"
            if prompt_fingerprint else "unavailable"
        ),
        **git_state(repo_root),
        "dataset": "incidents/",
        "dataset_incidents": len(inc_names),
        "labels_dataset_version": labels.get("dataset_version"),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


__all__ = [
    "EVAL_VERSION",
    "aggregate_quality",
    "benchmark_model",
    "benchmark_provider",
    "build_benchmark",
    "cited_evidence_ids",
    "collect_evidence_ids",
    "compute_incident_quality",
    "default_model",
    "git_sha",
    "groups_match",
    "load_labels",
    "verdict_by_hypothesis",
]
