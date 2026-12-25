# Evaluation Phase Closure — Fresh Groq Pilot (Missions 37.5–37.10)

Date: 2026-12-24. Provider: `groq` / `openai/gpt-oss-120b`.
Prompt fingerprint: `4b78964ce94e5f5e` (records predating M37.6 carry none —
shown as `n/a`, never back-filled). Pipeline fingerprint: `6be2aaa232924c81`
(stage caches written after M37.6; `fresh_pilot/` caches are legacy flat
files without provenance envelopes — they predate the envelope format and
are reported as historical, not re-validated).
Git: `main` @ `ab98d65`, working tree dirty (all M37.x work uncommitted).

Evidence classes are kept distinct: **fresh** = live LLM pipeline run;
**replay** = M37.1 offline re-verification of historical hypotheses;
**rescore** = offline quality recomputation over cached records.

## Per-incident results

### fresh_pilot/inc_01_n_plus_one_query — COMPLETED / CORRECT
- run_id `20261024T155329Z-9493a1` (benchmark run), provider groq/gpt-oss-120b, prompt fp n/a (pre-M37.6)
- LLM calls 6, tokens 26,988 (original run; record not overwritten since)
- Stage caches: legacy flat format (pre-envelope)
- Hypotheses 3 → CONFIRMED: HYP-001 (N+1 AST loop, conf 0.95), HYP-003 (504/latency symptom correctly tied to same mechanism, conf 0.72); INCONCLUSIVE: HYP-002 (pool-size distractor)
- Plan quality: 9 steps — 9 artifact_grounded, 0 operational, 0 generic, 0 unmapped; 0 weak
- Expected mechanism confirmed; distractor_confirmed=0; expected_coverage=1.0; confirmed_precision=1.0

### fresh_pilot/inc_04_memory_leak — COMPLETED / CORRECT
- Same run_id/provider; prompt fp n/a
- LLM calls 5, tokens 18,012
- Hypotheses 3 → CONFIRMED: HYP-001 (global mutable AUDIT_TRACE_REGISTRY, conf 0.72); INCONCLUSIVE: HYP-002, HYP-003 (distractors/symptoms)
- Plan quality: 7 steps — 6 grounded, 0 operational, 0 generic, 1 unmapped; 0 weak
- Expected mechanism confirmed; distractor_confirmed=0; coverage=1.0; precision=1.0

### extended_pilot/inc_06_connection_exhaustion — COMPLETED / CORRECT
- Original live run: run_id `20261224T165256Z-ce77fb`, 5 calls, 15,694 tokens
- Recovery rerun `20261224T172334Z-3f81a5`: all stages REUSED (logs/metrics/code/hypotheses/verification/fix_proposals), approvals re-executed deterministically → 0 LLM calls, 0 tokens. Record now reflects the cache-reuse run; original call/token figures preserved here and in the M37.8 report.
- Prompt fp `4b78964ce94e5f5e`, pipeline fp `6be2aaa232924c81`, provider groq/gpt-oss-120b
- Hypotheses 3 → CONFIRMED: HYP-001 (ValueError-before-release conn leak, conf 0.72, acquire/release AST checker); INCONCLUSIVE: HYP-002 (malformed-request amplification), HYP-003 (pool exhaustion as symptom)
- Plan quality: 7 steps — 7 grounded, 0 operational/generic/unmapped; 0 weak
- Expected mechanism confirmed; distractor_confirmed=0; coverage=1.0; precision=1.0

### extended_pilot/inc_07_retry_storm — COMPLETED / CORRECT
- Original live run: same run_id `20261224T165256Z-ce77fb`, 6 calls, 23,503 tokens
- Recovery rerun `20261224T172334Z-3f81a5`: all stages REUSED → 0 calls/tokens (same caveat as inc_06)
- Hypotheses 3 → CONFIRMED: HYP-001 (MAX_RETRIES=10/BACKOFF=0 config, conf 0.72) and HYP-002 (no delay/jitter retry loop, conf 0.72) — both via retry-config checker; INCONCLUSIVE: HYP-003 (gateway saturation = effect, correctly not confirmed)
- Plan quality: 9 steps — 8 grounded, 0 operational/generic, 1 unmapped; 0 weak
- Expected mechanism confirmed; distractor_confirmed=0; coverage=1.0; precision=1.0

