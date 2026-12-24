# Knowledge Retrieval Evaluation Datasets

Two dataset versions are supported by `eval/knowledge_eval.py`:

| Version | Contents | Location |
|---|---|---|
| `v1` | Original 13-doc / 10-query benchmark, defined in code in `tests/test_knowledge_retrieval_eval.py` | in-code constants |
| `v2` | Expanded ~58-doc / 36-query benchmark with graded relevance, distractors, conflicting docs, stale/deleted sources, cross-owner isolation and adversarial content | `corpus.json` + `qrels.json` (this directory) |

## Files

- `corpus.json` — documents. Each has `id`, `owner` (`user_a` or `user_b`),
  `source_type` (`doc`, `runbook`, `github_doc`), `uri`, `status`
  (`active`, `stale`, `deleted`), `content`, and optional `metadata`
  (GitHub provenance keys for `github_doc`).
- `qrels.json` — queries. Each has `id`, `text`, `qrels` mapping corpus URI
  to grade (`2` strong, `1` partial, `0` explicitly irrelevant), and
  `expected_empty` (true = no valid answer exists in the corpus).
- `dataset.py` — loader + validator (`eval.knowledge.dataset`). Enforces
  unique ids/URIs, valid owners/types/statuses/grades, qrels referencing
  only *active* `user_a` documents, `expected_empty` consistency, and no
  cross-owner relevance leakage.
- `results/` — JSON artifacts from real runs. Never overwritten; each run
  writes a new timestamped file. Artifacts report **both** chunk-level
  metrics (original semantics: every chunk occurrence counts) and
  source-level metrics (`*_src` arms: candidates deduplicated by
  `source_id`, highest-ranked chunk kept) so multi-chunk documents cannot
  inflate top-k scores.
- `../knowledge_experiments.py` — controlled-experiment harness (score
  distributions, keyword AND/OR comparison, RRF parameter sweep, threshold
  calibration). Writes `results/experiments_<dataset>_<ts>_<id>.json`.
- `../retrieval_metrics.py` — shared metric + dedup implementation used by
  the runner, the offline suite and the experiments harness.
- Regression gate: `tests/test_retrieval_regression_gate.py` runs the v2
  dataset through the offline pipeline and asserts hard safety invariants
  (owner isolation, stale/deleted exclusion, expected-empty honesty,
  determinism) plus directional quality floors (~25-30% below observed —
  tripwires, not certified quality).

## Relevance semantics

- All queries evaluate under owner `user_a`; `user_b` documents exist only
  to prove owner isolation (they must never appear in `user_a` results).
- Grades are graded relevance for nDCG: 2 strong, 1 partial. Grade `0`
  entries document deliberately misleading/similar documents.
- `expected_empty=true` queries have no positively-judged document. The
  semantic arm has no relevance threshold by design and may still return
  candidates — the benchmark measures that behaviour; it does not assert
  zero hits.
- Stale/deleted sources are ingested then flipped to their status, matching
  production retrieval filtering (only `active` sources are searched).

## Review status

`review_status: pending-human-review` — the v2 judgements are synthetic
(best-effort by the dataset author), **not** human-reviewed. Do not cite
v2 metrics as reviewed ground truth until a human audit signs off.

## Running

```bash
# v1 (original baseline workflow)
SENTINEL_DATABASE_URL=postgresql://... python -m eval.knowledge_eval --dataset v1

# v2 (expanded benchmark)
SENTINEL_DATABASE_URL=postgresql://... python -m eval.knowledge_eval --dataset v2
```

Both require the real FastEmbed model (cached or `--allow-download`) and a
reachable PostgreSQL with pgvector. Results are written to
`results/fastembed_baseline_<timestamp>_<id>.json`.
