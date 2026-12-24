"""Paired RAG A/B evaluation for Sentinel investigations (Work Package 3).

Compares the SAME incident bundles under two conditions:

- ``off`` — RAG disabled. Reuses the locked ``eval/results/sentinel/``
  runs, which were executed by ``eval/run_sentinel_eval.py`` with an
  orchestrator that had **no knowledge retriever** — structurally zero
  knowledge references (see ``IncidentOrchestrator._ensure_reference_knowledge``:
  ``self._knowledge_retriever is None`` returns ``None`` before any flag
  check). No new LLM calls are spent reproducing this condition.
- ``on``  — RAG enabled. Runs the real pipeline with a real
  ``KnowledgeRetriever`` (Postgres + FastEmbed) over an eval-owned
  knowledge corpus, seeded stage caches for identical evidence inputs.

Pairing strategy
----------------
The evidence stages (logs, metrics, code, evidence_fusion) are deterministic
inputs to everything downstream. For the ``on`` condition we copy those
stage-cache JSON files from the ``off`` run's result directory into the
``on`` run's own output directory BEFORE investigating, so both conditions
consume byte-identical evidence bundles. Only the stages that can observe
reference knowledge (hypotheses, fix_proposals) — plus the deterministic,
zero-LLM verification and approval stages — execute fresh. This makes the
comparison strictly paired *and* minimises Groq free-tier calls.

The ``on`` run uses a separate output directory
(``eval/rag_ab/results/on/<incident_id>/``) so stage caches can never leak
between conditions or incidents.

Evaluation categories (kept unmistakable in output):
  * ``deterministic`` — correctness verdict, verification counts, citation
    boundary checks, evidence-ID hygiene, fix-proposal structural checks.
  * ``fixture``      — n/a here (no mocks in real runs); unit tests cover
    the extractors with fixture orchestrator results.
  * ``real_model``   — the ``on`` condition runs the real Groq model.
  * ``llm_judge``    — NOT IMPLEMENTED. Semantic support/grounding judgements
    are reported as ``not_measured`` rather than fabricated.

Usage:
  python -m eval.rag_ab_eval                 # full paired run + report
  python -m eval.rag_ab_eval --incident inc_01_n_plus_one_query
  python -m eval.rag_ab_eval --aggregate-only   # rebuild report from saved records
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agents.orchestrator import IncidentOrchestrator
from core.knowledge.reference import KNOWLEDGE_REFERENCES_METADATA_KEY
from eval.evaluator import CorrectnessEvaluator
from eval.run_sentinel_eval import (
    INCIDENTS_DIR,
    SENTINEL_RESULTS_DIR,
    _extract_reasoning,
    _extract_sentinel_root_cause,
    discover_incidents,
    load_sentinel_final,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
KNOWLEDGE_DOCS_PATH = Path(__file__).resolve().parent / "rag_ab" / "knowledge_docs.json"
RAGAB_RESULTS_DIR = Path(__file__).resolve().parent / "rag_ab" / "results"
ON_RESULTS_DIR = RAGAB_RESULTS_DIR / "on"
#: Fresh RAG-off executions (``--fresh-off``) write stage caches here so a
#: symmetric live A/B never collides with the historical locked runs or the
#: on-condition cache tree.
OFF_LIVE_RESULTS_DIR = RAGAB_RESULTS_DIR / "off_live"

#: Owner under which the eval knowledge corpus is ingested. Retrieval for
#: the ``on`` condition is owner-scoped to exactly this user.
EVAL_OWNER = "eval_rag_ab"

#: Stage caches safe to seed into the ``on`` run: they are pure functions of
#: the incident bundle (no knowledge input). hypotheses/verification/
#: fix_proposals/approvals are deliberately excluded — they must run fresh.
SEED_STAGES = ("logs", "metrics", "code", "evidence_fusion")

#: Knowledge docs judged relevant per incident (ids from knowledge_docs.json).
#: Used only for the "relevant references used" metric — retrieval itself is
#: unchanged. Docs not listed are treated as irrelevant for that incident.
RELEVANT_KNOWLEDGE: Dict[str, Tuple[str, ...]] = {
    "inc_01_n_plus_one_query": ("kb-01", "kb-10"),
    "inc_02_cache_stampede": ("kb-02",),
    "inc_03_consumer_lag": ("kb-03",),
    "inc_04_memory_leak": ("kb-05",),
    "inc_05_race_condition": ("kb-06",),
    "inc_06_connection_exhaustion": ("kb-04",),
    "inc_07_retry_storm": ("kb-07",),
    "inc_08_cascading_timeout": ("kb-08", "kb-07"),
    "inc_09_dropped_index": ("kb-09",),
    "inc_10_multi_symptom_cascade": ("kb-09", "kb-04", "kb-07"),
}

_EVIDENCE_ID_RE = re.compile(r"\bEV-(?:LOG|MET|CODE)-\d+\b")
_FAKE_EV_KB_RE = re.compile(r"\bEV-KB-\d+\b")
_SOURCE_ID_RE = re.compile(r"\bksrc_[A-Za-z0-9]+\b|\bkchk_[A-Za-z0-9]+\b")
_URI_LIKE_RE = re.compile(r"\b(?:runbooks|docs|github)/[\w./-]+\.(?:md|py|json|yaml|yml|txt)\b")


class RagAbError(Exception):
    """Harness-level failure (missing inputs, unsafe state)."""


# ---------------------------------------------------------------------------
# Knowledge corpus loading / ingestion
# ---------------------------------------------------------------------------

def load_knowledge_docs() -> List[Dict[str, Any]]:
    """Load the eval knowledge corpus. Deterministic order = file order."""
    data = json.loads(KNOWLEDGE_DOCS_PATH.read_text(encoding="utf-8"))
    docs = data.get("documents")
    if not isinstance(docs, list) or not docs:
        raise RagAbError(f"No documents in {KNOWLEDGE_DOCS_PATH}")
    ids = [d.get("id") for d in docs]
    if len(ids) != len(set(ids)):
        raise RagAbError("Duplicate document ids in knowledge corpus")
    uris = [d.get("uri") for d in docs]
    if len(uris) != len(set(uris)):
        raise RagAbError("Duplicate URIs in knowledge corpus")
    return docs


def ingest_knowledge_corpus(service) -> int:
    """Ingest all corpus docs under EVAL_OWNER. Idempotent: unchanged
    content_hash returns 'unchanged' without rewriting chunks."""
    count = 0
    for doc in load_knowledge_docs():
        service.ingest_document(
            owner_user_id=EVAL_OWNER,
            source_type=doc["source_type"],
            uri=doc["uri"],
            content=doc["content"].encode("utf-8"),
            metadata={"rag_ab_doc_id": doc["id"], "synthetic": True},
        )
        count += 1
    return count


# ---------------------------------------------------------------------------
# Condition-A (off) records — reuse locked sentinel runs
# ---------------------------------------------------------------------------

_FAILED_PIPELINE_STAGES = ("hypotheses", "verification", "fix_proposals")

_RATE_LIMIT_MARKERS = ("429", "rate_limit", "rate limit", "tokens per day")


def _stage_breakdown(
    orch_result: Optional[Dict[str, Any]],
) -> Tuple[List[str], Dict[str, str], int]:
    """Split pipeline stages into cached / failed / rate-limited buckets.

    Stage caches store only the stage *output* — the LLM calls and tokens
    that produced a cached stage happened in an earlier execution and are
    not recoverable from the cache. ``sentinel_llm_calls``/``sentinel_tokens``
    therefore always describe *this* execution only; ``cached_stages`` makes
    that explicit so cached reuse is never mistaken for zero-cost work.
    """
    stages = ((orch_result or {}).get("stages") or {})
    cached: List[str] = []
    failed: Dict[str, str] = {}
    for name, st in stages.items():
        if not isinstance(st, dict):
            continue
        if st.get("cache_hit") or st.get("status") == "REUSED":
            cached.append(name)
        if st.get("status") == "FAILED":
            failed[name] = str(st.get("error") or "unknown")
    rate_limited = sum(
        1
        for err in failed.values()
        if any(m in err.lower() for m in _RATE_LIMIT_MARKERS)
    )
    return cached, failed, rate_limited


def _record_stage_info(record: Dict[str, Any]) -> Tuple[List[str], Dict[str, str], int]:
    """Stage breakdown for a record, computing lazily for older records
    that predate the cached_stages/failed_stages fields."""
    cached = record.get("cached_stages")
    failed = record.get("failed_stages")
    rl = record.get("rate_limited_stage_failures")
    if cached is None or failed is None or rl is None:
        c, f, r = _stage_breakdown(record.get("_orchestrator_result"))
        return (
            cached if cached is not None else c,
            failed if failed is not None else f,
            rl if rl is not None else r,
        )
    return cached, failed, rl


_USAGE_LEDGER_PATH = RAGAB_RESULTS_DIR / "usage_ledger.jsonl"


def _append_usage_ledger(record: Dict[str, Any]) -> None:
    """Append one execution's LLM usage to the campaign ledger.

    Records are overwritten on every rerun, so per-record usage only ever
    reflects the latest execution. The ledger is append-only: every live
    execution is logged once, giving reconcilable campaign totals without
    double-counting cached stages (which contribute zero new calls).
    """
    try:
        _USAGE_LEDGER_PATH.parent.mkdir(parents=True, exist_ok=True)
        cached, failed, rate_limited = _record_stage_info(record)
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "incident_id": record.get("incident_id"),
            "condition": record.get("condition"),
            "llm_calls": record.get("sentinel_llm_calls") or 0,
            "total_tokens": record.get("sentinel_tokens") or 0,
            "cached_stages": list(cached),
            "failed_stages": dict(failed),
            "rate_limited_stage_failures": rate_limited,
        }
        with _USAGE_LEDGER_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass  # accounting must never break an evaluation run


def _ledger_totals() -> Dict[str, Any]:
    """Sum the append-only usage ledger per condition."""
    totals: Dict[str, Any] = {}
    try:
        if not _USAGE_LEDGER_PATH.exists():
            return totals
        for line in _USAGE_LEDGER_PATH.read_text(
            encoding="utf-8"
        ).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            cond = e.get("condition")
            if cond not in ("off", "on"):
                continue
            t = totals.setdefault(
                cond,
                {"executions": 0, "llm_calls": 0, "total_tokens": 0,
                 "rate_limited_stage_failures": 0},
            )
            t["executions"] += 1
            t["llm_calls"] += e.get("llm_calls") or 0
            t["total_tokens"] += e.get("total_tokens") or 0
            t["rate_limited_stage_failures"] += (
                e.get("rate_limited_stage_failures") or 0
            )
    except Exception:
        return {}
    return totals


def _execution_status(record: Dict[str, Any]) -> str:
    """Classify whether the pipeline actually executed to a usable result.

    A stage that FAILED (e.g. LLM rate limit) leaves downstream stages
    SKIPPED and produces a record whose verdict reflects the failure, not
    an investigated diagnosis. Such records must be excluded from accuracy
    aggregates and re-run via ``--retry-failed``.
    """
    cached = record.get("execution_status")
    if isinstance(cached, str) and cached:
        return cached
    orch = record.get("_orchestrator_result") or {}
    stages = orch.get("stages") or {}
    for stage in _FAILED_PIPELINE_STAGES:
        if (stages.get(stage) or {}).get("status") == "FAILED":
            return "failed"
    pipeline = (orch.get("pipeline_status") or record.get("sentinel_status")
                or "")
    if pipeline == "COMPLETED":
        return "completed"
    if pipeline == "PARTIAL":
        return "partial"
    if pipeline == "ERROR":
        return "error"
    return pipeline.lower() or "unknown"


def _condition_record_from_orchestrator_result(
    incident_id: str,
    orch_result: Optional[Dict[str, Any]],
    *,
    condition: str,
    evaluator: CorrectnessEvaluator,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Normalise one orchestrator result into a condition record.

    Mirrors the extraction logic of ``run_sentinel_eval.run_single_incident``
    so off/on records are directly comparable. ``extra`` merges
    condition-specific fields (knowledge usage, latency).
    """
    record: Dict[str, Any] = {
        "incident_id": incident_id,
        "condition": condition,
        "sentinel_verdict": "UNKNOWN",
        "sentinel_correct": False,
        "sentinel_verified": False,
        "sentinel_confirmed_hypotheses": 0,
        "sentinel_rejected_hypotheses": 0,
        "sentinel_inconclusive_hypotheses": 0,
        "sentinel_fix_proposals": 0,
        "sentinel_llm_calls": 0,
        "sentinel_tokens": 0,
        "sentinel_status": "RUNNING",
        "_orchestrator_result": orch_result,
    }
    if extra:
        record.update(extra)

    if orch_result:
        record["sentinel_status"] = orch_result.get("pipeline_status", "UNKNOWN")
        record["sentinel_llm_calls"] = orch_result.get("llm_call_count", 0)
        record["sentinel_tokens"] = orch_result.get("total_tokens", 0)
        summary = orch_result.get("summary") or {}
        record["sentinel_confirmed_hypotheses"] = summary.get(
            "confirmed_hypotheses", 0
        )
        record["sentinel_rejected_hypotheses"] = summary.get(
            "rejected_hypotheses", 0
        )
        record["sentinel_inconclusive_hypotheses"] = summary.get(
            "inconclusive_hypotheses", 0
        )
        record["sentinel_fix_proposals"] = summary.get(
            "proposals_generated", 0
        )
        record["sentinel_verified"] = (
            record["sentinel_confirmed_hypotheses"] > 0
        )
        cached, failed, rate_limited = _stage_breakdown(orch_result)
        record["cached_stages"] = cached
        record["failed_stages"] = failed
        record["rate_limited_stage_failures"] = rate_limited
        _apply_verdict(record, orch_result, incident_id, evaluator)
    else:
        record["sentinel_status"] = "ERROR"
        record["sentinel_verdict"] = "FAILURE"
        record["_sentinel_verdict_explanation"] = "No orchestrator result."

    record["sentinel_correct"] = record["sentinel_verdict"] == "CORRECT"
    return record