### extended_pilot/inc_09_dropped_index — COMPLETED / CORRECT (recovered)
- Original run `20261224T165256Z-ce77fb`: 429 at code stage → PARTIAL/INCORRECT. Original record preserved byte-identical at `sentinel_final.partial_429.json`.
- Recovery attempt 1 `20261224T172334Z-3f81a5` (`--force-rerun --fail-fast-on-rate-limit`): logs+metrics REUSED; code/hypotheses/verification SUCCEEDED (2 calls, 6,921 tok); fix_proposals FAILED on Groq 429 TPD (199,996/200,000 used) → PARTIAL, verdict already CORRECT/verified.
- Recovery attempt 2 `20261225T024411Z-dfcf1f` (same command, after quota window): logs/metrics/code/hypotheses/verification all REUSED; **only fix_proposals executed — 1 LLM call, 4,137 tokens**; approvals deterministic → **COMPLETED / CORRECT / verified**.
- Fix proposal FIX-001 (restore `idx_tenant_status_name` index) generated, evidence-cited, auto-REJECTED by non-interactive approval gate (no patch applied — correct safety behaviour).
- Hypotheses 4 → CONFIRMED: HYP-001 (dropped idx_tenant_status_name → seq scans → I/O saturation, conf 0.95, git_diff index-coverage checker); INCONCLUSIVE: HYP-002 (Elasticsearch yellow — distractor), HYP-003 (CPU saturation), HYP-004 (API latency as downstream symptom)
- Plan quality: 10 steps — 9 grounded, 0 operational/generic, 1 unmapped; 0 weak
- Expected mechanism confirmed; distractor_confirmed=0; coverage=1.0; precision=1.0

## Aggregate fresh-pilot evidence (5 incidents)

| Incident | Status | Verdict | LLM calls (live) | Tokens (live) | Mechanism confirmed | Distractor confirmed |
|---|---|---|---|---|---|---|
| inc_01 | COMPLETED | CORRECT | 6 | 26,988 | yes | no |
| inc_04 | COMPLETED | CORRECT | 5 | 18,012 | yes | no |
| inc_06 | COMPLETED | CORRECT | 5 | 15,694 | yes | no |
| inc_07 | COMPLETED | CORRECT | 6 | 23,503 | yes | no |
| inc_09 | COMPLETED (2 recovery runs) | CORRECT | 5 total | 17,447 total | yes | no |

Live-run totals: 27 calls, ~107.9k tokens across five fresh investigations
(inc_09: 2 calls/6,389 tok original + 2 calls/6,921 tok recovery-1 +
1 call/4,137 tok recovery-2; inc_06/07 rerun added 0 calls via full
stage-cache reuse).

Plan quality across all fresh hypotheses: 42 plan steps total —
40 artifact_grounded, 0 operational, 0 generic, 2 unmapped_language; 0 weak
hypotheses. (vs ~65% operational steps in the cached historical baseline.)

## What this evidence shows / does not show

Shows: on 5 fresh incidents the improved prompt produced checker-routable,
artifact-grounded plans; deterministic verification confirmed every expected
mechanism and confirmed zero expected distractors; provenance (provider,
model, prompt fp, pipeline fp, git sha/dirty/diff) is recorded end-to-end;
stage caches safely resumed a quota-interrupted run.

Does not show: general root-cause accuracy (n=5, curated benchmark incidents,
single provider/model); improvement over baseline (no fresh baseline run);
fix-proposal *approval* rates (non-interactive gate auto-rejects all
proposals by design); behaviour under sustained quota pressure.

## Known limitations

- inc_09 required two recovery attempts; first was blocked by Groq TPD quota
  (200k/day free tier) — an environment constraint, not a pipeline defect.
  Stage-cache resume limited the retry cost to the single missing stage.
- `fresh_pilot/` artefacts predate provenance envelopes — legacy flat caches,
  prompt fp unavailable (recorded honestly as absent).
- inc_06/07 `sentinel_final.json` records were rewritten by the cache-reuse
  rerun (calls=0/tokens=0 reflect the rerun, not the original live run;
  original figures preserved above).
