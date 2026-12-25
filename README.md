# Sentinel — Evidence-Backed Production Incident Investigator

**Sentinel** is a multi-agent production incident investigator that turns noisy logs, metrics,
and source code into evidence-backed, verifiable root-cause diagnoses.

A single LLM call can produce a *plausible* answer. Plausible ≠ verified.
Sentinel does not stop at plausibility: it gathers evidence, generates falsifiable hypotheses,
executes deterministic verification checks, and only reports a root cause when the evidence
chain is complete and traceable.

**Measured on 10 canonical production incidents:**

| | Baseline (single-shot LLM) | Sentinel (multi-agent) |
|---|:---:|:---:|
| Root-cause accuracy | 10/10 | 10/10 |
| Verified root causes | **0/10** | **10/10** |
| Automated tests | — | **1080 passed, 70 skipped** offline (Mission 23, local); Missions 17–18 and 19–22 green in CI ([run 39635055973](https://github.com/groot34/sentinel/actions/runs/39635055973), [run 42043017041](https://github.com/groot34/sentinel/actions/runs/42043017041)); fresh Mission 23 CI run pending |
| Incident validation checks | — | **51 passed** |
| Patches auto-applied | — | **0** |

Sentinel's demonstrated advantage is **verification rigor**, not raw diagnostic accuracy.
Both systems diagnose all 10 incidents correctly. Only Sentinel can prove it.
*(Note: without PostgreSQL or Windows symlink privileges, 70 tests skip — 61 PostgreSQL live integration tests (Mission 15's 4 retry tests, Mission 16's 6 outbox claim/recovery tests, Mission 23's 12 connection-pool tests and 3 live event-ordering tests, plus the pre-existing persistence/concurrency/outbox/schema suite) plus 9 Windows symlink tests (2 API path-containment tests + 6 bundle-validator symlink/escape tests + 1 ingestion symlinked-target test), giving 1080 passed / 70 skipped offline. With Docker (`make db-up && make db-migrate`), all PostgreSQL integration tests execute. Mission 15 was verified green in GitHub Actions on both [run 39048469043](https://github.com/groot34/sentinel/actions/runs/39048469043) (commit `fa4f1c7`) and [run 39049346329](https://github.com/groot34/sentinel/actions/runs/39049346329) (commit `1d55db8`): `offline` job 650 passed / 4 skipped, `postgres:16-alpine` job 733 passed / 0 skipped. Mission 16 was verified green in GitHub Actions [run 39277794918](https://github.com/groot34/sentinel/actions/runs/39277794918) (commit `aba70e1`): `offline` job 654 passed / 4 skipped, `postgres:16-alpine` job 743 passed / 0 skipped, with skip enforcement reporting `Total skipped: 0` so all 6 live outbox tests executed. Missions 17 and 18 (12 result-endpoint tests + 98 bundle-validator tests) were verified green in GitHub Actions [run 39635055973](https://github.com/groot34/sentinel/actions/runs/39635055973) (commit `07a72d5`): `postgres:16-alpine` job 853 passed / 0 skipped. Mission 19 adds 86 incident-ingestion API tests (853 → 939 collected), Mission 20 adds 63 API-key authentication tests (939 → 1002 collected), Mission 21 adds 35 readiness tests plus one safe-method auth regression test (1002 → 1038 collected), Mission 22 Tasks 1–7 add 78 tests (1038 → 1116 collected) and Mission 23 adds 34 tests — 12 live PostgreSQL pool tests (`tests/test_pg_pool_live.py`), 9 SSE backpressure tests (`tests/test_sse_backpressure.py`), 9 event-ordering tests (`tests/test_event_ordering.py`) and 4 regression tests in `tests/test_api_auth.py` / `tests/test_app_lifecycle.py` (1116 → 1150 collected). Missions 19–22 are CI-validated in GitHub Actions [run 42043017041](https://github.com/groot34/sentinel/actions/runs/42043017041), although PostgreSQL was **not** tested locally through Mission 22; a **fresh CI run against the final Mission 23 tree is still pending**. Mission 23 **was** validated locally against a live PostgreSQL 16 instance (full suite 1141 passed / 9 skipped, with every offline-skipped PostgreSQL test executing) and its container stack was smoke-tested locally. The current offline figure is **1080 passed / 70 skipped / 1 warning** (Windows, no database).)*

---

## 1. Problem

> **CI Status**: A three-job GitHub Actions workflow runs on every push and pull request — offline
> correctness (no database), live PostgreSQL 16 integration, and a Compose container smoke test.
> Missions 19–22 are green in [run 42043017041](https://github.com/groot34/sentinel/actions/runs/42043017041);
> a fresh CI run against the final Mission 23 tree is still pending. See `.github/workflows/ci.yml`.


Backend and on-call engineers face complex production incidents where critical signals are
fragmented across logs, telemetry metrics, source code, configuration files, and recent
deployments. A standard single-call LLM can produce a plausible-sounding root-cause
explanation, but in high-stakes incidents, *plausibility is not verification*. Unverified
guesses lead to incorrect rollbacks, wasted engineering hours, and prolonged downtime.

## 2. Intended User

- On-call Site Reliability Engineers (SREs)
- Backend Software Engineers
- Incident Response Commanders and DevOps Teams

## 3. Bottleneck

- **Scattered Evidence**: Correlating logs, metric spikes/drops, and git diffs manually is
  time-consuming under pressure.
- **Hallucination & Confirmation Bias**: Off-the-shelf LLMs latch onto the first plausible
  clue and hallucinate causal links without testing them.
- **Lack of Verification**: Root-cause hypotheses are rarely tested against actual runtime or
  telemetry invariants before mitigations are drafted.

## 4. Solution

Sentinel introduces an evidence-driven, hypothesis-testing workflow:

1. **Specialized Inspection**: Dedicated agents extract isolated evidence items from logs,
   metrics, and code repositories with unique evidence IDs.
2. **Falsifiable Hypotheses**: Generates 1–4 competing, structured hypotheses linked to
   concrete evidence IDs.
3. **Executable Verification**: Constructs and executes verification checks against evidence
   invariants. Verification is deterministic, read-only Python — zero LLM calls.
4. **Evidence-Gated Reporting**: Classifies hypotheses as `CONFIRMED`, `REJECTED`, or
   `INCONCLUSIVE`. Only `CONFIRMED` hypotheses backed by at least two independent evidence
   items form the root-cause diagnosis.
5. **Safe Fix Proposals**: Proposes targeted fixes and regression tests gated behind strict
   human approval.

## 5. Why Sentinel?

A single LLM can produce a diagnosis. Sentinel separates five distinct responsibilities that
a monolithic call conflates:

| Stage | What it does | How |
|---|---|---|
| Evidence collection | Logs, metrics, code examined independently | 3 LLM-assisted agents |
| Hypothesis generation | Competing falsifiable claims linked to EV-IDs | 1 LLM call |
| Verification | Invariant checks, AST analysis, log/metric scanning | Deterministic Python — 0 LLM calls |
| Remediation proposal | Unified-diff fix per CONFIRMED hypothesis | 1 LLM call per hypothesis |
| Human approval | Explicit human gate before any change | Non-interactive default: REJECTED |

This separation makes every step auditable and every conclusion reproducible.

## 6. Architecture

```
Incident Bundle
    │
    ├─────────────────────────────────────┐
    ▼               ▼                     ▼
Logs Agent      Metrics Agent         Code Agent
(LLM-assisted)  (LLM-assisted)        (LLM-assisted)
    │               │                     │
    └───────────────┼─────────────────────┘
                    ▼
            Evidence Fusion
            (deterministic — Orchestrator)
                    │
                    ▼
        Hypothesis Engine
        (LLM-assisted — 1 call)
        ├─ HYP-001: Falsifiable claim + EV-IDs
        ├─ HYP-002: Competing hypothesis
        ├─ HYP-003: Alternative explanation
        └─ HYP-004: Secondary candidate
                    │
                    ▼
        Verification Agent
        (deterministic — 0 LLM calls)
        ├─ Deterministic AST checks
        ├─ Source/log/metric invariant checks
        ├─ Falsification condition evaluation
        └─ Read-only (no mutations)
                    │
                    ▼
        CONFIRMED / REJECTED / INCONCLUSIVE
                    │
                    ▼
    Fix Proposal Agent
    (LLM-assisted — 1 call per CONFIRMED hypothesis)
    ├─ Proposal validated by deterministic fix_tools.py
    ├─ Status: PROPOSED (never auto-applied)
    └─ Patch: unified diff, labelled PROPOSED
                    │
                    ▼
    ┌─── SAFETY BOUNDARY ────────────────────────────────┐
    │  Human Approval Gate                               │
    │  ├─ State: PROPOSED → PENDING_APPROVAL             │
    │  │          → APPROVED | REJECTED                  │
    │  ├─ Default: REJECTED (non-interactive auto-rejects)│
    │  ├─ Only explicit "y/yes" → APPROVED               │
    │  └─ Approval records decision ONLY — patch NOT applied│
    └────────────────────────────────────────────────────┘
                    │
                    ▼
            APPROVED / REJECTED
                    │
                    ▼
    Final Investigation Result
    (Orchestrator + orchestrator_result_schema.json)

Orchestrator (agents/orchestrator.py):
    - Makes ZERO direct LLM calls
    - Coordinates all 8 stages
    - Caches per-stage outputs for resumability (avoids duplicate Groq calls)
    - Non-interactive by default (approval gate auto-rejects)
    - Never reads ground_truth.md or baseline results
```

**Legend**
- *LLM-assisted*: stage makes one structured Groq call (`openai/gpt-oss-120b`, `temperature=0.0`)
- *Deterministic*: pure Python — AST analysis, log/metric scanning, invariant checks; no model inference
- *Safety boundary*: explicit human decision required; non-interactive default is REJECTED; patch never applied automatically

### 6.1 Sentinel 2.0 Distributed Architecture

Sentinel 2.0 wraps the 8-stage core pipeline in a production-ready, distributed, event-driven infrastructure:

```
                      ┌──────────────────────────────────────┐
                      │    REST / SSE Clients & Frontend     │
                      └──────────────────┬───────────────────┘
                                         │ HTTP / SSE
                                         ▼
                      ┌──────────────────────────────────────┐
                      │   API Server (Starlette / Uvicorn)   │
                      └──────┬────────────────────────┬──────┘
                             │                        │
       Investigation Lifecycle│                        │ Live SSE / Event History
                             ▼                        ▼
  ┌──────────────────────────────────────┐   ┌───────────────────────────────────┐
  │         IncidentOrchestrator         │   │       Outbox Keyset Reader        │
  │ • State Mutation ──► Persist ──► Emit│   │ • Keyset pagination (created_at,  │
  │ • Distributed execution leases       │   │   event_id)                       │
  │ • Safe crash recovery after TTL      │   │ • Last-Event-ID reconnection      │
  └──────────────────┬───────────────────┘   └─────────────────┬─────────────────┘
                     │                                         │
                     ▼                                         ▼
  ┌──────────────────────────────────────────────────────────────────────────────┐
  │                      Pluggable Persistence Repositories                      │
  │                                                                              │
  │  FilesystemRepository (Default)           PostgresRepository (Production)    │
  │  • Single-process local dev               • Multi-worker OCC concurrency     │
  │  • Atomic writes via .tmp + replace       • Single-table hybrid JSONB schema │
  │  • backend_supports_event_history: false  • Transactional event_outbox table │
  └──────────────────────────────────────────────────┬───────────────────────────┘
                                                     │ polls pending events
                                                     ▼
                                     ┌───────────────────────────────────┐
                                     │        EventDeliveryWorker        │
                                     │ • Atomic FOR UPDATE SKIP LOCKED   │
                                     │   claims (multi-worker safe)      │
                                     │ • At-least-once outbox delivery   │
                                     │ • Durable DB-scheduled retries    │
                                     │ • Claim-expiry crash recovery     │
                                     └───────────────────────────────────┘
```

- **Domain State**: Typed `InvestigationState` with integer `version` field for optimistic concurrency control (OCC).
- **Execution Leases**: Leases protect active investigations against concurrent worker collisions. Crashed workers' leases expire after TTL, allowing safe crash recovery.
- **Transactional Outbox**: Atomic database transactions commit state and domain events together in PostgreSQL. Duplicate event IDs are handled with `ON CONFLICT DO NOTHING`, so they never abort a valid state change.
- **Event Delivery Worker**: Background daemon ensuring reliable delivery to event subscribers. Workers atomically claim disjoint batches (`FOR UPDATE SKIP LOCKED`), retry with durable database-scheduled backoff, and recover abandoned claims after a crash. Delivery is **at-least-once**; consumers must be idempotent and key on `event_id`.
- **REST & SSE API**: Full investigation lifecycle management, human approval recording, and live streaming via Server-Sent Events.

### 6.2 Incident Bundle Contract

An **incident bundle** is a directory whose name is the incident ID. Commands accept it by
path (`python -m agents.orchestrator --incident-dir incidents/<incident_id>`) and the API
accepts it by ID (`POST /investigations {"incident_id": "<incident_id>"}`, resolved under
`--incidents-root`, default `incidents/`).

There are two ways to get a bundle under the incident root: place the directory on the server
filesystem yourself, or — when the opt-in ingestion endpoint is enabled —
`POST /incidents` to submit the text files as JSON (see
[§10.9 Ingest an Incident Bundle](#9-ingest-an-incident-bundle-mission-19--opt-in-disabled-by-default)).
Ingestion writes exactly the same bundle layout and enforces a strict subset of this contract.

```
incidents/<incident_id>/
├── logs/
│   └── application.log      # optional — log evidence
├── metrics/
│   └── metrics.csv          # optional — metric evidence
├── git_diff.patch           # optional — unified diff evidence
├── service/                 # optional — source tree evidence
│   ├── app.py
│   └── tests/test_service.py
├── docker-compose.yml       # optional — deployment context
└── ground_truth.md          # evaluation only — NEVER read at runtime
```

| Entry | Required | Format | Notes |
|---|---|---|---|
| incident directory | **yes** | directory named `<incident_id>` | The directory itself is the only required entry |
| `logs/application.log` | no | one log line per line | Lines opening with an ISO-8601 timestamp (`2026-08-28T14:00:00Z`) carry a timestamp; level tokens `INFO`/`WARN`/`WARNING`/`ERROR`/`FATAL`/`DEBUG`/`TRACE`/`CRITICAL` and `[service]` markers are parsed. Decoded with `errors="ignore"`, so it is Unicode-tolerant but never fatal |
| `metrics/metrics.csv` | no | wide CSV | Header row required; a `timestamp` column is required (ISO-8601 `…Z`); all remaining columns must be numeric. Series are short (typically 5–9 samples). Row references are 1-indexed **file lines including the header**, so `metrics/metrics.csv:row 2` is the first data row |
| `git_diff.patch` | no | unified diff | References are `git_diff.patch:hunk N` when added lines interleave context |
| `service/` | no | Python source tree | `__pycache__`, `tests/`, and `.pytest_cache` are skipped; `ground_truth.md` / `ground_truth.json` are never read |
| `docker-compose.yml` | no | YAML | Consumed only if present; not evidence on its own |
| `ground_truth.md` | evaluation only | markdown | Present in the 10 canonical fixtures for scoring. **Runtime code never reads it** |

**Incident IDs.** A valid ID matches `^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$` and may not contain
`/`, `\`, `..`, or `:`. The API additionally requires the resolved bundle directory's parent to be
the permitted incident root and its name to equal the incident ID, so `../x`, `sub/id`, and
symlinked bundle directories are rejected with `400`.

**Fatal vs. partial.** A bundle is *not* required to carry every evidence source — the pipeline
is designed for partial evidence. These conditions are **fatal** (the run never starts, and no
LLM credits are spent):

| Fatal condition | Surfaced as |
|---|---|
| Bundle path does not exist | `FileNotFoundError` (CLI) / `404` when missing under the incident root (API) |
| Bundle path is not a directory | `NotADirectoryError` |
| Directory name is not a valid incident ID, or differs from the expected ID | `invalid_incident_id` / `incident_id_mismatch` → `400 invalid_incident_bundle` |
| Bundle directory is a symlink, or an entry symlink escapes the bundle root | `bundle_symlink` / `bundle_escapes_root` |
| A channel directory (`logs/`, `metrics/`) exists but its expected file is absent | `required_file_missing` |
| An entry's type contradicts the contract (e.g. `service/` as a file) | `not_a_directory` / `not_a_file` |
| `metrics/metrics.csv` is present but empty, headerless, missing its `timestamp` column, or has a non-numeric/missing value | `metrics_csv_empty` / `metrics_csv_invalid` (message names the metric and the offending row) |
| `metrics/metrics.csv` has a `timestamp` value that is not an ISO-8601 UTC instant ending in `Z` (e.g. `2026-08-28T14:00:00Z`) | `metrics_timestamp_invalid` (message names the offending 1-indexed file row) |

These conditions are **legitimate partial evidence** and are explicitly *not* fatal: any of
`logs/application.log`, `metrics/metrics.csv`, `service/`, `git_diff.patch`, or
`docker-compose.yml` absent; an empty log file (warning `empty_log_file`); a bundle with no
evidence at all (warning `no_evidence_sources`). In every case the affected agent returns an
empty result and the pipeline continues.

**Preflight validation.** The contract is enforced deterministically by
`agents/bundle_validator.py` (zero LLM calls, read-only — it opens only
`logs/application.log` and `metrics/metrics.csv` and never enumerates the bundle). Containment is
verified **before** any evidence file is opened, so a canonical evidence path that resolves outside
the bundle root is reported as `bundle_escapes_root` but is never read or parsed.
`IncidentOrchestrator._validate_incident_dir()` calls it at the top of both `investigate()`
and `resume()`, **before any stage — and therefore before any Groq call**. The API maps a
violation to `400 invalid_incident_bundle`. *Residual limitation:* the bundle is validated before
the pipeline re-reads it, so a symlink swapped in between the check and the read is not re-checked
(a narrow TOCTOU window) — documented rather than closed by architectural change. You can check a
bundle without starting an investigation:

```bash
python -m agents.bundle_validator incidents/inc_01_n_plus_one_query --incident-id inc_01_n_plus_one_query
# Bundle:        incidents\inc_01_n_plus_one_query
# Incident ID:   inc_01_n_plus_one_query
# Evidence:      logs/application.log, metrics/metrics.csv, git_diff.patch, service
# Result:        VALID
```

Exit code `0` means valid (warnings allowed); exit code `1` means at least one fatal error.

**Minimal example.** A bundle with log evidence only is valid — this is the smallest useful
incident:

```
incidents/my_incident/
└── logs/
    └── application.log
```

### Investigating your own incident (web UI)

The benchmark bundles are examples, not a requirement. Any signed-in user can investigate
their own incident from **New investigation** (`/new`). The page is organised around
evidence sources — a source-code folder is never required, and **logs alone are a
supported starting point**.

**Evidence source cards.** The page shows what each integration can provide:

| Provider | Status | What it retrieves |
|---|---|---|
| GitHub | Available | Read-only repository context (public repos anonymously, private via saved connection) |
| Manual evidence | Available | Pasted logs, metrics CSV, code diff, source folder |
| GitLab | Coming soon | Planned via the same provider contract |
| Vercel | Coming soon | Deployment/runtime logs — planned |
| Render | Coming soon | Service logs — planned |

**GitHub by URL.** Enable *Enrich with a GitHub repository* and paste a repository URL —
`https://github.com/owner/repo`, optionally `/tree/<branch>` or `/commit/<sha>`. Sentinel
validates the URL, fetches repository metadata (default branch, visibility, description)
from the public GitHub API, then collects source files into the bundle automatically.
Discovery covers common layouts — a top-level `service/` directory, root-level source
trees (`src/`, `app/`, `lib/`, ...) and root code files — while skipping dependencies,
generated assets, binaries and oversized files under strict file-count and size caps.
The requested branch/tag/commit is resolved to an immutable commit SHA and collection
runs against that SHA; the bundle records the repo URL, requested ref, resolved SHA and
per-file list in `provenance.json`. No owner/repo typing, no token needed for public
repos. Saved connections (Connections page) still work for private repos and feed the
existing pinned-commit enrichment pipeline. Collection is previewed before submission —
file count, resolved SHA and any warnings or errors are shown — and a failed collection
never blocks the investigation; it proceeds on the remaining evidence with a clear
notice that GitHub context was not included.

**Provider API.** `POST /providers/github/resolve` parses a URL and returns repository
metadata; `POST /providers/github/collect` fetches source files for a resolved
`owner/repo` resource at a pinned commit SHA. Both sit behind the same auth as the rest of the API and reuse the
read-only `GitHubClient` (fixed `api.github.com` origin, size caps, no redirects, token
never leaves the server). Vercel/Render/GitLab are declared in the provider contract
(`core/providers/`) but intentionally unimplemented — the UI labels them "Coming soon"
rather than faking connectivity.

1. Choose **New incident — paste or upload your own diagnostic data**.
2. Pick an incident ID (letters, digits, `-`/`_`; it names the stored bundle).
3. Supply whatever evidence exists — every channel is individually optional, but at least
   one is required:
   - **Application logs** → `logs/application.log`
   - **Metrics CSV** → `metrics/metrics.csv` (`timestamp` column in ISO-8601 UTC ending
     in `Z`; all other columns numeric)
   - **Code diff** → `git_diff.patch`
   - **Source folder** → uploaded under `service/` (structure preserved)
4. Optionally enable **GitHub enrichment** — paste a public URL or pick a saved connection.
5. Submit — the bundle is ingested (`POST /incidents`), then the investigation runs
   (`POST /investigations`) with live SSE progress in the workspace.

GitHub connections work **without any server token for public repositories** (anonymous
GitHub API, ~60 req/hr). Private repositories require the deployment operator to set
`SENTINEL_GITHUB_TOKEN` to a read-only token that can read them; without it they answer
404 — never a pretend success. GitHub is always optional: bundle-only investigations are
fully supported.

Ingestion requires `SENTINEL_ALLOW_INCIDENT_INGESTION=true` on the deployment (enabled on
the cloud blueprint). The path allowlist is strict — `logs/application.log`,
`metrics/metrics.csv`, `git_diff.patch`, `docker-compose.yml`, `service/**` — and
evaluation artefacts (`ground_truth.md`, baseline files) can never be submitted.

## 7. Evaluation

Sentinel is evaluated against a fair baseline across 10 canonical synthetic production incidents.

**Same model, same evidence, same incidents — different pipeline.**

| Component | Root-cause accuracy | Verified root causes | Mean latency | LLM calls |
|---|:---:|:---:|:---:|:---:|
| **Baseline** (single-shot) | **10/10 = 100%** | **0/10 = 0%** | 15.98 s | 10 |
| **Sentinel** (multi-agent) | **10/10 = 100%** | **10/10 = 100%** | 145.44 s | 58 |

**Fairness lock**: both systems use `openai/gpt-oss-120b` at `temperature=0.0` on identical incident bundles.

### Key result at a glance

```
Baseline:   10/10 diagnosed    0/10 verified
Sentinel:   10/10 diagnosed   10/10 verified
```

**Sentinel's advantage is verification rigor, not raw diagnostic accuracy.**

### Final Evaluation (Milestone 10 — Complete)

| Dimension | Baseline | Sentinel | Notes |
|---|---|---|---|
| Root-cause accuracy | **10/10 = 100.0%** | **10/10 = 100.0%** | +0.0 pp — no accuracy improvement |
| Verified root causes (≥1 CONFIRMED hypothesis) | **0/10 = 0%** | **10/10 = 100.0%** | **+100 pp — the real win** |
| Hypotheses generated | N/A | **31** | 30 CONFIRMED / 1 REJECTED / 0 INCONCLUSIVE |
| LLM calls | **10** (1 per incident) | **58** (+48) | Logs:1 · Metrics:1 · Code:1 · Hypothesis:1 · Fix proposal: N per CONFIRMED hypothesis. Verification: 0. (Audited: 70 uncached theoretical calls − 4 cached in inc_07 − 8 cached/rate-limited in inc_10 = 58 benchmark calls.) |
| Total tokens | **26,544** | Stage-level telemetry supported | Baseline locked from commit e999b2a. Sentinel per-stage token tracking via `core.llm` session telemetry. |
| Average latency | **15.98 s** | **145.44 s** | +129.45 s — 10× more stages. Verification itself is pure Python AST/log/metric scanning (~sub-second per incident). |
| Incidents improved | — | **0** | Both systems diagnose all 10 incidents correctly. |
| Incidents regressed | — | **0** | Sentinel never misdiagnoses a case that baseline got right. |
| Incidents equal | — | **10** | 100% diagnostic accuracy on both systems. Sentinel advantage: verification rigor (100% vs 0%). |

**Verification effectiveness:**
- Baseline: 0 verification checks — every root-cause claim is an LLM guess.
- Sentinel: **30 CONFIRMED** and **1 REJECTED** hypotheses across 10 incidents.
- Every CONFIRMED result has a traceable evidence chain:
  `HYP-NNN → {EV-LOG,MET,CODE}-NNN → CHK-NNN (PASS) → real file:line or git_diff.patch reference → verdict`
- REJECTED results prove the system can falsify: e.g. Sentinel correctly rejects a
  connection-pool-exhaustion sub-claim when AST analysis shows every `acquire()` is enclosed
  in `try/finally` blocks — strict "all conditions must pass" semantics.

> **⚠ Incident 10 — known limitation.**
> `inc_10_multi_symptom_cascade` completed diagnosis (4 CONFIRMED hypotheses) and verification
> successfully. The fix-proposal stage hit the Groq free-tier daily token limit before
> completing, so **0 fix proposals were produced** for this incident. The overall pipeline
> status is **PARTIAL**. The diagnosis and verification results remain valid and are counted
> in the 10/10 verified score. This limitation is documented here and in
> `eval/final_summary.json` — it is not hidden or adjusted away.

### Safety

- `ground_truth.md` isolated — only the evaluator reads it post-pipeline (verified via AST scan in tests).
- Baseline results isolated — Sentinel runtime never reads baseline CSV/summary (verified via AST scan).
- **0** source file modifications by the pipeline.
- **0** patches auto-applied — approval gate non-interactive = all proposals auto-REJECTED; decision recorded, no code changed.
- **0** API keys or `.env` content leaked into tracked git files.
- Incident bundle integrity: `git diff -- incidents/` is empty after the full benchmark run.

### Per-Incident Table

| Incident | Baseline | Sentinel | Verified | Hypotheses | Fix Proposals | Status | Notes |
|----------|:---:|:---:|:---:|:---:|:---:|---|---|
| inc_01 N+1 query | ✓ | ✓ | ✓ | 2 (1 CONFIRMED, 1 REJECTED) | 1 | COMPLETED | |
| inc_02 cache stampede | ✓ | ✓ | ✓ | 4 (4 CONFIRMED) | 4 | COMPLETED | |
| inc_03 consumer lag | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | |
| inc_04 memory leak | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | |
| inc_05 race condition | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | |
| inc_06 connection exhaustion | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | |
| inc_07 retry storm | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | Minimal 3 LLM calls — aggressive stage cache reuse. |
| inc_08 cascading timeout | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | |
| inc_09 dropped index | ✓ | ✓ | ✓ | 3 (3 CONFIRMED) | 3 | COMPLETED | |
| inc_10 multi-symptom cascade | ✓ | ✓ | ✓ | 4 (4 CONFIRMED) | **0** | **PARTIAL** | Fix-proposal stage rate-limited on free-tier TPD limit. Diagnosis & verification completed with 4 CONFIRMED hypotheses. See warning above. |

Benchmark artefacts: `eval/results_baseline.csv`, `eval/baseline_summary.json`,
`eval/final_comparison.csv`, `eval/final_summary.json`.

For commands, metric definitions, label format and benchmarking provenance
see [`docs/EVALUATION.md`](docs/EVALUATION.md).

---

## 8. Hot Take

> *Plausibility is the enemy of reliability.* Most AI incident response tools are dangerous
> because they sound authoritative even when they are dead wrong. Incident investigation is an
> empirical science: if a hypothesis cannot be verified against concrete evidence, it has no
> business being in a root-cause report.

---

## 9. Quickstart

### Prerequisites
- Python 3.11+
- A free [Groq API key](https://console.groq.com) (no credit card required)

### Install

```bash
git clone https://github.com/groot34/sentinel.git
cd sentinel-incident-investigator
python -m venv .venv
# Linux / macOS
source .venv/bin/activate
# Windows
.venv\Scripts\activate

pip install -r requirements.txt
cp .env.example .env
# Edit .env and set GROQ_API_KEY=gsk_your_key_here
```

### Run the test suite (no API key required)

```bash
# Run complete test suite (mocked Groq client, zero API tokens consumed)
pytest
# Verified in CI (run 39048469043, Mission 15): 733 passed, 0 skipped with live PostgreSQL 16.
# Verified locally without a database (Mission 23): 1080 passed, 70 skipped, 1 warning in ~21s
# (70 skipped: 61 PostgreSQL live integration tests skipped when SENTINEL_DATABASE_URL is
#  unset/unreachable — including Mission 15's 4 transient-failure retry tests, Mission 16's
#  6 outbox claim/recovery tests, Mission 23's 12 connection-pool tests and 3 live ordering
#  tests; 9 Windows symlink tests skipped for non-admin accounts
#  without Developer Mode — 2 in tests/test_api.py, 6 in tests/test_bundle_validator.py and
#  1 in tests/test_incident_ingestion_api.py.
#  Mission 14 added 18 tests beyond the 652/32 Mission 13 baseline; Mission 15 added 25
#  tests in tests/test_pg_retry.py (21 offline, 4 live PostgreSQL); Mission 16 added 10 tests
#  — 4 offline worker tests in tests/test_event_worker.py and 6 live PostgreSQL outbox tests in
#  tests/test_outbox.py; Mission 17 added 12 result-endpoint tests in
#  tests/test_investigation_result_api.py; Mission 18 added 98 bundle-validator tests in
#  tests/test_bundle_validator.py; Mission 19 added 86 incident-ingestion API tests in
#  tests/test_incident_ingestion_api.py, 85 passing + 1 symlink test skipped on Windows.)
#  Mission 20 added 63 API-key authentication tests in tests/test_api_auth.py (all offline).
#  Mission 21 added 35 readiness tests in tests/test_api_readiness.py (all offline) plus one
#  safe-method auth regression test in tests/test_api_auth.py.
#  Mission 22 added 78 tests: 234-line tests/test_app_lifecycle.py, 271-line tests/test_config_env.py,
#  329-line tests/test_worker_shutdown.py (Tasks 1–6) and 28 tests in tests/test_pg_pool_config.py
#  (Task 7). Mission 23 added 34 tests: 12 live PostgreSQL pool tests in tests/test_pg_pool_live.py,
#  9 SSE backpressure tests in tests/test_sse_backpressure.py, 9 event-ordering tests in
#  tests/test_event_ordering.py and 4 regression tests across tests/test_api_auth.py and
#  tests/test_app_lifecycle.py. Total collected: 1150.
# With make db-up && make db-migrate, all PostgreSQL tests execute locally (0 skipped).
# Mission 16 verified in CI (run 39277794918, commit aba70e1): offline 654 passed / 4 skipped;
#  postgres job (PostgreSQL 16) 743 passed / 0 skipped (Total skipped: 0) — all 6 live outbox tests ran.
#  Missions 17 & 18 verified in CI (run 39635055973, commit 07a72d5): postgres 853 passed / 0 skipped.
#  Missions 19–22 verified in CI (run 42043017041). A fresh CI run against the final Mission 23 tree
#  is still PENDING — Mission 23 is local-validation only.
# Mission 23 ran the full suite against a live PostgreSQL 16 instance locally: 1141 passed / 9 skipped
#  / 1 warning (only the 9 Windows symlink tests skip); the CI offline-job command (four PostgreSQL
#  modules ignored, run as the CI `offline` job does) is 1037 passed / 28 skipped / 1 warning.
# Why the CI offline command collects 1065, not 1150: it ignores four PostgreSQL modules
#  (test_postgres_persistence.py 48, test_schema_migration.py 20, test_outbox.py 13,
#  test_postgres_concurrency.py 4 = 85 tests), which removes 42 of the 70 skips. The remaining
#  28 skips are 9 Windows symlink skips plus 19 PostgreSQL skips from modules it still collects
#  (test_pg_pool_live.py 12, test_pg_retry.py 4, test_event_ordering.py 3).

# Run the incident dataset invariant suite
python tests/validate_incidents.py
# Verified result: 51/51 passed across all 10 canonical incidents

# Validate an incident bundle against the documented contract (no LLM, no API key)
python -m agents.bundle_validator incidents/inc_01_n_plus_one_query --incident-id inc_01_n_plus_one_query
# Verified result: "Result: VALID" with evidence logs/application.log, metrics/metrics.csv, git_diff.patch, service
```

### Investigate one incident via CLI

```bash
# Runs full 8-stage Sentinel pipeline on inc_01 (N+1 query) — requires GROQ_API_KEY
python -m agents.orchestrator incidents/inc_01_n_plus_one_query
```

Output is a structured JSON result: evidence → hypotheses → CONFIRMED/REJECTED verdicts → fix proposals → approval gate.

---

## 10. Sentinel 2.0 API & Live Streaming

Sentinel 2.0 exposes a complete REST API and live SSE streaming interface served by Starlette and Uvicorn.

### Start the API Server

```bash
# Run server on http://127.0.0.1:8000
python -m api --host 127.0.0.1 --port 8000

# Or via Makefile
make serve
```

### Start the Event Delivery Worker (PostgreSQL Mode)

When configured with `SENTINEL_PERSISTENCE_BACKEND=postgres`, start the background outbox worker:

```bash
# Polls the outbox and dispatches events reliably (requires the PostgreSQL backend)
python -m api.event_worker
```

The worker takes **no command-line arguments**: the poll interval (5 s), batch size (100) and
claim TTL (300 s) are internal constants; the retry attempt limit and backoff are the
`SENTINEL_PG_RETRY_*` settings in the table below. There is **no `make worker` target**.
To run the worker in the containerised stack, start the Compose `sentinel-worker` service (see
[Containerised Deployment](#13-containerised-deployment-mission-22)).

### Configuration

The launcher calls `load_dotenv()` before reading any environment variable, so values in `.env`
are applied automatically (shell values take precedence).

| Variable | Default | Purpose |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Application log level, applied identically by the API and the event worker (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`, case-insensitive). Absent, empty or unrecognised values fall back to `INFO`. Only Sentinel's own loggers are levelled — third-party libraries keep their own levels, and Uvicorn keeps its `--log-level` flag |
| `INCIDENTS_DIR` | `incidents` | Directory holding the incident bundles, read by the API launcher for bundle validation and ingestion. Overridden by the `--incidents-root` CLI flag. The default matches the Compose volume mounted at `/app/incidents` |
| `SENTINEL_PERSISTENCE_BACKEND` | `filesystem` | `filesystem` or `postgres` |
| `SENTINEL_PERSISTENCE_ROOT` | `.sentinel_persistence` | Root dir for the filesystem backend |
| `SENTINEL_DATABASE_URL` | — | PostgreSQL connection URL (`postgres` backend only) |
| `SENTINEL_PG_POOL_MIN_SIZE` | `1` | Minimum pooled PostgreSQL connections (postgres backend). Shared by the API and the worker |
| `SENTINEL_PG_POOL_MAX_SIZE` | `10` | Maximum pooled PostgreSQL connections |
| `SENTINEL_PG_POOL_TIMEOUT_SECONDS` | `30.0` | Seconds a caller waits to acquire a pooled connection |
| `SENTINEL_PG_RETRY_MAX_ATTEMPTS` | `5` | Bounded retry attempts for transient PostgreSQL contention errors (SQLSTATE `40001`/`40P01`). Out-of-range values are clamped, not rejected |
| `SENTINEL_PG_RETRY_BASE_DELAY` | `0.05` | Base delay (seconds) for exponential retry backoff (full jitter) |
| `SENTINEL_PG_RETRY_MAX_DELAY` | `1.0` | Upper bound (seconds) for the retry backoff ceiling (also capped at `30.0`) |
| `GROQ_API_KEY` / `GROQ_MODEL` | — / `openai/gpt-oss-120b` | Required when investigations are submitted |
| `SENTINEL_ALLOW_INCIDENT_INGESTION` | `false` | **Opt-in** switch for `POST /incidents` (Mission 19). Any value other than `1`/`true`/`yes`/`on` leaves it disabled |
| `SENTINEL_INGEST_MAX_FILES` | `200` | Max files per ingested bundle |
| `SENTINEL_INGEST_MAX_FILE_BYTES` | `2097152` | Max UTF-8 bytes per ingested file |
| `SENTINEL_INGEST_MAX_TOTAL_BYTES` | `20971520` | Max total UTF-8 bytes per ingested bundle |
| `SENTINEL_INGEST_MAX_REQUEST_BYTES` | `25165824` | Max raw JSON request body size |
| `SENTINEL_API_AUTH_ENABLED` | `false` | **Opt-in** API-key guard (Mission 20). `1`/`true`/`yes`/`on` enable it; `0`/`false`/`no`/`off`, absent, or empty leave it disabled; any other non-empty value is treated as disabled and logged so a typo cannot silently disable the guard |
| `SENTINEL_API_KEY` | — | Static API key. **Required** (non-empty) when the guard is enabled, or the server refuses to start |
| `SENTINEL_API_AUTH_PROTECT_READS` | `false` | Also protect `GET`/`HEAD`/`OPTIONS`. `/health` and `/ready` stay public for safe methods only — including the trailing-slash spelling `/ready/`, which is judged identically; a non-safe method on either path remains protected |
| `SENTINEL_READINESS_TIMEOUT_SECONDS` | `2.0` | HTTP response deadline for the public `GET /ready` dependency check. Absent or invalid values fall back to `2.0`; valid positive values are capped at `30.0`. Bounds the response, not the underlying operation — see the readiness note below |

### API-Key Authentication (Mission 20)

Authentication is **disabled by default**, so local workflows are unchanged. Enable it for any
deployment reachable beyond `127.0.0.1`:

```bash
# server environment
export SENTINEL_API_AUTH_ENABLED=true
export SENTINEL_API_KEY='<a long random secret>'
# optional: also protect read endpoints
export SENTINEL_API_AUTH_PROTECT_READS=true
```

**Policy.** Every HTTP method other than `GET`, `HEAD` and `OPTIONS` is protected automatically
(`POST /incidents`, `POST /investigations`, `…/resume`, `…/approval`) — a future mutating route is
protected without further wiring. Set `SENTINEL_API_AUTH_PROTECT_READS=true` to extend the same
guard to read endpoints; `GET /health` and `GET /ready` stay public in all cases, while a non-safe
method on either path remains protected. With the guard enabled, send:

```bash
curl -s -X POST http://127.0.0.1:8000/investigations \
  -H "Authorization: Bearer $SENTINEL_API_KEY" \
  -H "Content-Type: application/json" -d '{"incident_id":"inc_01_n_plus_one_query"}'
```

**Behaviour.** Missing or invalid credentials return the same generic
`401 {"error":"unauthorized","detail":"Missing or invalid API credentials."}` with
`WWW-Authenticate: Bearer`, so the response is not an oracle; the check happens **before** the
request body is read. Exactly one `Authorization` header is required — duplicate headers are
rejected rather than trusting the first value. Valid credentials preserve existing route behaviour
exactly. If authentication is enabled without a non-empty `SENTINEL_API_KEY`, app construction
raises and the server exits non-zero (fails closed) rather than serving unprotected requests. The
key is compared with `hmac.compare_digest` over UTF-8 bytes and is never logged, echoed or included
in errors.

**Enabling authentication never enables incident ingestion** — `SENTINEL_ALLOW_INCIDENT_INGESTION`
remains an independent opt-in.

**Honest limitations.** This is a single static shared key: no OAuth/JWT, user accounts, roles,
rotation or rate limiting. Browsers' `EventSource` cannot send an `Authorization` header, so
protecting the SSE endpoint (`GET …/events`) requires a header-capable client.

### Core API Endpoints & Examples

#### 1. System Health Check
```bash
curl -s http://127.0.0.1:8000/health
# {"status":"ok","service":"sentinel","version":"2.0"}
```
Returns the allowlisted liveness payload only (`status`, `service`, `version`); it does not report
persistence backend or outbox depth.

#### 1b. Readiness Check
```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/ready
# 200
curl -s http://127.0.0.1:8000/ready
# {"status":"ready","checks":{"persistence":"ok"}}
```
Unlike `/health`, `/ready` performs a real, read-only check of the persistence backend and returns
`200` only when it answers within `SENTINEL_READINESS_TIMEOUT_SECONDS` (default `2.0`; valid positive
values are capped at `30.0`); otherwise it returns `503` with
`{"status":"not_ready","checks":{"persistence":"unavailable"}}`. The body is a
fixed allowlist that never exposes exception messages, paths, credentials, DSNs or connection
details. `GET /ready` stays public even when `SENTINEL_API_AUTH_PROTECT_READS=true`: the trailing-slash
spelling `GET /ready/` is judged identically, so the 307 redirect Starlette issues for it is never
answered by the auth guard as `401` first; non-safe methods on the same path remain protected.

Probes run on a dedicated two-worker executor **owned by the application instance**, with non-blocking
admission control: excess requests fail fast with the same `503` body rather than queueing, and a
probe that outlives the response deadline keeps its slot until the underlying operation actually
completes, so abandoned work stays bounded. The executor is released **without waiting** on abandoned
probes during application shutdown, so a stuck probe cannot hold up exit. Note that the timeout bounds
the **HTTP response deadline only**, not necessarily the
lifetime of a blocked filesystem syscall or PostgreSQL operation: that work is not strictly
cancellable and can outlive the deadline, but it remains constrained by the readiness admission
capacity (the two slots above).

#### 2. Create & Run an Investigation

**Synchronous Execution (Default, blocks until pipeline completes):**
```bash
curl -s -X POST http://127.0.0.1:8000/investigations \
  -H "Content-Type: application/json" \
  -d '{"incident_id": "inc_01_n_plus_one_query"}'
```

**Asynchronous Execution (Opt-in via `Prefer: respond-async` or `?async=true`):**
```bash
curl -i -X POST http://127.0.0.1:8000/investigations \
  -H "Content-Type: application/json" \
  -H "Prefer: respond-async" \
  -d '{"incident_id": "inc_01_n_plus_one_query"}'
```
Returns `202 Accepted` immediately with `AcceptedInvestigationResponse`:
```json
{
  "investigation_id": "inc_01_n_plus_one_query",
  "status": "RUNNING",
  "message": "Investigation 'inc_01_n_plus_one_query' accepted for asynchronous execution. Poll status_url or connect to events_url to track progress.",
  "status_url": "http://127.0.0.1:8000/investigations/inc_01_n_plus_one_query",
  "events_url": "http://127.0.0.1:8000/investigations/inc_01_n_plus_one_query/events"
}
```
Response headers include:
- `Preference-Applied: respond-async`
- `Location: http://127.0.0.1:8000/investigations/inc_01_n_plus_one_query`

Initial state is persisted and lease claimed before the `202 Accepted` response is returned. Clients can immediately poll `status_url` or connect to `events_url` (SSE stream) to observe live progress as the pipeline executes in the background.

#### 3. List Investigations
```bash
curl -s http://127.0.0.1:8000/investigations
# {"investigations":["inc_01_n_plus_one_query", ...]}
```
Returns every stored investigation ID via `repository.list()`. The endpoint does **not** support
pagination (`limit`/`offset` query parameters are ignored).

#### 4. Retrieve Investigation Details
```bash
curl -s http://127.0.0.1:8000/investigations/<investigation_id>
```

#### 5. Resume an Investigation
```bash
# Synchronous resume (default): blocks until resumed pipeline finishes
curl -s -X POST http://127.0.0.1:8000/investigations/<investigation_id>/resume

# Asynchronous resume (opt-in): returns 202 Accepted and runs in background
curl -s -X POST http://127.0.0.1:8000/investigations/<investigation_id>/resume \
  -H "Prefer: respond-async"
```

#### 6. Record Human Approval Decision
```bash
# Record an explicit human decision on generated fix proposals
# IMPORTANT: This records the decision ONLY; it NEVER modifies code files or applies patches
curl -s -X POST http://127.0.0.1:8000/investigations/<investigation_id>/approval \
  -H "Content-Type: application/json" \
  -d '{"proposal_id": "FIX-001", "decision": "approved", "reviewer": "sre-oncall@example.com", "notes": "Verified against staging"}'
```
The request body is strictly `{proposal_id, decision, reviewer, notes?}`; unknown fields are rejected
(`400`). `decision` accepts `approved` / `rejected` and `proposal_id` values come from
`GET /investigations/{id}/result`.

##### Retrieve the Approval Evidence Snapshot (Mission 26.2)

```bash
curl -s http://127.0.0.1:8000/investigations/<investigation_id>/approval/FIX-001/snapshot
```

When a human records an approval or rejection on a PostgreSQL backend, Sentinel captures an
**immutable snapshot** of the investigation context that was available at that moment and stores it
in the same transaction as the decision. This endpoint returns that captured context; it is
authenticated like every other route (`SENTINEL_API_AUTH_PROTECT_READS` / API key apply).

`200 OK` with `ApprovalSnapshotResponse`:

- `decision`, `reviewer`, `decided_at`, `notes` — the recorded decision, taken from the stored
  snapshot (never derived from current evidence).
- `snapshot_version` — schema version of the captured document (currently `1`).
- `integrity` — `{algorithm: "sha256", hash, verified: true}`. The digest is recomputed over the
  canonical snapshot before the response is built; it is an audit aid, **not** an access-control
  mechanism.
- `snapshot` — the captured document, with `decision`, `proposal` (summary, rationale, expected
  effect, patch, risks, validation plan, rollback plan, file changes), `hypothesis` (claim,
  reasoning, verdict and confidence as known at decision time) and the `evidence` / `verification`
  records those sections reference. Unrelated investigation data is deliberately excluded.

Errors and edge cases:

| Status | `error` | Meaning |
| --- | --- | --- |
| `400` | `invalid_investigation_id` / `invalid_proposal_id` | Malformed path parameter (`proposal_id` must match `^FIX-[0-9]{3}$`) |
| `404` | `investigation_not_found` | No such investigation |
| `404` | `approval_not_found` | No decision recorded for that proposal |
| `500` | `snapshot_integrity_failed` | The stored snapshot no longer matches its recorded digest (corrupted or tampered with) |

A **legacy** approval — one recorded before snapshot capture existed, or by the non-interactive
pipeline gate that writes an automated default decision — returns `200 OK` with
`snapshot_available: false`, an empty `snapshot`, and a `message` explaining that the historical
context was never captured. Current investigation evidence is **never** substituted for a missing
snapshot.

#### 7. Investigation Event History & Live SSE Streaming

The `GET /investigations/{id}/events` endpoint provides dual-mode event access via HTTP content negotiation:

- **JSON Snapshot (`Accept: application/json`)**:
  ```bash
  curl -s http://127.0.0.1:8000/investigations/<investigation_id>/events \
    -H "Accept: application/json"
  ```
  Returns `InvestigationEventsResponse`. On PostgreSQL, queries all events from `event_outbox` in deterministic order `(created_at ASC, event_id ASC)`. On Filesystem, returns `backend_supports_event_history: false`. Event timestamps are issued so they are strictly increasing within a single process, so the persisted order matches creation order even on hosts with a coarse clock; `event_id` remains the deterministic tie-break for equal timestamps. This guarantee is **process-local** — it is not claimed across multiple processes.

- **Live Server-Sent Events (`Accept: text/event-stream`)**:
  ```bash
  # Stream live investigation events from the beginning
  curl -N http://127.0.0.1:8000/investigations/<investigation_id>/events \
    -H "Accept: text/event-stream"

  # Resume stream from a specific event ID (keyset cursor)
  curl -N http://127.0.0.1:8000/investigations/<investigation_id>/events \
    -H "Accept: text/event-stream" \
    -H "Last-Event-ID: evt_01J9X..."
  ```
  Streams real-time events, periodically emits `: keep-alive\n\n` comments, safely drains all pending persisted events, and closes cleanly without emitting synthetic frames upon reaching a terminal state (`COMPLETED`, `FAILED`, `PARTIAL`). If an unresolvable cursor is supplied, the server returns HTTP 200, emits an SSE comment notice, and restarts streaming from the beginning (never failing with HTTP 400). Persistence reads inside the stream run off the event loop (`asyncio.to_thread`), so a slow or blocked database call cannot starve keepalives for other connected clients or delay shutdown; this uses the loop's default thread pool, so many concurrent streams against a slow database can contend for those shared threads (a capacity limit, not a correctness one).

#### 8. Retrieve Investigation Result

The `GET /investigations/{id}/result` endpoint returns a read-only, allowlisted projection of the investigation's diagnosis — the part `GET /investigations/{id}` intentionally omits.

```bash
curl -s http://127.0.0.1:8000/investigations/<investigation_id>/result
```

Returns `200 OK` with `InvestigationResultResponse`:

- `hypotheses`: `hypothesis_id`, `claim`, linked `evidence_ids`, `verdict` (`CONFIRMED` / `REJECTED` / `INCONCLUSIVE`, or `null` if not yet verified).
- `evidence`: `evidence_id`, `source`, `type`, `reference` (incident-relative `file:line`), `description`, `excerpt`.
- `verification`: per-hypothesis `verdict` plus individual `checks` with `check_id`, `result` (`PASS` / `FAIL` / `INCONCLUSIVE`) and `reference`.
- `proposals`: `proposal_id`, `summary`, `rationale`, unified-diff `patch`, `risks`, `rollback_plan`.

`result_available` is `true` only when at least one section is populated. In-progress or partial investigations return empty sections rather than an error, and the returned `proposal_id` values can be passed straight to `POST /investigations/{id}/approval`. Internal state, raw stage outputs, `before`/`after` file bodies and evidence `metadata` are never exposed.

#### 9. Ingest an Incident Bundle (Mission 19 — opt-in, disabled by default)

`POST /incidents` lets a client submit a **text-only** incident bundle as JSON so it no longer
needs direct write access to the server filesystem. It is **disabled by default** and must be
enabled explicitly (see [Configuration](#configuration)); enabling it does **not** add
authentication, so a public deployment must add its own access control.

```bash
# 1) Enable once (server env): SENTINEL_ALLOW_INCIDENT_INGESTION=true
# 2) Ingest a bundle (paths are the allowlisted incident-relative paths)
curl -s -X POST http://127.0.0.1:8000/incidents \
  -H "Content-Type: application/json" \
  -d '{
    "incident_id": "inc_acme_oom",
    "files": {
      "logs/application.log": "2026-08-28T14:00:00Z ERROR pool exhausted\n",
      "metrics/metrics.csv": "timestamp,mem_mb\n2026-08-28T14:00:00Z,1024\n",
      "service/app.py": "def handler():\n    pass\n"
    }
  }'
# 201 Created
# Location: /investigations/inc_acme_oom
# {"incident_id":"inc_acme_oom","bundle_path":"incidents/inc_acme_oom",
#  "evidence_sources":["logs/application.log","metrics/metrics.csv","service"]}
```

The response carries the `incident_id`, an incident-relative `bundle_path`, the submitted
`evidence_sources`, and a `Location` header pointing at the existing investigation resource.
**Ingestion never starts an investigation** — the client continues with the normal workflow:

```bash
# 3) Start the investigation (existing endpoint; sync or async)
curl -s -X POST http://127.0.0.1:8000/investigations \
  -H "Content-Type: application/json" -d '{"incident_id": "inc_acme_oom"}'

# 4) Poll or stream, then read the diagnosis
curl -s http://127.0.0.1:8000/investigations/inc_acme_oom
curl -N http://127.0.0.1:8000/investigations/inc_acme_oom/events -H "Accept: text/event-stream"
curl -s http://127.0.0.1:8000/investigations/inc_acme_oom/result
```

**Request contract.** A strict JSON object with `incident_id` (canonical ID rules) and `files`
(a **non-empty** object mapping relative POSIX paths to UTF-8 strings). An optional boolean
`overwrite` field exists for forward compatibility but **must be omitted or `false`**:
replacement is not implemented, so `overwrite=true` is rejected with `409 overwrite_not_supported`
(see *Honest limitations*). Unknown fields, non-string contents, duplicate JSON keys, and
malformed bodies are rejected.

**Allowed paths (strict allowlist).** Only `logs/application.log`, `metrics/metrics.csv`,
`git_diff.patch`, `docker-compose.yml`, and any file beneath `service/` may be submitted.
Absolute paths, `..`, backslashes, Windows drive prefixes, NUL bytes, empty path segments, paths
longer than 512 characters or deeper than 16 segments, reserved evaluation artefacts
(`ground_truth.md`, `ground_truth.json`, `results_baseline.csv`, `baseline_summary.json`), and any
path outside the allowlist are rejected with `400 invalid_file_path`.

**Resource limits** (environment-configurable; UTF-8 **bytes**, not characters):

| Limit | Default | Environment variable |
|---|---|---|
| Maximum files | 200 | `SENTINEL_INGEST_MAX_FILES` |
| Maximum size per file | 2 MiB | `SENTINEL_INGEST_MAX_FILE_BYTES` |
| Maximum total content | 20 MiB | `SENTINEL_INGEST_MAX_TOTAL_BYTES` |
| Maximum raw request body | 24 MiB | `SENTINEL_INGEST_MAX_REQUEST_BYTES` |

Limits are checked against the parsed content **before** any staging file is written. The raw
request-body limit is enforced **while the body is being read**: the request stream is consumed
chunk by chunk and reading stops the moment the limit is exceeded, so an oversized or chunked body
is never fully buffered or parsed. `Content-Length` is never trusted as authoritative — it may be
absent (chunked) or understated — so the limit is always re-checked against the bytes actually
received. Exceeding any limit returns `413 payload_too_large`.

**Error responses.**

| Status | `error` | When |
|---|---|---|
| `404` | `ingestion_disabled` | Endpoint not enabled (default). No filesystem access occurs |
| `400` | `invalid_json` | Malformed body, non-object body, or duplicate JSON key |
| `400` | `invalid_ingest_request` | Request shape violation (unknown field, empty/absent `files`, non-string content, non-boolean `overwrite`, invalid `incident_id`) |
| `400` | `invalid_file_path` | Path policy violation (see allowlist above) |
| `400` | `invalid_incident_bundle` | Bundle fails the Mission 18 preflight validator |
| `409` | `conflict` | Incident already exists (replacement unsupported), a concurrent ingestion for the same ID is in flight, or the incident is running / actively leased |
| `409` | `overwrite_not_supported` | `overwrite=true` was requested. Rejected before any staging file is written |
| `413` | `payload_too_large` | A configured size or count limit was exceeded |
| `503` | `storage_unavailable` | Incident root missing/unwritable, or a staging/publish write failed |

Error bodies never include file contents, secrets, evaluation ground truth, or absolute server
filesystem paths (messages pass through `sanitize_error_message`).

**Safety & atomicity.** Files are written as regular UTF-8 text files beneath a fresh, unique
staging directory inside the incident root, with containment verified before every write and
exclusive-create semantics so no client-controlled path or symlink is ever followed. The staged
bundle must then pass `require_valid_incident_bundle(staged_root, expected_id=<incident_id>)`
before it is published. Any failure removes the staging tree and publishes nothing, so a client
never observes a partially written bundle. Publication is a **single atomic `rename`** that only
ever creates a new incident directory: an existing entry at the target path — regular directory,
file, or symlink — is reported as `409 conflict` and left completely untouched. The rename is the
sole publish step, so it is the publish — not any in-process lock — that makes two concurrent
ingestions of the same new ID exclusive **across processes**: the loser's rename fails against the
now-existing directory and is mapped to a conflict. This holds unconditionally because a published
bundle always contains at least one file (the service rejects an empty bundle), so the target is
never the empty directory that POSIX `rename` would overwrite; a losing publish never mixes with or
mutates the winner's files.

**Overwrite is not supported.** `overwrite=true` is rejected with `409 overwrite_not_supported`
before any staging file is written. There is no portable *crash-safe*, cross-process directory-swap
primitive: a best-effort "move aside, move in, restore on failure" swap could permanently destroy
the previous valid bundle if the process died mid-replacement. Rather than claim a guarantee it
cannot honour, Sentinel refuses replacement. To re-ingest an incident, submit a **new**
`incident_id`.

**Honest limitations.**
- An incident is created once. A duplicate `incident_id` conflicts (`409`); replacement requires a
  genuinely crash-safe protocol that does not exist yet, so it is declined instead of approximated.
- Coordination with running investigations is **process-local** (the same `_ACTIVE_LOCK` /
  `_ACTIVE_INVESTIGATIONS` registry used by `POST /investigations`) plus the persisted execution
  lease. Publishing a bundle for an incident that is running or actively leased is refused
  (`409 conflict`). Across multiple Uvicorn worker processes only the durable lease is visible; the
  single-rename publish keeps a cross-process duplicate from corrupting the bundle (the second
  rename fails and conflicts). A published bundle is never an empty directory (the service refuses
  an empty bundle), so POSIX `rename` can never replace a published target; the exclusive-publish
  guarantee therefore does not rely on the in-process lock or on the two submissions being
  byte-identical.
- Enabling the endpoint without authentication permits anyone who can reach the server to publish
  incidents. Keep the default bind address (`127.0.0.1`) or add real authentication/authorization in
  front of it.

---

### Web UI (Mission 24)

The first usable frontend lives in `frontend/`: a React + TypeScript + Vite single-page
app with three connected experiences — an investigations dashboard, an incident
submission form and a live investigation workspace.

**Why this stack.** The repository is Python-only and had no frontend. React + Vite is a
standard, dependency-light, actively maintained choice: it needs no paid service, ships an
env-driven dev server, and its proxy keeps the browser same-origin with the backend so **no
CORS configuration is required** on the API. `VITE_SENTINEL_API_BASE_URL` overrides the API
base URL when the frontend is served from a different origin (CORS is then the backend's
responsibility).

**Run it.** The backend must be running first (see [Start the API Server](#start-the-api-server)):

```bash
# 1) Backend — the default filesystem backend works for the dashboard and form,
#    but durable event history (SSE) requires the PostgreSQL backend:
export SENTINEL_PERSISTENCE_BACKEND=postgres
export SENTINEL_DATABASE_URL='postgresql://sentinel:sentinel_dev_password@127.0.0.1:5432/sentinel_db'
python -m api --host 127.0.0.1 --port 8000

# 2) Frontend (separate terminal)
cd frontend
npm install
npm run dev            # http://localhost:5173
```

The Vite dev server proxies `/health`, `/ready`, `/incidents` and `/investigations` to
`http://127.0.0.1:8000` (override with `SENTINEL_API_URL`). Other commands:
`npm run build` (type-check + production bundle), `npm test` (Vitest).

**Endpoints used (all real, no mocks):** `GET /investigations` (dashboard list),
`GET /investigations/{id}` (status/stages), `GET /investigations/{id}/result` (diagnosis),
`GET /investigations/{id}/events` (JSON history **and** the SSE live stream), and
`POST /investigations` with `Prefer: respond-async` (form submission, so the UI navigates
straight to the workspace and follows progress over SSE).

**Limitations.** A browser `EventSource` cannot send an `Authorization` header, so the live
stream is unavailable when `SENTINEL_API_AUTH_PROTECT_READS=true`; the workspace then shows
the connection error rather than stale data. Human approve/reject decisions are recorded with
`POST /investigations/{id}/approval` and read back from the investigation's `approvals`; the
workspace only records a decision — it never applies a patch, writes files, commits or deploys.

### Running the Full Stack Locally

Brings up the entire product — PostgreSQL, API, event worker and web UI — in four terminals.
Prerequisites: Docker, Python 3.12+, Node 20+, and a `.env` with `GROQ_API_KEY` set.

```bash
# 1) Database (Docker) — publishes PostgreSQL on 127.0.0.1:5432
docker compose up -d postgres

# one-time schema bootstrap
python -m core.persistence.schema apply \
  --url 'postgresql://sentinel:sentinel_dev_password@127.0.0.1:5432/sentinel_db'

# 2) API
export SENTINEL_PERSISTENCE_BACKEND=postgres
export SENTINEL_DATABASE_URL='postgresql://sentinel:sentinel_dev_password@127.0.0.1:5432/sentinel_db'
python -m api --host 127.0.0.1 --port 8000

# 3) Event worker — delivers the outbox (PostgreSQL backend only)
export SENTINEL_PERSISTENCE_BACKEND=postgres
export SENTINEL_DATABASE_URL='postgresql://sentinel:sentinel_dev_password@127.0.0.1:5432/sentinel_db'
python -m api.event_worker

# 4) Web UI
cd frontend
npm install
npm run dev
```

Then open `http://localhost:5173` — use `localhost`, not `127.0.0.1`, because Vite binds
IPv6 `::1` by default. Sanity-check `http://127.0.0.1:8000/health` and
`http://127.0.0.1:8000/ready`. Because Sentinel occupies the standard port, `make db-up`,
`make db-migrate` and `make test-postgres` all work with their defaults.

**If port 5432 is already taken**, the Compose database will not start. A local PostgreSQL
installation (for example the Windows service `postgresql-x64-15`) or another project's
container may be holding it. Free the port from an **elevated** shell:

```powershell
Stop-Service postgresql-x64-15 -Force                # free 5432 now (admin required)
Set-Service  postgresql-x64-15 -StartupType Manual   # optional: keep it off 5432 after a reboot
```

To restore it later, run `Start-Service postgresql-x64-15` from an elevated shell. Or, instead
of stopping it, publish Sentinel on another port by setting `$env:POSTGRES_HOST_PORT="5433"`
before `docker compose up -d postgres` and pointing `SENTINEL_DATABASE_URL` at the same port.

---

## 11. Persistence Backend Comparison

| Feature | Filesystem Backend (`filesystem`) | PostgreSQL Backend (`postgres`) |
|---|---|---|
| **Primary Use Case** | Local development, single-run CLI | Production, multi-worker deployments |
| **Storage Mechanism** | Atomic JSON files under `.sentinel/` | Relational + JSONB in PostgreSQL 16 |
| **Concurrency Control** | Process-local file writes | Transactional OCC (`version` column) |
| **Execution Leases** | Memory/file level | Distributed atomic leases with TTL crash recovery |
| **Event History** | `backend_supports_event_history: false` | Fully supported via durable `event_outbox` |
| **SSE Streaming** | In-memory during run only | Durable history replay + live streaming |
| **Event Worker** | Not applicable | Background daemon with atomic multi-worker claims, durable DB-scheduled retry backoff, and claim-expiry crash recovery (Mission 16) |
| **Transient Failure Recovery** | Not applicable | Bounded retry of the whole `save()` transaction on SQLSTATE `40001` / `40P01` (Mission 15) |

### 11.1 Transient PostgreSQL Failure Recovery (Mission 15)

`PostgresRepository.save()` retries the **entire** transaction on transient
PostgreSQL contention errors — SQLSTATE `40001` (`serialization_failure`) and
`40P01` (`deadlock_detected`) — with a conservative, bounded exponential backoff
plus full jitter.

- **Retried**: `40001`, `40P01` only (whole transaction, fresh connection per attempt).
- **Never retried**: OCC `ConcurrencyError` (`409 Conflict`), constraint violations, validation/safety failures.
- **Defaults**: `SENTINEL_PG_RETRY_MAX_ATTEMPTS=5`, `SENTINEL_PG_RETRY_BASE_DELAY=0.05` s, `SENTINEL_PG_RETRY_MAX_DELAY=1.0` s (ceiling ≤ 30 s). Invalid values are clamped, never crash construction.
- **Exhaustion**: raises `RetryExhaustedError` (subclass of `PersistenceError`) → API `503 persistence_unavailable`; the in-memory state version is restored.
- **Boundary**: retry applies only to `save()`; re-running it cannot duplicate external side effects, and OCC/lease/outbox atomicity are preserved. Each attempt restores `state.version` to its entry value, so retries never double-increment the version or duplicate outbox events.
- **Isolation caveat**: no explicit isolation level is set (server default **READ COMMITTED**), so no serialisable/phantom-read guarantee is claimed. Because READ COMMITTED does not naturally emit `40001`, tests use a deterministic fault-injection seam (`core.persistence.retry.inject_transient_fault`, a no-op in production) alongside live PostgreSQL integration tests.
- **Verified**: 21 offline retry tests pass locally; the 4 live PostgreSQL 16 integration tests executed and passed in CI's `postgres` job ([run 39048469043](https://github.com/groot34/sentinel/actions/runs/39048469043), 733 passed / 0 skipped).

### 11.2 Concurrent & Crash-Safe Outbox Delivery (Mission 16)

Mission 16 replaces the previous read-then-deliver outbox loop with an atomic,
crash-safe claim protocol so that multiple worker processes can deliver events
without double-claiming or losing work.

- **Atomic claims**: `PostgresRepository.claim_pending()` locks eligible rows in
  canonical order with `SELECT ... FOR UPDATE SKIP LOCKED`, then claims exactly
  those rows. Concurrent workers therefore receive **disjoint** batches; locks
  are held until commit. Ordering is deterministic: `(created_at ASC, event_id ASC)`.
- **Durable retry scheduling**: each claim carries a persisted `next_attempt_at`.
  Failed deliveries are rescheduled with bounded exponential backoff and full
  jitter (defaults `base=2.0s`, `max=60.0s`) written to the database — **no
  sleeping occurs inside the batch loop**, and retry timing survives worker
  restarts. Events with a future `next_attempt_at` are not claimable.
- **Crash recovery / visibility timeout**: a claim carries `claim_expires_at`
  (default TTL 300s). `release_expired_claims()` returns abandoned claims to
  `pending` so another worker can reclaim them after a crash. Completed
  (`processed`) and terminally `failed` events are never reclaimed.
- **Terminal failure**: after the attempt limit (default 5), the event is marked
  `failed` and the error is retained.
- **Duplicate events**: state-plus-event persistence uses
  `INSERT ... ON CONFLICT (event_id) DO NOTHING`, so a duplicate event ID can no
  longer abort an otherwise valid transaction.
- **Delivery guarantee**: durable, concurrency-safe claims with **at-least-once**
  delivery. The destination is an in-process `EventBus`, so exactly-once
  **external** delivery is **not** claimed; consumers must be idempotent and key
  on `event_id`.
- **Schema**: `core/persistence/sql/003_outbox_delivery_claim.sql` (additive and
  idempotent) adds `claimed_by`, `claimed_at`, `claim_expires_at`, and
  `next_attempt_at` to `event_outbox`, plus `idx_event_outbox_claim`.
- **Validation**: validated in CI ([run 39277794918](https://github.com/groot34/sentinel/actions/runs/39277794918),
  commit `aba70e1`): `offline` job 654 passed / 4 skipped; `postgres` job (PostgreSQL 16)
  743 passed / 0 skipped (`Total skipped: 0`), so all 6 live outbox tests executed.

---

## 12. Safety Invariants & Boundary Guarantees

1. **Zero Auto-Applied Patches**: Human approval records the human decision in `ApprovalRecord` **ONLY**. Sentinel never applies patches, runs shell commands to modify source, or executes unverified code.
2. **Ground Truth Isolation**: The Sentinel pipeline and API runtime **never** read `ground_truth.md` or baseline evaluation results. Only the post-run evaluation harness accesses ground truth.
3. **Secret Masking**: All exception handlers, logs, and telemetry sanitize API keys to prevent secret leakage.
4. **Deterministic Verification**: Hypotheses are falsified using pure Python AST analysis, log scanning, and invariant checking with zero LLM inference.
5. **Path-Confined Ingestion**: `POST /incidents` is disabled by default; when enabled it writes only regular UTF-8 text files beneath a freshly created staging directory inside the incident root, with containment verified before every write and no client-supplied path or symlink ever followed. Failed ingestions publish nothing. Absolute server paths, file contents, and secrets are never returned in error responses.

---

## 13. Containerised Deployment (Mission 22)

Sentinel 2.0 can be deployed as three containers — the API, the outbox worker, and PostgreSQL — built
from a single image. This section documents the delivered Mission 22 behaviour. **Local development
(`python -m api` / `python -m api.event_worker` against a filesystem backend) needs none of it.**

### Image (`Dockerfile`)

- **Base**: `python:3.12-slim`, `WORKDIR /app`.
- **Runtime dependencies only**: the image installs `requirements-runtime.txt` (pinned production
  dependencies). Test/dev tooling is deliberately absent.
- **Application code**: `api/`, `agents/`, `core/` (including `core/persistence/sql/`) and
  `schemas/` are copied in. Tests, incident datasets, evaluation fixtures and local secrets are
  excluded by `.dockerignore` and never enter the build context.
- **Non-root runtime**: the image creates a dedicated unprivileged user (`sentinel`, **UID 10001**)
  and runs as it (`USER sentinel`). `/app/.sentinel_persistence` and `/app/incidents` are created and
  `chown`ed to that user so the non-root process can write them, including when a fresh named volume
  is mounted at `/app/incidents` (Docker would otherwise create the mount point as `root:root`).
- **Health check**: a standard-library-only `HEALTHCHECK` (`urllib.request`; no `curl`/`wget` added)
  probes `GET /ready` and exits non-zero on a non-200 or connection failure.
- **Default command**: `python -m api --host 0.0.0.0 --port 8000` (bound to all interfaces for
  container use). The exec form keeps Python as PID 1 so Uvicorn receives `SIGTERM` directly.

### Runtime vs. development dependencies

Dependencies are tiered so the image never carries test tooling:

| File | Contents |
|---|---|
| `requirements-runtime.txt` | Pinned production dependencies (installed in the image) |
| `requirements-dev.txt` | `-r requirements-runtime.txt` **plus** pinned test tooling (e.g. `pytest`) |
| `requirements.txt` | `-r requirements-dev.txt` — umbrella that preserves existing CI/Makefile workflows |

### Compose stack (`docker-compose.yml`)

Local-development orchestration only (not a production deployment).

| Service | Image / command | Notes |
|---|---|---|
| `postgres` | `postgres:16-alpine` | Named volume `sentinel_pgdata`; host port `${POSTGRES_HOST_PORT:-5432}` bound to loopback; `pg_isready` healthcheck |
| `sentinel-api` | image default `CMD` (`python -m api`) | `SENTINEL_PERSISTENCE_BACKEND=postgres`; `sentinel_incidents` volume mounted at `/app/incidents`; host port `${SENTINEL_API_HOST_PORT:-8000}`; limits 1.0 CPU / 1 GB |
| `sentinel-worker` | `python -m api.event_worker` | `SENTINEL_PERSISTENCE_BACKEND=postgres`; image `HEALTHCHECK` disabled (it serves no `/ready`); limits 0.5 CPU / 512 MB |

- The two application services share one image (an `x-sentinel-service` anchor), run with
  **`init: true`** so tini reaps children and forwards `SIGTERM`/`SIGINT` to the Python process, and
  wait for PostgreSQL via `depends_on: postgres (condition: service_healthy)`.
- Credentials are taken from the host environment with local-development defaults; **no secret is
  committed** and a populated `.env` is not required.
- **Schema migrations are not run by Compose.** Migrations stay owned by the application migration
  runner (`core.persistence.schema`); SQL files are deliberately *not* mounted into
  `/docker-entrypoint-initdb.d/`, which would double-execute against fresh volumes. Apply migrations
  explicitly (e.g. `make db-migrate`) after the database is healthy.

```bash
# Build the image and start the full stack (postgres + api + worker)
docker compose build
docker compose up -d

# Follow the API logs; check container health
docker compose logs -f sentinel-api
docker compose ps

# Apply migrations once the database is healthy
make db-migrate

# Stop the containers (data volumes are preserved)
docker compose stop
# Or remove the containers and the Compose network (volumes still preserved)
docker compose down

# Teardown including the named volumes (destroys PostgreSQL data and ingested bundles)
docker compose down -v
```

`make db-up` starts **only** the `postgres` service; use `docker compose up -d` for the whole stack.

### API lifecycle & graceful shutdown

`create_app()` (`api/app.py`) installs a Starlette **lifespan** context manager:

- **Startup** creates the readiness runtime this application owns; requests are not served until it
  completes.
- **Shutdown** runs in a `finally` block, so resources are released even when startup fails part-way
  or request handling has crashed. It is **idempotent** (`app.state.shutdown_complete`), so a second
  shutdown (e.g. a duplicate signal) never closes a pool or executor twice.
- Shutdown is **non-blocking**: the PostgreSQL pool is closed through
  `asyncio.to_thread(repository.close)`, so a blocking `pool.close()` cannot stall the event loop,
  and the readiness executor is shut down **without waiting** on abandoned probes so a stuck probe
  cannot hang shutdown. Both the pool and the readiness executor are only released when this
  application owns them (a caller-injected pool remains the caller's responsibility).

### Worker shutdown & expired-claim recovery

The event worker (`python -m api.event_worker`) installs minimal handlers for `SIGTERM`/`SIGINT`
that only set a `threading.Event` — no database access or cleanup runs at signal time. The poll loop
waits on that event (`Event.wait(timeout)`), so a stop request interrupts the wait immediately and
the loop exits **before starting another batch**; the batch already in flight completes on the normal
delivery path. Handler registration tolerates signals the platform or thread cannot trap.

If a worker is killed mid-batch, any claim it could not finalise stays in `event_outbox` and is
returned to `pending` by the **claim-expiry sweep** (default TTL 300 s) on the next poll, where
another worker can reclaim it — shutdown never marks an undelivered event as delivered.

> **Limitation**: an **in-flight database call cannot be forcibly interrupted.** Graceful shutdown
> stops new work from starting and lets an in-progress batch finish, but a synchronous PostgreSQL
> operation already executing is not cancellable; its claim is recovered by the expiry sweep rather
> than by interrupting the call.

### Health vs. readiness

- `GET /health` is a static **liveness** payload (`{"status":"ok","service":"sentinel","version":"2.0"}`)
  and does not touch dependencies.
- `GET /ready` performs a real, read-only persistence probe (bounded by
  `SENTINEL_READINESS_TIMEOUT_SECONDS`, default `2.0`) and returns `503` when storage is unreachable.
  The container `HEALTHCHECK` and any orchestrator should probe `/ready`. Both endpoints stay public
  for safe methods.

### Configuration

All runtime configuration is environment-driven and shared by the API and the worker; see the
[Configuration](#configuration) table in §10 and [`.env.example`](.env.example). `LOG_LEVEL` and
`INCIDENTS_DIR` are the two general-purpose knobs; the PostgreSQL pool and retry settings are
documented there too. The previously documented `SENTINEL_ENV` variable was removed — it was never
read by the runtime.

### Mission 23: local stack validation & live pool coverage

Mission 23 exercised this stack end to end on a workstation (Docker Desktop) rather than by
inspection only:

- The image was built and asserted to run as the non-root user (uid 10001) on runtime-only
  dependencies; `docker compose config` validated, the full stack (`postgres` + `sentinel-api` +
  `sentinel-worker`) came up healthy, `GET /health` and `GET /ready` both returned `200`, the worker
  stayed running with **zero restarts**, and the worker-applied schema proved the API and worker share
  the one PostgreSQL service. The stack and its named volumes were then torn down.
- Live PostgreSQL connection-pool behaviour is now covered by `tests/test_pg_pool_live.py`: the
  configured `SENTINEL_PG_POOL_*` sizing is applied and the maximum is never exceeded, connections are
  reused, acquisition under saturation honours the configured timeout and recovers, concurrent
  operations return every connection (including on the client/database-error paths), and shutdown
  closes the underlying server sessions. These run only against a reachable database and skip
  otherwise. Migrations were applied from scratch (`001`–`003`) and verified, and the full suite
  against live PostgreSQL 16 is **1141 passed / 9 skipped / 1 warning**.

## 14. Documentation & Verification References

- **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)** — Comprehensive architecture specification for Sentinel 1.0 (multi-agent verification engine) and Sentinel 2.0 (distributed state, OCC, outbox, leasing, ingestion, SSE, containerised deployment, and lifecycle hardening).
- **[docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)** — Production deployment guide: environment variables, Docker/Compose, migrations, health checks, frontend serving (`SENTINEL_WEB_ROOT`), troubleshooting and rollback.
- **[docs/OPERATIONS.md](docs/OPERATIONS.md)** — Day-2 operations: logs, PostgreSQL backup/restore, investigation and outbox recovery, rate limits, failure scenarios, maintenance.
- **[docs/RELEASE_READINESS.md](docs/RELEASE_READINESS.md)** — Phase 38 release assessment: findings, fixes, security/reliability evaluation and validation results.
- **[docs/CLOUD_DEPLOYMENT.md](docs/CLOUD_DEPLOYMENT.md)** — Split cloud deployment: Vercel frontend + Render API + Neon PostgreSQL (free tiers), credentialed CORS setup.
- **[docs/PHASE_41_FINAL_HANDOFF.md](docs/PHASE_41_FINAL_HANDOFF.md)** — Final handoff: live deployment URL and restart procedure, 6-minute demonstration guide using existing investigations, validation evidence, limitations and Git checkpoint.
- **[docs/EVALUATION.md](docs/EVALUATION.md)** — Offline evaluation, rescoring, stage-cache provenance and benchmark methodology (Missions 30–37).
- **[docs/CURRENT_STATE_AUDIT.md](docs/CURRENT_STATE_AUDIT.md)** — Exhaustive repository state audit, current test counts, verified capabilities, and unresolved items.
- **[CHANGELOG.md](CHANGELOG.md)** — Full chronological release history from initial skeleton through Sentinel 2.0 Mission 23.
- **[REPRODUCE.md](REPRODUCE.md)** — Complete guide for setting up, running offline tests, launching the API server, querying endpoints, and executing benchmark evaluations.
- **[TODO.md](TODO.md)** — Roadmap milestone tracker documenting all completed missions and upcoming post-Mission 23 engineering work.