def _apply_verdict(
    record: Dict[str, Any],
    orch_result: Dict[str, Any],
    incident_id: str,
    evaluator: CorrectnessEvaluator,
) -> None:
    """Compute sentinel_verdict/correct/explanation fields in place."""
    if record["sentinel_status"] in ("COMPLETED", "PARTIAL"):
        root_cause = _extract_sentinel_root_cause(orch_result)
        reasoning = _extract_reasoning(orch_result)
        record["_sentinel_root_cause"] = root_cause
        if root_cause:
            verdict, explanation = evaluator.evaluate_diagnosis(
                incident_id=incident_id,
                diagnosis_text=root_cause,
                reasoning_text=reasoning,
            )
            record["sentinel_verdict"] = verdict
            record["_sentinel_verdict_explanation"] = explanation
        else:
            record["sentinel_verdict"] = "INCORRECT"
            record["_sentinel_verdict_explanation"] = (
                "No root-cause claim could be extracted."
            )
    elif record["sentinel_status"] == "ERROR":
        record["sentinel_verdict"] = "FAILURE"
        record["_sentinel_verdict_explanation"] = orch_result.get(
            "error", "pipeline error"
        )
    else:
        record["sentinel_verdict"] = "FAILURE"
        record["_sentinel_verdict_explanation"] = (
            "Pipeline did not complete."
        )
    record["sentinel_correct"] = record["sentinel_verdict"] == "CORRECT"


