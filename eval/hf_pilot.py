"""Mission 34 pilot: real local Hugging Face inference checks (CPU-only).

Two modes, both offline-safe for Groq (never touches it):

  python -m eval.hf_pilot probe    --incident inc_01_n_plus_one_query
  python -m eval.hf_pilot incident --incident inc_01_n_plus_one_query

Requires SENTINEL_LLM_PROVIDER=hf and SENTINEL_HF_MODEL=<model>. Uses CPU
inference only (SENTINEL_HF_DEVICE defaults to cpu). Incident mode writes to
an isolated results dir (eval/results/hf_pilot/) so cached Groq evaluations
are never overwritten.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

PILOT_RESULTS_DIR = REPO_ROOT / "eval" / "results" / "hf_pilot"


def _rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / (1024 * 1024)
    except Exception:
        return -1.0


class _PeakSampler:
    """Background RSS sampler for peak-memory measurement."""

    def __init__(self, interval: float = 0.5):
        self._interval = interval
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.peak_mb = 0.0
        self.baseline_mb = _rss_mb()
        self.peak_mb = self.baseline_mb

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            self.peak_mb = max(self.peak_mb, _rss_mb())
            time.sleep(self._interval)

    def stop(self) -> float:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        return self.peak_mb


def _client():
    from core.llm import get_llm_client

    # get_llm_client() honours SENTINEL_LLM_PROVIDER; force_new avoids a
    # stale singleton from earlier tests in the same process.
    return get_llm_client(force_new=True)


def cmd_probe(args: argparse.Namespace) -> int:
    """One representative structured-generation call via LogsAgent."""
    from agents.logs_agent import LogsAgent

    incident_dir = REPO_ROOT / "incidents" / args.incident
    if not incident_dir.is_dir():
        print(f"[probe] incident not found: {incident_dir}")
        return 2

    sampler = _PeakSampler()
    client = _client()
    print(f"[probe] provider={client.provider_name} model={client.model} "
          f"device={getattr(client, 'device', '?')} dtype={getattr(client, 'torch_dtype', '?')}")
    print(f"[probe] baseline RSS {sampler.baseline_mb:.0f} MB")

    t0 = time.monotonic()
    sampler.start()
    try:
        result = LogsAgent(llm_client=client).extract_evidence(incident_dir)
    finally:
        peak = sampler.stop()
    elapsed = time.monotonic() - t0

    usage = client.get_session_token_usage()
    summary = result.get("summary", "")
    evidence = result.get("evidence") or result.get("items") or []
    print(f"[probe] elapsed {elapsed:.1f}s  peak RSS {peak:.0f} MB")
    print(f"[probe] llm_calls={usage['llm_calls']} "
          f"prompt_tokens={usage['prompt_tokens']} "
          f"completion_tokens={usage['completion_tokens']}")
    print(f"[probe] evidence_items={len(evidence)} summary={summary[:160]!r}")
    out = PILOT_RESULTS_DIR / "probe"
    out.mkdir(parents=True, exist_ok=True)
    safe_model = str(client.model).replace("/", "_")
    probe_path = out / f"{args.incident}__{safe_model}.json"
    probe_path.write_text(json.dumps({
        "mode": "probe",
        "incident": args.incident,
        "provider": client.provider_name,
        "model": client.model,
        "device": getattr(client, "device", None),
        "torch_dtype": getattr(client, "torch_dtype", None),
        "elapsed_seconds": round(elapsed, 2),
        "peak_rss_mb": round(peak, 1),
        "token_usage": usage,
        "evidence_count": len(evidence),
        "summary": summary,
        "result_keys": sorted(result.keys()),
    }, indent=2), encoding="utf-8")
    print(f"[probe] saved {probe_path}")
    return 0


def cmd_incident(args: argparse.Namespace) -> int:
    """Run the full Sentinel pipeline on ONE incident, isolated results dir."""
    import eval.run_sentinel_eval as runner
    from eval.evaluator import CorrectnessEvaluator
    from eval.quality import load_labels

    incident_dir = REPO_ROOT / "incidents" / args.incident
    if not incident_dir.is_dir():
        print(f"[incident] incident not found: {incident_dir}")
        return 2

    client = _client()
    print(f"[incident] provider={client.provider_name} model={client.model} "
          f"device={getattr(client, 'device', '?')}")

    # Isolate all cached artefacts per model — never touch eval/results/sentinel/
    # and never share stage caches between different models.
    safe_model = str(client.model).replace("/", "_")
    runner.SENTINEL_RESULTS_DIR = PILOT_RESULTS_DIR / "sentinel" / safe_model

    evaluator = CorrectnessEvaluator()
    labels = load_labels()
    baseline_rows = runner.load_baseline_csv()

    sampler = _PeakSampler()
    t0 = time.monotonic()
    sampler.start()
    try:
        record = runner.run_single_incident(
            incident_dir=incident_dir,
            sleep_secs=args.sleep,
            evaluator=evaluator,
            baseline_rows=baseline_rows,
            force_rerun=True,
            labels=labels,
        )
    finally:
        peak = sampler.stop()
    elapsed = time.monotonic() - t0

    usage = client.get_session_token_usage()
    quality = record.get("_quality") or {}
    verdict = record.get("sentinel_verdict") or record.get("verdict") or "?"
    print(f"[incident] elapsed {elapsed:.1f}s  peak RSS {peak:.0f} MB")
    print(f"[incident] llm_calls={usage['llm_calls']} "
          f"tokens={usage['total_tokens']} verdict={verdict}")
    print(f"[incident] quality keys: {sorted(quality.keys())}")

    out = PILOT_RESULTS_DIR / "incident"
    out.mkdir(parents=True, exist_ok=True)
    safe_model = str(client.model).replace("/", "_")
    dest = out / f"{args.incident}__{safe_model}.json"
    dest.write_text(json.dumps({
        "mode": "incident",
        "incident": args.incident,
        "provider": client.provider_name,
        "model": client.model,
        "elapsed_seconds": round(elapsed, 2),
        "peak_rss_mb": round(peak, 1),
        "token_usage": usage,
        "verdict": verdict,
        "record": record,
    }, indent=2, default=str), encoding="utf-8")
    print(f"[incident] saved {dest}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["probe", "incident"])
    parser.add_argument("--incident", required=True)
    parser.add_argument("--sleep", type=float, default=0.0)
    args = parser.parse_args()
    if args.mode == "probe":
        return cmd_probe(args)
    return cmd_incident(args)


if __name__ == "__main__":
    raise SystemExit(main())
