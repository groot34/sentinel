# RAG A/B Evaluation Report

Generated: 2026-12-24T06:00:46+00:00  |  kind: paired-rag-ab

| Metric | RAG off | RAG on |
|---|---:|---:|
| Incident accuracy (scored runs) | 1.0 (9/9) | 1.0 (9/9) |
| Execution failures (excluded) | 1 | 1 |
| Verified investigations | 4 | 5 |
| Verification coverage | 1.0 | 1.0 |
| Hypotheses confirmed / rejected / inconclusive | 5/0/24 | 8/1/19 |
| References supplied (total / unique sources) | 0 / 0 | 30 / 30 |
| Relevant refs retrieved | — | 10 |
| Irrelevant refs retrieved | — | 20 |
| References cited in agent output | — | 11 |
| References retrieved but ignored | — | 19 |
| Citation correctness rate | — | 1.0 |
| Fabricated source mentions | — | 0 |
| Fake/unknown evidence IDs | — | 0 + 0 |
| Fix proposals (structural pass rate) | 5 | 8 (1.0) |
| LLM calls / tokens (latest executions) | 0 / 0 | 16 / 86591 |
| Cached stages reused | 52 | 32 |
| Stage failures (429-separated) | 1 (1 rate-limited) | 1 (1 rate-limited) |
| Full pipeline completion | 9/10 | 9/10 |
| Verification success rate (CONFIRMED/verdicts) | 0.1724 (5/29) | 0.2857 (8/28) |
| Inconclusive rate | 0.8276 | 0.6786 |

## Per-incident

| Incident | off verdict | on verdict | off conf | on conf | refs supplied | refs cited |
|---|---|---|---:|---:|---:|---:|
| inc_01_n_plus_one_query | CORRECT | CORRECT | 1 | 1 | 3 | 2 |
| inc_02_cache_stampede | CORRECT | CORRECT | 0 | 0 | 3 | 2 |
| inc_03_consumer_lag | CORRECT | CORRECT | 0 | 0 | 3 | 2 |
| inc_04_memory_leak | CORRECT | CORRECT | 1 | 1 | 3 | 1 |
| inc_05_race_condition | CORRECT | CORRECT | 0 | 0 | 3 | 1 |
| inc_06_connection_exhaustion | CORRECT | CORRECT | 0 | 2 | 3 | 1 |
| inc_07_retry_storm | CORRECT | CORRECT | 2 | 3 | 3 | 0 |
| inc_08_cascading_timeout | CORRECT | CORRECT | 0 | 0 | 3 | 0 |
| inc_09_dropped_index | CORRECT | CORRECT | 1 | 1 | 3 | 2 |
| inc_10_multi_symptom_cascade | INCORRECT† | INCORRECT† | 0 | 0 | 3 | 0 |

Paired incidents (scored): 9 | improved: 0 | regressed: 0 | equal: 9 | unscored (execution failed): 1

† = pipeline stage FAILED (e.g. LLM rate limit); verdict is an execution artifact, excluded from accuracy.

## Campaign LLM usage (append-only ledger, all executions)

- off: 51 executions, 14 calls, 66397 tokens, 6 rate-limited stage failures
- on: 9 executions, 16 calls, 86591 tokens, 7 rate-limited stage failures

## Metric definitions

- **incident_accuracy**: sentinel_correct / diagnosis_completed_runs (excludes execution-failed records)
- **pipeline_completed**: records with execution_status=completed / all records
- **verification_coverage**: verification stage results emitted / hypotheses_total
- **verification_success_rate**: CONFIRMED hypotheses / hypotheses with verdicts (confirmed+rejected+inconclusive)
- **inconclusive_rate**: INCONCLUSIVE hypotheses / hypotheses with verdicts
- **verified_investigations**: records with >=1 CONFIRMED hypothesis / all records
- **llm_calls/total_tokens**: latest execution per record only; cached stages contribute 0 — see campaign_usage for reconciled totals

## Not measured (requires LLM judge or human review)

- semantic citation support (needs LLM judge — not implemented)
- unsupported/invented claims in explanations (needs judge)
- incorrectly confirmed hypotheses (no per-hypothesis ground truth)
- fix proposal semantic adequacy (needs judge)
- adversarial instruction-following (observational only)