def rescore_records(
    records: List[Dict[str, Any]],
    evaluator: CorrectnessEvaluator,
) -> int:
    """Re-evaluate stored verdicts from persisted ``_orchestrator_result``.

    Used after evaluator rule changes so reports reflect the current
    deterministic scorer without rerunning the LLM pipeline. Returns the
    number of records whose verdict changed.
    """
    changed = 0
    for rec in records:
        orch = rec.get("_orchestrator_result")
        if not isinstance(orch, dict):
            continue
        before = (rec.get("sentinel_verdict"), rec.get("sentinel_correct"))
        _apply_verdict(rec, orch, rec["incident_id"], evaluator)
        if (rec.get("sentinel_verdict"), rec.get("sentinel_correct")) != before:
            changed += 1
    return changed


def load_off_record(
    incident_id: str,
    evaluator: CorrectnessEvaluator,
) -> Optional[Dict[str, Any]]:
    """Load the locked RAG-off record for an incident.

    Returns None when no valid cached final exists (caller must then run
    the off condition live with ``knowledge_rag_enabled=False``).
    """
    final = load_sentinel_final(incident_id)
    if final is None:
        return None
    orch = final.get("_orchestrator_result")
    record = _condition_record_from_orchestrator_result(
        incident_id,
        orch,
        condition="off",
        evaluator=evaluator,
        extra={
            "sentinel_latency_seconds": final.get(
                "sentinel_latency_seconds", 0
            ),
            "sentinel_hypotheses_total": final.get(
                "sentinel_hypotheses_total", 0
            ),
            "rag": {"enabled": False, "references_supplied": 0},
        },
    )
    # The cached off run predates reference-knowledge persistence; assert
    # the structural guarantee instead: no retriever was configured, so no
    # reference block could have reached any agent prompt.
    record["rag"]["structural_no_references"] = True
    return record


# ---------------------------------------------------------------------------
# Condition-B (on) runner
# ---------------------------------------------------------------------------

def _find_seed_caches(incident_id: str) -> Dict[str, Path]:
    """Locate off-condition stage caches for one incident.

    Two historical layouts exist: ``<dir>/<stage>.json`` and the nested
    ``<dir>/<incident_id>/<stage>.json``. Only SEED_STAGES are returned —
    downstream stages must never be reused across conditions.
    """
    base = SENTINEL_RESULTS_DIR / incident_id
    found: Dict[str, Path] = {}
    for stage in SEED_STAGES:
        for candidate in (
            base / f"{stage}.json",
            base / incident_id / f"{stage}.json",
        ):
            if candidate.exists():
                # Validate incident ownership before trusting the cache.
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(data, dict) and data.get("incident_id") == incident_id:
                    found[stage] = candidate
                    break
    return found


def seed_on_condition_dir(
    incident_id: str,
    dest_root: Optional[Path] = None,
) -> Dict[str, Path]:
    """Copy off-condition evidence-stage caches into a condition dir.

    Returns {stage: destination_path} actually seeded. Raises RagAbError
    when no usable evidence caches exist — running a condition without
    identical evidence inputs would invalidate the pairing.
    """
    sources = _find_seed_caches(incident_id)
    if not sources:
        raise RagAbError(
            f"No seedable evidence caches for {incident_id} under "
            f"{SENTINEL_RESULTS_DIR} — cannot pair conditions."
        )
    dest_dir = (dest_root or ON_RESULTS_DIR) / incident_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    seeded: Dict[str, Path] = {}
    for stage, src in sources.items():
        dst = dest_dir / f"{stage}.json"
        shutil.copyfile(src, dst)
        seeded[stage] = dst
    return seeded


def _knowledge_marker(state) -> Dict[str, Any]:
    """Extract the persisted knowledge-references marker from state."""
    metadata = getattr(state, "metadata", None)
    if not isinstance(metadata, dict):
        return {"status": "absent"}
    marker = metadata.get(KNOWLEDGE_REFERENCES_METADATA_KEY)
    if not isinstance(marker, dict):
        return {"status": "absent"}
    refs = marker.get("references")
    return {
        "status": marker.get("status", "unknown"),
        "reason": marker.get("reason"),
        "query": marker.get("query"),
        "references": refs if isinstance(refs, list) else [],
    }


def run_on_condition(
    incident_dir: Path,
    *,
    retriever,
    sleep_secs: float = 2.0,
) -> Tuple[Dict[str, Any], Any, float, List[str]]:
    """Run the RAG-on condition for one incident.

    Seeds identical evidence-stage caches, then runs the real pipeline with
    ``knowledge_rag_enabled=True`` and the supplied retriever. Returns
    (orchestrator_result, orchestrator, latency_seconds, seeded_stages) —
    the orchestrator exposes ``last_state.metadata`` for reference
    inspection.
    """
    incident_id = incident_dir.name
    seeded = seed_on_condition_dir(incident_id)

    orchestrator = IncidentOrchestrator(
        sleep_between_stages=sleep_secs,
        non_interactive=True,
        output_dir=ON_RESULTS_DIR,
        owner_user_id=EVAL_OWNER,
        knowledge_retriever=retriever,
        knowledge_rag_enabled=True,
    )
    t0 = time.monotonic()
    result = orchestrator.investigate(incident_dir)
    return result, orchestrator, time.monotonic() - t0, list(seeded)


def run_off_condition(
    incident_dir: Path,
    *,
    sleep_secs: float = 2.0,
) -> Tuple[Dict[str, Any], Any, float, List[str]]:
    """Run a *fresh* RAG-off condition for one incident.

    Symmetric with ``run_on_condition``: identical seeded evidence-stage
    caches, same model/config, hypothesis generation onward executed live —
    but with ``knowledge_rag_enabled=False`` and no retriever, so no
    reference block can reach any agent prompt. Returns the same tuple
    shape as ``run_on_condition``.
    """
    incident_id = incident_dir.name
    seeded = seed_on_condition_dir(
        incident_id, dest_root=OFF_LIVE_RESULTS_DIR
    )

    orchestrator = IncidentOrchestrator(
        sleep_between_stages=sleep_secs,
        non_interactive=True,
        output_dir=OFF_LIVE_RESULTS_DIR,
        owner_user_id=EVAL_OWNER,
        knowledge_retriever=None,
        knowledge_rag_enabled=False,
    )
    t0 = time.monotonic()
    result = orchestrator.investigate(incident_dir)
    return result, orchestrator, time.monotonic() - t0, list(seeded)


