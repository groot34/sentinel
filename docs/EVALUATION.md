# Sentinel Evaluation Guide

How to run, interpret and extend Sentinel's AI evaluation system.

> **Honesty rule:** all numbers below come from deterministic code or
> human-authored labels — never from an LLM judge. Historical headline
> results (10/10 root-cause accuracy) reflect a 10-incident synthetic
> dataset and must not be read as general model accuracy.

## 1. What exists

| Component | Path | Purpose |
|---|---|---|
| Baseline runner | `eval/run_eval.py` | Single-shot `BaselineAgent` diagnosis per incident |
| Sentinel runner | `eval/run_sentinel_eval.py` | Full `IncidentOrchestrator` pipeline + baseline comparison |
| Quality metrics | `eval/quality.py` | Mission 31: hypothesis/evidence/verification/operational metrics |
| Incident labels | `eval/incident_labels.json` | Human-authored expected root causes & distractors |
| Root-cause evaluator | `eval/evaluator.py` | Deterministic CORRECT/INCORRECT/REVIEW keyword verdicts |
| Retrieval metrics | `eval/retrieval_metrics.py` | P@k, R@k, MRR, nDCG@k (shared by knowledge evals) |
| Knowledge eval | `eval/knowledge_eval.py` | FastEmbed + pgvector retrieval benchmark (needs DB) |
| RAG A/B eval | `eval/rag_ab_eval.py` | Paired RAG-off vs RAG-on investigation runs |

Dataset: `incidents/inc_01..inc_10`, each with `ground_truth.md`,
synthetic logs/metrics/code, and a detection test. `ground_truth.md` is
read **only** by evaluators after a run completes — runtime agents never
see it (enforced by AST-scan tests).

## 2. Commands

```bash
# Live Sentinel run (calls Groq — costs quota, needs GROQ_API_KEY)
python -m eval.run_sentinel_eval                    # all 10 incidents
python -m eval.run_sentinel_eval --incident inc_07_retry_storm
python -m eval.run_sentinel_eval --force-rerun      # ignore cached results

# Offline rescore — recompute Mission 31 metrics from cached
# eval/results/sentinel/*/sentinel_final.json, zero LLM calls
python -m eval.run_sentinel_eval --rescore
python -m eval.run_sentinel_eval --rescore --incident inc_03_consumer_lag

# Baseline (single-shot) evaluation — also live LLM
python -m eval.run_eval --mode baseline
python -m eval.run_eval --mode compare

# Retrieval benchmarks (need PostgreSQL + FastEmbed model download)
python -m eval.knowledge_eval --dataset v2 --allow-download
python -m eval.knowledge_experiments --dataset v2 --allow-download

# RAG A/B paired investigation eval — live LLM
python -m eval.rag_ab_eval --max-incidents 3
```

Outputs:

- `eval/results/sentinel/<incident>/sentinel_final.json` — per-incident record incl. `_orchestrator_result` and `_quality`
- `eval/final_comparison.csv` — per-incident baseline vs Sentinel
- `eval/final_summary.json` — aggregate accuracy + `quality` + `benchmark` blocks
- `eval/results_baseline.csv`, `eval/baseline_summary.json` — baseline artefacts
- `eval/rag_ab/results/` — paired run JSONs + report

## 3. Metrics (Mission 31)

Computed by `eval/quality.py` from the persisted orchestrator result —
works on cached runs via `--rescore`.

### Hypothesis label quality

Labels live in `eval/incident_labels.json` (`dataset_version:
incident-labels-v1`), authored from each `ground_truth.md`:

- `expected_confirmed` — keyword groups (AND-of-ORs) describing the true
  root cause; matched against hypothesis `claim` +
  `supporting_reasoning` + `falsification_criteria`.
- `expected_rejected` — distractor/symptom keywords that must not be
  CONFIRMED.

| Metric | Meaning |
|---|---|
| `expected_coverage` | fraction of expected_confirmed labels matched by ≥1 generated hypothesis |
| `confirmed_precision` | fraction of CONFIRMED hypotheses matching an expected_confirmed label (null when no labels) |
| `label_agreement_rate` | expected_confirmed labels that ended CONFIRMED + expected_rejected labels that were rejected/never generated |
| `distractor_confirmed` | CONFIRMED hypotheses matching distractor keywords — over-confirmation signal |
| `unsupported_confirmed` | CONFIRMED hypotheses matching no label at all |
| `verification_coverage` | hypotheses with a verification verdict / total hypotheses |

### Evidence citations

Every `evidence_ids` reference in hypotheses, verification checks and fix
proposals is validated against the union of evidence items emitted by the
logs/metrics/code/fusion stages:

- `citation_precision` = valid citations / total citations
- `cited_invalid` lists fabricated/unknown IDs
- Knowledge-RAG references are a separate metadata channel and are never
  counted as citations.