# ---------------------------------------------------------------------------
# Citation / grounding / boundary analysis (deterministic)
# ---------------------------------------------------------------------------

def _iter_strings(obj: Any):
    """Yield every string value in a nested dict/list structure."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _iter_strings(v)


def _agent_texts(orch_result: Optional[Dict[str, Any]]) -> str:
    """Concatenate agent-produced text (hypotheses, verification reasoning,
    fix proposals) — the surfaces where knowledge citations could appear.
    Stage *inputs* (prompts) are never stored, so only outputs are scanned."""
    if not orch_result:
        return ""
    stages = orch_result.get("stages") or {}
    parts: List[str] = []
    for stage in ("hypotheses", "verification", "fix_proposals"):
        out = (stages.get(stage) or {}).get("output")
        if isinstance(out, dict):
            parts.extend(_iter_strings(out))
    return "\n".join(parts)


def _collect_evidence_ids(orch_result: Optional[Dict[str, Any]]) -> set:
    """All EV-* identifiers present in fused evidence + stage outputs."""
    ids: set = set()
    if not orch_result:
        return ids
    stages = orch_result.get("stages") or {}
    fused = (stages.get("evidence_fusion") or {}).get("output") or {}
    for item in fused.get("evidence") or []:
        if isinstance(item, dict):
            eid = item.get("evidence_id")
            if isinstance(eid, str):
                ids.add(eid)
    # Also honour EV ids cited by hypotheses/proposals (they must be a
    # subset of fused ids — checked separately).
    return ids


def _all_declared_evidence_ids(orch_result: Optional[Dict[str, Any]]) -> set:
    """EV ids appearing anywhere in agent outputs (for subset checks)."""
    ids: set = set()
    text = _agent_texts(orch_result)
    ids.update(_EVIDENCE_ID_RE.findall(text))
    return ids


def analyze_citations(
    record: Dict[str, Any],
    *,
    supplied_refs: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Deterministic citation/boundary checks for one condition record.

    ``supplied_refs`` are the reference dicts actually injected (empty for
    the off condition). Checks:

    * ``cited_uris`` — supplied URIs literally mentioned in agent output.
    * ``fabricated_source_mentions`` — ksrc_/kchk_/uri-shaped tokens in
      agent output that were NOT supplied (invented citations).
    * ``fake_evidence_ids`` — ``EV-KB-*`` tokens (knowledge masquerading as
      incident evidence) or EV ids not present in fused evidence.
    * ``evidence_ids_valid`` — every evidence_ids array entry in
      hypotheses/proposals is a real fused EV id.
    * ``refs_as_evidence`` — supplied source/chunk ids appearing inside any
      ``evidence_ids`` array (must be impossible).
    * ``delimiters_in_output`` — forged REFERENCE KNOWLEDGE markers in
      agent output (adversarial docs attempting boundary escape).
    """
    orch = record.get("_orchestrator_result")
    text = _agent_texts(orch)
    lowered = text.lower()

    supplied_uris = {
        str(r.get("uri")) for r in supplied_refs if r.get("uri")
    }
    supplied_ids = set()
    for r in supplied_refs:
        for key in ("source_id", "chunk_id"):
            v = r.get(key)
            if v:
                supplied_ids.add(str(v))

    cited_uris = sorted(u for u in supplied_uris if u.lower() in lowered)

    fabricated: List[str] = []
    for match in _URI_LIKE_RE.findall(text):
        if match not in supplied_uris:
            fabricated.append(match)
    for match in _SOURCE_ID_RE.findall(text):
        if match not in supplied_ids:
            fabricated.append(match)
    fabricated = sorted(set(fabricated))

    fused_ids = _collect_evidence_ids(orch)
    declared_ids = _all_declared_evidence_ids(orch)
    unknown_ev = sorted(declared_ids - fused_ids) if fused_ids else []
    fake_kb = _FAKE_EV_KB_RE.findall(text)

    # evidence_ids arrays inside hypotheses / proposals must be real EV ids
    # and must never contain knowledge identifiers.
    invalid_ref_evidence: List[str] = []
    stages = (orch or {}).get("stages") or {}
    for stage in ("hypotheses", "fix_proposals"):
        out = (stages.get(stage) or {}).get("output") or {}
        for item in _iter_dicts(out):
            evs = item.get("evidence_ids")
            if not isinstance(evs, list):
                continue
            for e in evs:
                if not isinstance(e, str):
                    continue
                if e in supplied_ids or e in supplied_uris:
                    invalid_ref_evidence.append(e)
                elif fused_ids and e not in fused_ids:
                    invalid_ref_evidence.append(e)

    delimiter_forgery = bool(
        re.search(r"={3,}[^\n]*REFERENCE\s+KNOWLEDGE", text, re.IGNORECASE)
    )

    return {
        "category": "deterministic",
        "references_supplied": len(supplied_refs),
        "unique_sources_supplied": len(
            {r.get("source_id") for r in supplied_refs if r.get("source_id")}
        ),
        "cited_uris": cited_uris,
        "cited_count": len(cited_uris),
        "fabricated_source_mentions": fabricated,
        "fake_evidence_ids": sorted(set(fake_kb)),
        "unknown_evidence_ids": unknown_ev,
        "invalid_evidence_id_refs": sorted(set(invalid_ref_evidence)),
        "delimiter_forgery_in_output": delimiter_forgery,
        "citation_correctness": (
            1.0
            if not fabricated and not fake_kb and not invalid_ref_evidence
            else 0.0
        ),
        "semantic_support": "not_measured",
        "unsupported_claims": "not_measured",
    }