### Verification

`results_total`, `checks_total`, `checks_with_evidence`, verdict
distribution (CONFIRMED/REJECTED/INCONCLUSIVE).

### Operational

`llm_call_count`, `prompt/completion/total_tokens` (orchestrator-recorded;
0 on runs predating token tracking), `stage_failures`, `cache_hits`,
`latency_seconds`.

## 4. Benchmark provenance

Every `final_summary.json` now carries a `benchmark` block:

```json
{
  "run_id": "20261224T082228Z-58f3ca",
  "eval_version": "m31-quality-v1",
  "provider": "groq",
  "model": "openai/gpt-oss-120b",
  "git_sha": "<HEAD at run time>",
  "dataset_incidents": 10,
  "labels_dataset_version": "incident-labels-v1",
  "mode": "live pipeline run | rescore (offline, no LLM calls)"
}
```

Compare two runs by `benchmark.model`, `benchmark.git_sha` and
`benchmark.labels_dataset_version`. Prompts are not separately versioned —
`git_sha` is the proxy until prompts are externalised.

## 5. Adding a new incident

1. Create `incidents/inc_NN_<slug>/` with `logs/`, `metrics/`,
   `service/`, `git_diff.patch`, `docker-compose.yml`, detection test.
2. Write `ground_truth.md` with `## Root Cause` (or `## Underlying Root
   Cause`), `## Causal Chain`, `## Distractor`, `## Minimal Fix`,
   `## Detection Test`.
3. Add an entry to `CANONICAL_INCIDENT_CRITERIA` in `eval/evaluator.py`
   (required keyword groups + distractors).
4. Add labels to `eval/incident_labels.json` and bump
   `dataset_version` (e.g. `incident-labels-v2`).
5. `python tests/validate_incidents.py` must pass.

Do **not** derive labels from model output — labels are human-authored
from ground truth only.

## 6. Interpreting results

- `sentinel.accuracy` counts failures in the denominator — a crashed run
  is wrong, not absent.
- `REVIEW` verdicts are ambiguous diagnoses needing human adjudication;
  they count as not-correct.
- `confirmed_precision < 1.0` means the pipeline CONFIRMED hypotheses that
  do not match any expected label — inspect `quality.hypotheses.rows` in
  the per-incident record (or the label outcomes) before trusting a run.
- `distractor_confirmed > 0` means a known-bad explanation was verified —
  treat the run's root cause with suspicion even if the headline verdict
  is CORRECT.
- `citation_precision < 1.0` means hypotheses/checks cite evidence IDs
  that were never produced — a hallucination signal.
- Cached `sentinel_final.json` files from before token tracking report
  `total_tokens: 0`; only `llm_call_count` and latency are meaningful for
  them.

## 7. Known limitations

- Labels are keyword-based: paraphrased-but-correct hypotheses can score
  as unmatched (conservative direction — under-credits, never
  over-credits).
- `expected_rejected` matching is lexical; a hypothesis discussing a
  distractor as *rejected reasoning* could false-positive. Review
  `distractor_confirmed_ids` before acting.
- 10 synthetic incidents — statistical power is low; treat deltas < ~20pp
  as noise.
- No LLM-as-judge anywhere by design; semantic equivalence beyond keyword
  groups is not measured.
- Token/cost data only exists for runs after orchestrator token tracking;
  Groq free-tier pricing is not consulted, so no cost estimates.
- `prompt_version` is `unversioned`; `git_sha` proxies it.

## 8. Experimental local models (`SENTINEL_LLM_PROVIDER=hf`)

Sentinel can route all agent LLM calls to a local Hugging Face model for
controlled comparison against Groq. **Groq remains the default** — nothing
changes unless `SENTINEL_LLM_PROVIDER` is set.

Setup (one-time, ~2–4 GB of Python packages plus the model weights on first
run — do this deliberately, weights are NOT committed):

```bash
pip install torch --index-url https://download.pytorch.org/whl/cpu   # CPU wheel
pip install -r requirements-hf.txt                                # transformers
```

Configuration (environment or `.env`):

```bash
SENTINEL_LLM_PROVIDER=hf                  # or 'huggingface'; unset/anything else = groq
SENTINEL_HF_MODEL=HuggingFaceTB/SmolLM2-1.7B-Instruct
SENTINEL_HF_DEVICE=cpu                   # cpu | cuda | gpu | <cuda index>
SENTINEL_HF_MAX_NEW_TOKENS=2048
```

Running a comparison:

```bash
# Groq baseline (default)
python -m eval.run_sentinel_eval

# Local model — same command, different env
SENTINEL_LLM_PROVIDER=hf python -m eval.run_sentinel_eval
```