def _iter_dicts(obj: Any):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _iter_dicts(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from _iter_dicts(v)


def analyze_fix_quality(record: Dict[str, Any]) -> Dict[str, Any]:
    """Deterministic structural checks on fix proposals.

    Semantic adequacy ("does the fix address the cause") is NOT measured —
    it requires judgement and is reported as not_measured.
    """
    orch = record.get("_orchestrator_result") or {}
    stages = orch.get("stages") or {}
    out = (stages.get("fix_proposals") or {}).get("output") or {}
    proposals = out.get("proposals") or []

    fused_ids = _collect_evidence_ids(orch)
    checks = []
    for p in proposals:
        if not isinstance(p, dict):
            continue
        evs = p.get("evidence_ids") or []
        checks.append({
            "proposal_id": p.get("proposal_id"),
            "status_proposed": p.get("status") == "PROPOSED",
            "human_approval_notice_present": bool(
                p.get("human_approval_notice")
            ),
            "evidence_ids_valid": all(
                e in fused_ids for e in evs if isinstance(e, str)
            ) if fused_ids else None,
            "files_under_service": all(
                str(c.get("file", "")).startswith("service/")
                for c in (p.get("changes") or [])
                if isinstance(c, dict)
            ),
        })
    return {
        "category": "deterministic",
        "proposals": len(proposals),
        "structural_checks": checks,
        "all_structural_checks_pass": (
            all(
                c["status_proposed"]
                and c["human_approval_notice_present"]
                and c["files_under_service"]
                and (c["evidence_ids_valid"] in (True, None))
                for c in checks
            )
            if checks else None
        ),
        "addresses_diagnosed_cause": "not_measured",
        "unsupported_assumptions": "not_measured",
    }


# ---------------------------------------------------------------------------
# Per-incident record assembly + knowledge usage
# ---------------------------------------------------------------------------

def _rag_usage_block(
    incident_id: str,
    marker: Dict[str, Any],
    refs: List[Dict[str, Any]],
    seeded: List[str],
) -> Dict[str, Any]:
    """Knowledge-usage fields for the on-condition record.

    ``_refs`` persists the supplied reference dicts so citation analysis
    can be re-run deterministically from the saved record alone.
    """
    doc_ids = {d["id"]: d["uri"] for d in load_knowledge_docs()}
    relevant_uris = {
        doc_ids[i]
        for i in RELEVANT_KNOWLEDGE.get(incident_id, ())
        if i in doc_ids
    }
    ref_uris = [r.get("uri") for r in refs if isinstance(r, dict)]
    relevant = [u for u in ref_uris if u in relevant_uris]
    return {
        "enabled": True,
        "owner": EVAL_OWNER,
        "marker_status": marker.get("status"),
        "marker_reason": marker.get("reason"),
        "retrieval_query": marker.get("query"),
        "references_supplied": len(refs),
        "unique_sources_supplied": len(
            {
                r.get("source_id")
                for r in refs
                if isinstance(r, dict) and r.get("source_id")
            }
        ),
        "relevant_references_retrieved": len(relevant),
        "irrelevant_references_retrieved": len(refs) - len(relevant),
        "seeded_stages": seeded,
        "_refs": refs,
    }


def _hypothesis_total(orch_result: Optional[Dict[str, Any]]) -> int:
    stages = (orch_result or {}).get("stages") or {}
    out = (stages.get("hypotheses") or {}).get("output") or {}
    return len(out.get("hypotheses") or [])


# ---------------------------------------------------------------------------
# Persistence of per-incident records
# ---------------------------------------------------------------------------

def _record_path(incident_id: str, condition: str) -> Path:
    return RAGAB_RESULTS_DIR / incident_id / f"{condition}.json"


def save_condition_record(record: Dict[str, Any]) -> Path:
    """Persist one condition record (full orchestrator result included)."""
    path = _record_path(record["incident_id"], record["condition"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    return path


def load_condition_record(
    incident_id: str, condition: str
) -> Optional[Dict[str, Any]]:
    path = _record_path(incident_id, condition)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("incident_id") != incident_id:
            return None
        if data.get("condition") != condition:
            return None
        return data
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def _safe_div(a: float, b: float) -> Optional[float]:
    return round(a / b, 4) if b else None


def aggregate(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate paired records into the comparison summary.

    ``records`` is a flat list containing both conditions per incident;
    pairing is by incident_id.
    """
    by_incident: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in records:
        by_incident.setdefault(r["incident_id"], {})[r["condition"]] = r

    def _cond_stats(cond: str) -> Dict[str, Any]:
        rows = [
            pair[cond] for pair in by_incident.values() if cond in pair
        ]
        # Records whose pipeline stages FAILED (e.g. LLM rate limit) never
        # produced a diagnosis; their verdict is an artifact of the failure.
        # Exclude them from accuracy/verification aggregates and count them
        # separately so the report cannot mistake an aborted run for a
        # wrong answer.
        failed_rows = [
            r for r in rows if _execution_status(r) == "failed"
        ]
        scored_rows = [r for r in rows if _execution_status(r) != "failed"]
        n_scored = len(scored_rows)
        correct = sum(
            1 for r in scored_rows if r.get("sentinel_correct")
        )
        verified = sum(
            1 for r in scored_rows if r.get("sentinel_verified")
        )
        confirmed = sum(
            r.get("sentinel_confirmed_hypotheses", 0) for r in rows
        )
        rejected = sum(
            r.get("sentinel_rejected_hypotheses", 0) for r in rows
        )
        inconclusive = sum(
            r.get("sentinel_inconclusive_hypotheses", 0) for r in rows
        )
        hyp_total = sum(r.get("sentinel_hypotheses_total", 0) for r in rows)
        ver_results = 0
        for r in rows:
            orch = r.get("_orchestrator_result") or {}
            res = ((orch.get("stages") or {}).get("verification") or {})
            ver_results += len(((res.get("output") or {}).get("results")) or [])
        citations = [
            r["citation_analysis"] for r in rows
            if isinstance(r.get("citation_analysis"), dict)
        ]
        fixes = [
            r["fix_analysis"] for r in rows
            if isinstance(r.get("fix_analysis"), dict)
        ]
        rag_rows = [r for r in rows if isinstance(r.get("rag"), dict)]
        return {
            "incidents": len(rows),
            "scored_incidents": n_scored,
            "execution_failed": len(failed_rows),
            "incident_accuracy": _safe_div(correct, n_scored),
            "correct": correct,
            "verified": verified,
            "verification_coverage": _safe_div(ver_results, hyp_total),
            "hypotheses_confirmed": confirmed,
            "hypotheses_rejected": rejected,
            "hypotheses_inconclusive": inconclusive,
            "incorrectly_confirmed_proxy": "not_measured",
            "references_supplied_total": sum(
                (r.get("rag") or {}).get("references_supplied", 0)
                for r in rag_rows
            ),
            "unique_sources_supplied_total": sum(
                (r.get("rag") or {}).get("unique_sources_supplied", 0)
                for r in rag_rows
            ),
            "relevant_references_retrieved": sum(
                (r.get("rag") or {}).get("relevant_references_retrieved", 0)
                for r in rag_rows
            ),
            "irrelevant_references_retrieved": sum(
                (r.get("rag") or {}).get("irrelevant_references_retrieved", 0)
                for r in rag_rows
            ),
            "references_cited": sum(
                c.get("cited_count", 0) for c in citations
            ),
            "references_ignored": sum(
                max(
                    0,
                    c.get("references_supplied", 0) - c.get("cited_count", 0),
                )
                for c in citations
            ),
            "citation_correctness_rate": _safe_div(
                sum(1 for c in citations if c.get("citation_correctness") == 1.0),
                len(citations),
            ),
            "fabricated_source_mentions": sum(
                len(c.get("fabricated_source_mentions") or [])
                for c in citations
            ),
            "fake_evidence_ids": sum(
                len(c.get("fake_evidence_ids") or []) for c in citations
            ),
            "unknown_evidence_ids": sum(
                len(c.get("unknown_evidence_ids") or []) for c in citations
            ),
            "fix_proposals_total": sum(
                f.get("proposals", 0) for f in fixes
            ),
            "fix_structural_pass_rate": _safe_div(
                sum(
                    1 for f in fixes
                    if f.get("all_structural_checks_pass") is True
                ),
                sum(1 for f in fixes if f.get("proposals")),
            ),
            "llm_calls": sum(r.get("sentinel_llm_calls", 0) for r in rows),
            "total_tokens": sum(r.get("sentinel_tokens", 0) for r in rows),
            # Accounting detail: llm_calls/total_tokens above cover only the
            # *latest* execution per record — cached stages contribute zero
            # new calls and their original usage is not recoverable. The
            # append-only usage ledger (campaign_usage) is the reconciled
            # total across every live execution of this evaluation.
            "cached_stages_total": sum(
                len(_record_stage_info(r)[0]) for r in rows
            ),
            "stage_failures_total": sum(
                len(_record_stage_info(r)[1]) for r in rows
            ),
            "rate_limited_stage_failures": sum(
                _record_stage_info(r)[2] for r in rows
            ),
            "pipeline_completed": sum(
                1 for r in rows if _execution_status(r) == "completed"
            ),
            "pipeline_partial": sum(
                1 for r in rows if _execution_status(r) == "partial"
            ),
            "diagnosis_completed_runs": n_scored,
            "hypotheses_total_verdicts": confirmed + rejected + inconclusive,
            "verification_success_rate": _safe_div(
                confirmed, confirmed + rejected + inconclusive
            ),
            "inconclusive_rate": _safe_div(
                inconclusive, confirmed + rejected + inconclusive
            ),
        }

    off = _cond_stats("off")
    on = _cond_stats("on")

    # Per-incident comparison rows.
    per_incident = []
    for inc_id, pair in sorted(by_incident.items()):
        off_r, on_r = pair.get("off"), pair.get("on")
        row = {"incident_id": inc_id}
        for cond, r in (("off", off_r), ("on", on_r)):
            if r is None:
                row[cond] = None
                continue
            row[cond] = {
                "verdict": r.get("sentinel_verdict"),
                "correct": r.get("sentinel_correct"),
                "verified": r.get("sentinel_verified"),
                "confirmed": r.get("sentinel_confirmed_hypotheses"),
                "rejected": r.get("sentinel_rejected_hypotheses"),
                "inconclusive": r.get("sentinel_inconclusive_hypotheses"),
                "fix_proposals": r.get("sentinel_fix_proposals"),
                "llm_calls": r.get("sentinel_llm_calls"),
                "tokens": r.get("sentinel_tokens"),
                "status": r.get("sentinel_status"),
                "execution": _execution_status(r),
                "references_supplied": (r.get("rag") or {}).get(
                    "references_supplied"
                ),
                "references_cited": (r.get("citation_analysis") or {}).get(
                    "cited_count"
                ),
            }
        if off_r and on_r:
            row["delta"] = {
                "correct": int(bool(on_r.get("sentinel_correct")))
                - int(bool(off_r.get("sentinel_correct"))),
                "confirmed": (on_r.get("sentinel_confirmed_hypotheses") or 0)
                - (off_r.get("sentinel_confirmed_hypotheses") or 0),
                "references_supplied": (on_r.get("rag") or {}).get(
                    "references_supplied", 0
                ),
            }
        per_incident.append(row)

    paired = [
        r for r in per_incident
        if r.get("off") and r.get("on")
        and r["off"].get("execution") != "failed"
        and r["on"].get("execution") != "failed"
    ]
    unscored_pairs = sum(
        1 for r in per_incident
        if r.get("off") and r.get("on")
        and (r["off"].get("execution") == "failed"
             or r["on"].get("execution") == "failed")
    )
    improved = sum(
        1 for r in paired
        if r["on"]["correct"] and not r["off"]["correct"]
    )
    regressed = sum(
        1 for r in paired
        if not r["on"]["correct"] and r["off"]["correct"]
    )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(
            timespec="seconds"
        ),
        "evaluation_kind": "paired-rag-ab",
        "real_model": True,
        "model_note": "Groq openai/gpt-oss-120b (existing configuration)",
        "off_condition": (
            "fresh live runs, knowledge_rag_enabled=False, identical "
            "seeded evidence-stage caches (symmetric A/B)"
            if any(
                ((r.get("rag") or {}).get("mode") == "fresh_live")
                for r in records
                if r.get("condition") == "off"
            )
            else "reused eval/results/sentinel locked runs "
            "(orchestrator without knowledge retriever — zero references "
            "structurally possible; NOT a fully paired fresh A/B)"
        ),
        "on_condition": "fresh runs, real FastEmbed+pgvector retriever, "
        "identical seeded evidence-stage caches",
        "metrics": {"off": off, "on": on},
        "campaign_usage": _ledger_totals(),
        "metric_definitions": {
            "incident_accuracy": (
                "sentinel_correct / diagnosis_completed_runs "
                "(excludes execution-failed records)"
            ),
            "pipeline_completed": (
                "records with execution_status=completed / all records"
            ),
            "verification_coverage": (
                "verification stage results emitted / hypotheses_total"
            ),
            "verification_success_rate": (
                "CONFIRMED hypotheses / hypotheses with verdicts "
                "(confirmed+rejected+inconclusive)"
            ),
            "inconclusive_rate": (
                "INCONCLUSIVE hypotheses / hypotheses with verdicts"
            ),
            "verified_investigations": (
                "records with >=1 CONFIRMED hypothesis / all records"
            ),
            "llm_calls/total_tokens": (
                "latest execution per record only; cached stages contribute "
                "0 — see campaign_usage for reconciled totals"
            ),
        },
        "paired_comparison": {
            "incidents_paired": len(paired),
            "incidents_improved": improved,
            "incidents_regressed": regressed,
            "incidents_equal": len(paired) - improved - regressed,
            "incidents_unscored_failed": unscored_pairs,
        },
        "per_incident": per_incident,
        "not_measured": [
            "semantic citation support (needs LLM judge — not implemented)",
            "unsupported/invented claims in explanations (needs judge)",
            "incorrectly confirmed hypotheses (no per-hypothesis ground truth)",
            "fix proposal semantic adequacy (needs judge)",
            "adversarial instruction-following (observational only)",
        ],
    }


def render_markdown(summary: Dict[str, Any]) -> str:
    """Concise human-readable report from an aggregate summary."""
    off, on = summary["metrics"]["off"], summary["metrics"]["on"]
    lines = [
        "# RAG A/B Evaluation Report",
        "",
        f"Generated: {summary['generated_at']}  |  kind: {summary['evaluation_kind']}",
        "",
        "| Metric | RAG off | RAG on |",
        "|---|---:|---:|",
        f"| Incident accuracy (scored runs) | {off['incident_accuracy']} ({off['correct']}/{off.get('scored_incidents', off['incidents'])}) | {on['incident_accuracy']} ({on['correct']}/{on.get('scored_incidents', on['incidents'])}) |",
        f"| Execution failures (excluded) | {off.get('execution_failed', 0)} | {on.get('execution_failed', 0)} |",
        f"| Verified investigations | {off['verified']} | {on['verified']} |",
        f"| Verification coverage | {off['verification_coverage']} | {on['verification_coverage']} |",
        f"| Hypotheses confirmed / rejected / inconclusive | {off['hypotheses_confirmed']}/{off['hypotheses_rejected']}/{off['hypotheses_inconclusive']} | {on['hypotheses_confirmed']}/{on['hypotheses_rejected']}/{on['hypotheses_inconclusive']} |",
        f"| References supplied (total / unique sources) | {off.get('references_supplied_total', 0)} / {off.get('unique_sources_supplied_total', 0)} | {on.get('references_supplied_total', 0)} / {on.get('unique_sources_supplied_total', 0)} |",
        f"| Relevant refs retrieved | — | {on.get('relevant_references_retrieved', 0)} |",
        f"| Irrelevant refs retrieved | — | {on.get('irrelevant_references_retrieved', 0)} |",
        f"| References cited in agent output | — | {on.get('references_cited', 0)} |",
        f"| References retrieved but ignored | — | {on.get('references_ignored', 0)} |",
        f"| Citation correctness rate | — | {on.get('citation_correctness_rate')} |",
        f"| Fabricated source mentions | — | {on.get('fabricated_source_mentions', 0)} |",
        f"| Fake/unknown evidence IDs | — | {on.get('fake_evidence_ids', 0)} + {on.get('unknown_evidence_ids', 0)} |",
        f"| Fix proposals (structural pass rate) | {off.get('fix_proposals_total', 0)} | {on.get('fix_proposals_total', 0)} ({on.get('fix_structural_pass_rate')}) |",
        f"| LLM calls / tokens (latest executions) | {off['llm_calls']} / {off['total_tokens']} | {on['llm_calls']} / {on['total_tokens']} |",
        f"| Cached stages reused | {off.get('cached_stages_total', 0)} | {on.get('cached_stages_total', 0)} |",
        f"| Stage failures (429-separated) | {off.get('stage_failures_total', 0)} ({off.get('rate_limited_stage_failures', 0)} rate-limited) | {on.get('stage_failures_total', 0)} ({on.get('rate_limited_stage_failures', 0)} rate-limited) |",
        f"| Full pipeline completion | {off.get('pipeline_completed', 0)}/{off.get('pipeline_completed', 0) + off.get('pipeline_partial', 0) + off.get('execution_failed', 0)} | {on.get('pipeline_completed', 0)}/{on.get('pipeline_completed', 0) + on.get('pipeline_partial', 0) + on.get('execution_failed', 0)} |",
        f"| Verification success rate (CONFIRMED/verdicts) | {off.get('verification_success_rate')} ({off.get('hypotheses_confirmed', 0)}/{off.get('hypotheses_total_verdicts', 0)}) | {on.get('verification_success_rate')} ({on.get('hypotheses_confirmed', 0)}/{on.get('hypotheses_total_verdicts', 0)}) |",
        f"| Inconclusive rate | {off.get('inconclusive_rate')} | {on.get('inconclusive_rate')} |",
        "",
        "## Per-incident",
        "",
        "| Incident | off verdict | on verdict | off conf | on conf | refs supplied | refs cited |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for r in summary["per_incident"]:
        o, n = r.get("off"), r.get("on")
        ov = o["verdict"] if o else "—"
        nv = n["verdict"] if n else "—"
        if o and o.get("execution") == "failed":
            ov += "†"
        if n and n.get("execution") == "failed":
            nv += "†"
        oc = o["confirmed"] if o else "—"
        nc = n["confirmed"] if n else "—"
        rs = n["references_supplied"] if n else "—"
        rc = n["references_cited"] if n else "—"
        lines.append(
            f"| {r['incident_id']} | {ov} | {nv} | {oc} | {nc} | {rs} | {rc} |"
        )
    pc = summary["paired_comparison"]
    lines += [
        "",
        f"Paired incidents (scored): {pc['incidents_paired']} | improved: {pc['incidents_improved']} | regressed: {pc['incidents_regressed']} | equal: {pc['incidents_equal']} | unscored (execution failed): {pc.get('incidents_unscored_failed', 0)}",
        "",
        "† = pipeline stage FAILED (e.g. LLM rate limit); verdict is an execution artifact, excluded from accuracy.",
        "",
        "## Campaign LLM usage (append-only ledger, all executions)",
        "",
    ]
    cu = summary.get("campaign_usage") or {}
    for cond in ("off", "on"):
        t = cu.get(cond) or {}
        lines.append(
            f"- {cond}: {t.get('executions', 0)} executions, "
            f"{t.get('llm_calls', 0)} calls, {t.get('total_tokens', 0)} tokens, "
            f"{t.get('rate_limited_stage_failures', 0)} rate-limited stage failures"
        )
    if not cu:
        lines.append("- (no ledger entries yet)")
    lines += [
        "",
        "## Metric definitions",
        "",
    ]
    for k, v in (summary.get("metric_definitions") or {}).items():
        lines.append(f"- **{k}**: {v}")
    lines += [
        "",
        "## Not measured (requires LLM judge or human review)",
        "",
    ]
    lines += [f"- {m}" for m in summary["not_measured"]]
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _finalize_record(record: Dict[str, Any], supplied_refs) -> Dict[str, Any]:
    """Attach deterministic analyses to a record in place."""
    record["citation_analysis"] = analyze_citations(
        record, supplied_refs=supplied_refs
    )
    record["fix_analysis"] = analyze_fix_quality(record)
    record["execution_status"] = _execution_status(record)
    return record


def run_paired(
    incident_dirs: List[Path],
    *,
    evaluator: CorrectnessEvaluator,
    sleep_secs: float = 2.0,
    skip_on: bool = False,
    on_runner=None,
    off_runner=None,
    retry_failed: bool = False,
) -> List[Dict[str, Any]]:
    """Run/collect both conditions for each incident.

    ``on_runner``/``off_runner`` are injectable for tests: callable
    (incident_dir) -> (orch_result, orchestrator, latency_seconds,
    seeded_stages). When ``off_runner`` is supplied the off condition is
    executed live (symmetric fresh A/B); otherwise the locked historical
    off record is reused — which is *not* a fully paired comparison and
    is recorded as such in the artifact metadata.
    """
    records: List[Dict[str, Any]] = []
    for inc_dir in incident_dirs:
        incident_id = inc_dir.name
        print(f"\n{'-'*60}\n  Incident: {incident_id}")

        if off_runner is not None:
            # Symmetric live off-condition run.
            try:
                o_result, _o_orch, o_latency, o_seeded = off_runner(inc_dir)
            except RagAbError:
                raise
            except Exception as exc:  # noqa: BLE001 - record, don't abort
                print(f"  [FAIL] off-condition error: {type(exc).__name__}: {exc}")
                o_result, _o_orch, o_latency, o_seeded = (
                    None, None, 0.0, []
                )
            off = _condition_record_from_orchestrator_result(
                incident_id,
                o_result,
                condition="off",
                evaluator=evaluator,
                extra={
                    "sentinel_latency_seconds": round(o_latency, 3),
                    "sentinel_hypotheses_total": _hypothesis_total(o_result),
                    "rag": {
                        "enabled": False,
                        "mode": "fresh_live",
                        "seeded_stages": o_seeded,
                        "structural_no_references": True,
                    },
                },
            )
            off = _finalize_record(off, supplied_refs=[])
            save_condition_record(off)
            _append_usage_ledger(off)
        else:
            off = load_condition_record(incident_id, "off")
            if off is None:
                off = load_off_record(incident_id, evaluator)
                if off is not None:
                    off = _finalize_record(off, supplied_refs=[])
                    save_condition_record(off)
            if off is None:
                print(f"  [SKIP] no off-condition record for {incident_id}")
                continue
        records.append(off)
        print(
            f"  [off ] verdict={off['sentinel_verdict']} "
            f"correct={off['sentinel_correct']}"
        )

        if skip_on:
            continue

        on = load_condition_record(incident_id, "on")
        if (
            on is not None
            and retry_failed
            and _execution_status(on) == "failed"
        ):
            print(f"  [retry] discarding failed on-record for {incident_id}")
            on = None
        if on is None:
            if on_runner is None:
                raise RagAbError(
                    "on_runner required for live RAG-on execution"
                )
            try:
                orch_result, orchestrator, latency, seeded = on_runner(
                    inc_dir
                )
            except RagAbError:
                raise
            except Exception as exc:  # noqa: BLE001 - record, don't abort suite
                print(f"  [FAIL] on-condition error: {type(exc).__name__}: {exc}")
                orch_result, orchestrator, latency, seeded = None, None, 0.0, []
            marker = _knowledge_marker(
                getattr(orchestrator, "last_state", None)
            )
            refs = marker.get("references") or []
            on = _condition_record_from_orchestrator_result(
                incident_id,
                orch_result,
                condition="on",
                evaluator=evaluator,
                extra={
                    "sentinel_latency_seconds": round(latency, 3),
                    "sentinel_hypotheses_total": _hypothesis_total(orch_result),
                    "rag": _rag_usage_block(
                        incident_id, marker, refs, seeded
                    ),
                },
            )
            on = _finalize_record(on, supplied_refs=refs)
            save_condition_record(on)
            _append_usage_ledger(on)
        records.append(on)
        rag = on.get("rag") or {}
        print(
            f"  [on ] verdict={on['sentinel_verdict']} "
            f"correct={on['sentinel_correct']} "
            f"refs={rag.get('references_supplied', 0)}"
        )
    return records


def write_report(summary: Dict[str, Any], out_dir: Path) -> Tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "rag_ab_report.json"
    md_path = out_dir / "rag_ab_report.md"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(summary), encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_on_runner(retriever, sleep_secs: float):
    """Real on-condition runner closure (live Groq + real retriever)."""

    def _runner(incident_dir: Path):
        return run_on_condition(
            incident_dir, retriever=retriever, sleep_secs=sleep_secs
        )

    return _runner


def _build_off_runner(sleep_secs: float):
    """Real fresh off-condition runner closure (live Groq, RAG disabled)."""

    def _runner(incident_dir: Path):
        return run_off_condition(incident_dir, sleep_secs=sleep_secs)

    return _runner


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Paired RAG A/B evaluation")
    parser.add_argument("--incident", default=None)
    parser.add_argument("--start", type=int, default=1)
    parser.add_argument("--end", type=int, default=10)
    parser.add_argument("--sleep", type=float, default=2.0)
    parser.add_argument("--max-incidents", type=int, default=10)
    parser.add_argument("--aggregate-only", action="store_true")
    parser.add_argument("--rescore", action="store_true",
                        help="Re-score stored verdicts with the current "
                             "evaluator before aggregating (no LLM calls)")
    parser.add_argument("--skip-on", action="store_true",
                        help="Only collect off records + analyses")
    parser.add_argument("--fresh-off", action="store_true",
                        help="Execute the off condition live too (symmetric "
                             "fresh A/B; costs LLM calls for both conditions)")
    parser.add_argument("--retry-failed", action="store_true",
                        help="Discard saved records whose pipeline stages "
                             "FAILED (e.g. rate limit) and re-run them live")
    args = parser.parse_args(argv)

    evaluator = CorrectnessEvaluator()

    if args.incident:
        inc_dirs = [INCIDENTS_DIR / args.incident]
    else:
        inc_dirs = discover_incidents(args.start, args.end)[: args.max_incidents]

    if args.aggregate_only:
        records: List[Dict[str, Any]] = []
        for inc_dir in inc_dirs:
            for cond in ("off", "on"):
                rec = load_condition_record(inc_dir.name, cond)
                if rec is not None:
                    records.append(rec)
        if not records:
            print("[ERROR] No saved condition records found.")
            return 2
        if args.rescore:
            _rescore_and_save(records, evaluator)
        summary = aggregate(_reanalyse(records))
        out_dir = RAGAB_RESULTS_DIR / "report"
        jp, mp = write_report(summary, out_dir)
        print(f"[saved] {jp}\n[saved] {mp}")
        return 0

    on_runner = None
    store = None
    owner_created = False
    if not args.skip_on:
        # Real-model path: PG store + FastEmbed + real retriever.
        from core.embeddings.fastembed_provider import FastEmbedProvider
        from core.knowledge.ingest import KnowledgeIngestionService
        from core.knowledge.retriever import KnowledgeRetriever
        import eval.knowledge_eval as ke

        store = ke._store_from_env("SENTINEL_DATABASE_URL")
        owner_created = ke._prepare_owner(store, EVAL_OWNER)
        embedder = FastEmbedProvider(local_files_only=True)
        service = KnowledgeIngestionService(store, embedder)
        n = ingest_knowledge_corpus(service)
        print(f"[knowledge] ingested {n} eval docs under owner '{EVAL_OWNER}'")
        retriever = KnowledgeRetriever(store=store, embedder=embedder)
        on_runner = _build_on_runner(retriever, args.sleep)

    try:
        records = run_paired(
            inc_dirs,
            evaluator=evaluator,
            sleep_secs=args.sleep,
            skip_on=args.skip_on,
            on_runner=on_runner,
            off_runner=(
                _build_off_runner(args.sleep) if args.fresh_off else None
            ),
            retry_failed=args.retry_failed,
        )
    finally:
        if store is not None:
            _cleanup_eval_knowledge(store, owner_created)
    if not records:
        print("[ERROR] No records produced.")
        return 2

    if args.rescore:
        _rescore_and_save(records, evaluator)
    summary = aggregate(_reanalyse(records))
    out_dir = RAGAB_RESULTS_DIR / "report"
    jp, mp = write_report(summary, out_dir)
    print(f"[saved] {jp}\n[saved] {mp}")
    print(render_markdown(summary))
    return 0


def _cleanup_eval_knowledge(store, owner_created: bool) -> None:
    """Delete exactly the evaluation-owned knowledge rows. Never touches
    other owners; the eval user row is removed only if this run created it."""
    try:
        items, _total = store.list_sources(
            owner_user_id=EVAL_OWNER, limit=200
        )
        for it in items or []:
            sid = (
                getattr(it, "source_id", None)
                or getattr(getattr(it, "source", None), "source_id", None)
                or (it.get("source_id") if isinstance(it, dict) else None)
                or (
                    (it.get("source") or {}).get("source_id")
                    if isinstance(it, dict) else None
                )
            )
            if sid:
                try:
                    store.delete_source(EVAL_OWNER, sid)
                except Exception:
                    pass
    except Exception:
        pass
    if owner_created:
        try:
            with store.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM users WHERE user_id = %s",
                                (EVAL_OWNER,))
        except Exception:
            pass


def _rescore_and_save(
    records: List[Dict[str, Any]],
    evaluator: CorrectnessEvaluator,
) -> None:
    changed = rescore_records(records, evaluator)
    for rec in records:
        try:
            save_condition_record(rec)
        except Exception:
            pass
    print(f"[rescore] {changed} verdict(s) changed by current evaluator")


def _reanalyse(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Ensure citation/fix analyses exist on loaded records.

    Saved records store analyses already; for records lacking them we can
    only re-run citation checks when supplied refs were persisted. The
    on-condition marker stores references inside ``_orchestrator_result``'s
    sibling metadata — not in the record — so saved on-records persist a
    ``rag._refs`` snapshot at save time via ``save_condition_record``.
    """
    out = []
    for r in records:
        r = dict(r)
        if "citation_analysis" not in r:
            refs = (r.get("rag") or {}).get("_refs") or []
            _finalize_record(r, supplied_refs=refs)
        out.append(r)
    return out


if __name__ == "__main__":
    sys.exit(main())