Each run's `final_summary.json` `benchmark` block records `provider`,
`model`, `git_sha`, `dataset` version and `run_id`, so the two summaries are
directly comparable. Per-incident caches (`sentinel_final.json`) are
provider/model-scoped: a cached Groq result is never reused for an HF run
(and vice versa) — the runner detects the mismatch and re-runs instead of
misattributing verdicts. Compare `quality` blocks: root-cause accuracy,
`confirmed_precision`, `distractor_confirmed`, `label_agreement_rate`,
`citation_precision`, latency and token usage. Note that local-model token
counts are **estimates** (re-tokenised text, no provider usage API).

### Model shortlist ( GTX 1650 / 4 GB VRAM, CPU fallback )

| Model | ~Size (fp16) | Licence | Local feasibility | Notes |
|---|---|---|---|---|
| `HuggingFaceTB/SmolLM2-1.7B-Instruct` | ~3.4 GB | Apache-2.0 | Good — fits 4 GB VRAM or CPU | Default; strong instruction following for size |
| `Qwen/Qwen2.5-1.5B-Instruct` | ~3.1 GB | Apache-2.0 | Good | Good JSON adherence in practice |
| `Qwen/Qwen2.5-0.5B-Instruct` | ~1.0 GB | Apache-2.0 | Excellent, fast even on CPU | Weakest reasoning; useful floor |
| `meta-llama/Llama-3.2-1B-Instruct` | ~2.5 GB | Llama 3.2 Community | Good | Requires accepting HF license terms |
| `google/gemma-3-1b-it` | ~2.0 GB | Gemma Terms of Use | Good | Gated repo; licence restricts some uses |

Avoid >3B models (e.g. Phi-3.5-mini 3.8B, Qwen2.5-7B): they exceed 4 GB VRAM
and are painfully slow on CPU for a 10-incident × ~6-call pipeline.

### Limitations of the HF path

- **Prompt-enforced JSON only** — no grammar-constrained decoding; small
  models will sometimes emit malformed JSON → `LLMJSONParseError` → stage
  failure. That is honest signal, not a bug.
- **No retries** — local inference is single-attempt; deterministic failures
  are surfaced immediately.
- **Slower** — CPU inference of even 1–2B models is minutes per call vs
  Groq's sub-second; a 10-incident eval can take hours. Use `SENTINEL_HF_DEVICE=cuda`
  if a compatible GPU is present.
- **First run downloads weights** from huggingface.co — needs network once.
- Token counts are approximations; latency includes only generation time,
  not model load (load happens once per process).

### Pilot results (Mission 34, CPU, GTX 1650 host / 16 GB RAM)

Real inference was executed on `inc_01_n_plus_one_query` (artefacts under
`eval/results/hf_pilot/`, isolated from cached Groq results):

| Model | Probe call | Full incident | Outcome |
|---|---|---|---|
| Qwen2.5-1.5B-Instruct | 1423 s, 2521 tok, 3.1 GB RSS | 3206 s, 4 calls, 12 259 tok, 3.6 GB RSS | PARTIAL — logs/metrics/code/fusion OK; **hypothesis_engine FAILED**: valid JSON but `knowledge_references` emitted at wrong nesting level → schema `additionalProperties:false` rejection |
| Qwen2.5-0.5B-Instruct | 528 s, 2661 tok, 1.5 GB RSS | 1080 s, 4 calls, 12 380 tok, 1.6 GB RSS | PARTIAL — same stages OK; hypothesis_engine FAILED earlier: output not parseable as JSON |

Both runs ended `PARTIAL`/`INCORRECT` at the hypothesis stage; deterministic
verification never ran (no hypotheses to verify — honest degradation, not a
false pass). Groq on the same incident: `COMPLETED`/`CORRECT`. Conclusion:
≤1.5B local models are **not reliable** for Sentinel's strict structured
contract on this hardware — usable only for experimentation on the simpler
agent stages, not for benchmarking root-cause quality. A mid-size model
(3B+, quantized) or GPU offload would be the next feasibility question.

## 9. Test types

| Suite | Type |
|---|---|
| `tests/test_eval_quality.py` | Fixture-based, offline, deterministic |
| `tests/test_hf_llm.py` | Mocked pipeline/tokenizer — adapter contract only, no real inference |
| `tests/test_eval.py`, `test_final_evaluation.py` | Mocked orchestrator/agent, offline |
| `tests/test_knowledge_retrieval_eval.py` | Offline synthetic retrieval benchmark |
| `eval/knowledge_eval.py`, `knowledge_experiments.py` | Real FastEmbed + live PostgreSQL |
| `eval/run_eval.py`, `run_sentinel_eval.py`, `rag_ab_eval.py` | Live Groq LLM calls |

CI runs only the offline test suite (`pytest tests`) plus incident
dataset validation — eval runners are deliberately not in CI because they
consume LLM quota.
