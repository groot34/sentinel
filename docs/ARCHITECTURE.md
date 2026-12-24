# Sentinel Architecture & Runtime LLM Specification

## 1. Two-Layer AI Model Architecture

To guarantee strict reproducibility and avoid vendor lock-in, Sentinel separates the AI workflow into two distinct layers:

```
┌─────────────────────────────────────────────────────────────┐
│ LAYER A: Coding Assistant (Development Time)                │
│ (Antigravity / Cursor / Claude Code / Local LLM)            │
│ Builds and maintains files in Git repository.               │
└──────────────────────────────┬──────────────────────────────┘
                               │ writes code
                               ▼
┌─────────────────────────────────────────────────────────────┐
│ LAYER B: Sentinel Runtime (Execution Time)                  │
│ Free Groq API (`openai/gpt-oss-120b`)                       │
└──────────────────────────────┬──────────────────────────────┘
                               │
               ┌───────────────┴───────────────┐
               │                               │
               ▼                               ▼
       Baseline System                 Advanced Sentinel
      (Single LLM Guess)         (Multi-Agent Evidence Engine)
```

---

## 2. Centralized Groq Abstraction (`core/llm.py`)

All agents interact exclusively with `core.llm.GroqLLMClient` via `get_llm_client()`. Individual agent modules **never** instantiate third-party SDKs directly.

```
agents/logs_agent.py ────────┐
agents/metrics_agent.py ─────┼──► core/llm.py (GroqLLMClient) ──► Groq API (openai/gpt-oss-120b)
agents/code_agent.py ────────┤
agents/hypothesis_engine.py ─┘
  └─ verification_agent.py: ZERO LLM calls (deterministic Python only)
```

### Logs Agent pipeline (implemented)

```
incident logs (logs/application.log)
        ↓
deterministic log tools (agents/log_tools.py)
        ↓
candidate evidence (exact excerpts + file:line references)
        ↓
Groq evidence summarisation (one generate_structured call)
        ↓
structured log evidence (schemas/logs_agent_schema.json)
```

The Logs Agent organises observations only. It does not emit a verified root cause.

### Metrics Agent pipeline (implemented)

```
metrics.csv
        ↓
deterministic metric tools (agents/metric_tools.py)
        ↓
candidate quantitative evidence
        ↓
Groq summarisation (one generate_structured call)
        ↓
structured metric evidence (schemas/metrics_agent_schema.json)
```

The Metrics Agent reports what the numbers show (spikes, drops, period shifts, correlations). It does not emit a verified root cause.

### Code Agent pipeline (implemented)

```
source code + git_diff.patch
        ↓
deterministic code tools (agents/code_tools.py)
        ↓
candidate code evidence — added/removed lines, hunks, suspicious patterns
        ↓
small evidence bundle with real file:line or git_diff.patch:hunk references
        ↓
Groq interpretation (one generate_structured call)
        ↓
structured code evidence (schemas/code_agent_schema.json)
```

The Code Agent reports what changed in the source and what behaviour that change may introduce. It does not emit a verified root cause.

### Hypothesis Engine pipeline (implemented)

```
┌──────────────────────┐
│ Logs Evidence        │  EV-LOG-NNN
│ Metrics Evidence     │  EV-MET-NNN   ──►  allowed evidence ID set
│ Code Evidence        │  EV-CODE-NNN
└──────────────────────┘
           │
           ▼
ONE Groq structured-generation call (core.llm, openai/gpt-oss-120b, temp=0.0)
           │
           ▼
Raw hypothesis JSON (claim + evidence_ids + falsification + plan)
           │
           ▼
Deterministic validation + repair:
  • Unknown evidence IDs stripped
  • Hypotheses with no valid evidence dropped
  • IDs re-stamped HYP-001..HYP-NNN
  • 1 ≤ |hypotheses| ≤ 4 enforced
  • JSON Schema validate against hypothesis_schema.json
           │
           ▼
1–4 competing, falsifiable hypotheses (schemas/hypothesis_schema.json)
```

The Hypothesis Engine **proposes**; it never verifies. Exactly one Groq call. Never reads ground truth. Never reads baseline results.

### Verification pipeline (implemented — ZERO Groq)

```
Incident directory
  + hypothesis_claim + plan_step
  + referenced_evidence (EV-LOG/MET/CODE IDs)
           │
           ▼
Keyword dispatch (agents/verification_tools.py: run_dispatch_check)
  ├─ AST: DB call inside For/While loop?
  ├─ AST: retry constants MAX_RETRIES / backoff = 0 / retry loops?
  ├─ AST: acquire() without guaranteed release()?
  ├─ AST: class-level or module-level mutable dict/list?
  ├─ Patch: DROP INDEX SQL line delta (added − removed)?
  ├─ Metrics CSV: metric spike ordering / max values?
  ├─ Log file: pattern counts (ERROR / WARN / retry / …)?
  └─ Fallback: ground referenced excerpts against real source/logs/metrics
           │
           ▼
CheckResult { check_id=CHK-NNN, result ∈ {PASS, FAIL, INCONCLUSIVE},
              evidence[] ← EV-IDs, reference ← real file:line or git_diff.patch }
           │
           ▼
Verdict rule (agents/verification_agent.py: _checks_to_verdict):
  • ANY FAIL → REJECTED
  • ≥1 PASS AND 0 FAIL → CONFIRMED
  • otherwise → INCONCLUSIVE
           │
           ▼
Per-hypothesis: hypothesis_id, verdict, checks[], reasoning, confidence (0.0–1.0)
```

The Verification Agent **tests**; it never invokes Groq. Verdict is always computed deterministically from check results. Strictly read-only (SHA256 of incident files unchanged after full sweep).

### Full reasoning chain topology

```
Logs Evidence ─────┐
Metrics Evidence ──┼──→ Hypothesis Engine (1× Groq)
Code Evidence ─────┘           │
                               ▼
                         HYP-001..HYP-00N
                               │
                               ▼
                      Verification Tools (deterministic, 0 Groq)
                               │
                               ▼
                 CONFIRMED / REJECTED / INCONCLUSIVE  ←  per HYP-NNN
                               │
                               ▼
                 Fix Proposal Agent (N Groq; one per CONFIRMED hypothesis)
                               │
                               ▼
                 Proposal Validation (agents/fix_tools.py; 0 Groq)
                               │
                               ▼
                 Human Approval Gate (PROPOSED → APPROVED | REJECTED)
                       default / non-interactive → REJECTED
```

### Final Evaluation pipeline (Milestone 10 — IMPLEMENTED)

```
10 canonical incident bundles ─────────────────────────────────────┐
                                                                   │
                                                                   ▼
┌────────────────────────────────────────────────────────────────────┐
│                    eval.run_sentinel_eval.py                        │
│ ┌────────────────── for each incident ──────────────────────────┐ │
│ │  1. load_sentinel_final() → reuse cache?                       │ │
│ │     YES → skip directly to evaluator.                          │ │
│ │     NO  → IncidentOrchestrator: Logs→Metrics→Code→Fusion→     │ │
│ │             Hypothesis→Verification→FixProposal→Approval      │ │
│ │             8 stages; caches each stage output under          │ │
│ │             eval/results/sentinel/<incident_id>/               │ │
│ └────────────────────────────────────────────────────────────────┘ │
│                                                                     │
│ ┌────────── evaluator (only now reads ground_truth.md) ──────────┐ │
│ │  CorrectnessEvaluator.evaluate_diagnosis(...)                  │ │
│ │  → sentinel_verdict ∈ {CORRECT, INCORRECT, REVIEW, FAILURE}    │ │
│ │  → sentinel_verdict_explanation                                │ │
│ └────────────────────────────────────────────────────────────────┘ │
│                                                                     │
│ Write per-incident → eval/results/sentinel/<id>/sentinel_final.json │
│ After all 10: write final_comparison.csv + final_summary.json       │
└────────────────────────────────────────────────────────────────────┘
                                                                   │
Post-hoc integrity pass (scripts/_normalize_final_benchmark.py):    │
  • locks baseline aggregate numbers to baseline_summary.json       │
    (the authoritative commit-e999b2a numbers) instead of           │
    recomputing from an incomplete CSV rows commit.                 │
  • verifies denominator = 10 for both systems; failures are       │
    never removed from the denominator.                             │
  • cross-checks CSV rows ↔ per-incident records ↔ summary.        │
  • adds integrity block documenting provenance + instrumentation   │
    gaps (Sentinel stage token counts not exposed).                 │
                                                                   ▼
                  final_comparison.csv + final_summary.json
```

### Evaluation Isolation Contracts (Milestone 10)

| Component | reads ground_truth.md? | reads baseline CSV/summary? | direct LLM calls? |
|---|:---:|:---:|:---:|
| Orchestrator runtime | **NO** (AST-tested in `test_orchestrator_never_reads_ground_truth`) | **NO** | 0 |
| Logs / Metrics / Code agents | **NO** | **NO** | 1 each |
| Hypothesis Engine | **NO** | **NO** | 1 |
| Verification Agent | **NO** | **NO** | 0 |
| Fix Proposal Agent | **NO** | **NO** | N per CONFIRMED hypothesis |
| Approval Gate | **NO** | **NO** | 0 |
| Sentinel evaluation runner (runtime portion) | **NO** (AST-tested in `test_run_sentinel_eval_never_reads_ground_truth`) | **NO** (AST-tested in `test_run_sentinel_eval_never_reads_baseline_results`) | 0 |
| `CorrectnessEvaluator` (**post-run only**) | YES | NO | 0 |
| Normalizer (**post-run only**) | NO | YES (for locked baseline numbers) | 0 |

### Key Architectural Guardrails
1. **Zero Secret Leakage**: `_sanitize_message` strips Groq/OpenAI pattern tokens from all exceptions, error logs, and stack traces.
2. **Rate Limit & Backoff**: Exponential backoff on 429 rate limit errors with conservative retry limits (default 2 retries) to preserve free-tier quotas.
3. **Structured JSON Output**: Native JSON mode with markdown wrapper stripping ensures deterministic contract conformance with `schemas/*.json`.
4. **Deterministic Work Before LLM**: Agents use deterministic Python tools for log pattern parsing, metric spike detection, and git diff analysis before calling Groq.

---

## 3. Sentinel 2.0: Enterprise & Distributed Architecture

Sentinel 2.0 evolves the multi-agent reasoning engine from a single-run CLI tool into an enterprise-ready, event-driven, distributed investigation system with durable persistence, optimistic concurrency control, execution leases, transactional event delivery, and an asynchronous HTTP/SSE API layer.

```
┌────────────────────────────────────────────────────────────────────────────────────────┐
│                                   CLIENT LAYER                                         │
│         CLI Launcher / REST API Clients / Event Listeners / Web Browsers               │
└───────────────────────────────────────────┬────────────────────────────────────────────┘
                                            │ HTTP / SSE
                                            ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│                              API SERVER (Starlette / Uvicorn)                          │
│  ├─ POST /investigations               ├─ POST /investigations/{id}/resume             │
│  ├─ GET  /investigations               ├─ POST /investigations/{id}/approval           │
│  ├─ GET  /investigations/{id}          └─ GET  /investigations/{id}/events             │
│  ├─ GET  /investigations/{id}/result                                                     │
│  │                                        (JSON Snapshot & SSE Live Stream)            │
│  └────────────────────────────────────────┬────────────────────────────────────────────┘
                                            │
                                            ▼
┌────────────────────────────────────────────────────────────────────────────────────────┐
│                         INCIDENT ORCHESTRATOR (Sentinel Core)                          │
│  Coordinates 8-stage lifecycle:                                                        │
│  Logs → Metrics → Code → Evidence Fusion → Hypotheses → Verification → Proposals → Gate│
│                                                                                        │
│  Lifecycle Contract: State Mutation ──► Persistence ──► Event Publication              │
└─────────────────────────────┬───────────────────────────────┬──────────────────────────┘
                              │                               │
                              ▼                               ▼
       ┌───────────────────────────────┐      ┌────────────────────────────────┐
       │     InvestigationState        │      │       Domain Event Bus         │
       │  • Typed Pydantic V2 model    │      │  • Synchronous in-memory bus   │
       │  • Versioning (OCC `version`) │      │  • 8 immutable domain events   │
       │  • Execution lease attributes │      │  • Subscriber isolation        │
       └──────────────┬────────────────┘      └────────────────────────────────┘
                      │                                       ▲
                      ▼                                       │ delivers
┌─────────────────────────────────────────────────────────────┼──────────────────────────┐
│                   PERSISTENCE LAYER (core/persistence/)     │                          │
│                                                             │                          │
│  ┌───────────────────────────────┐     ┌────────────────────┴───────────────────────┐  │
│  │ FilesystemRepository          │     │ PostgresRepository                         │  │
│  │ • Atomic writes (.tmp+rename) │     │ • Single-table hybrid schema               │  │
│  │ • Single-process only         │     │ • Optimistic Concurrency Control (OCC)     │  │
│  │ • No outbox / no event history│     │ • Transactional Outbox (event_outbox table)│  │
│  └───────────────────────────────┘     └────────────────────┬───────────────────────┘  │
└─────────────────────────────────────────────────────────────┼──────────────────────────┘
                                                              │ polls outbox
                                                              ▼
                                              ┌────────────────────────────────┐
                                              │      EventDeliveryWorker       │
                                              │ • Atomic SKIP LOCKED claims    │
                                              │ • At-least-once outbox delivery│
                                              │ • Durable DB-scheduled retries │
                                              │ • Claim-expiry crash recovery  │
                                              │ • Deduplication by event_id    │
                                              └────────────────────────────────┘
```

### 3.1 Domain Model & InvestigationState (`core/domain/`)

The core unit of state is `InvestigationState` (`core/domain/state.py`), a typed Pydantic V2 model representing the full lifecycle and findings of an incident investigation:
- **Identity & Context**: `investigation_id`, `incident_id`, `incident_dir`.
- **Status & Progression**: `status: InvestigationStatus` (`PENDING`, `RUNNING`, `COMPLETED`, `PARTIAL`, `FAILED`), `current_stage: Optional[PipelineStage]` (8 stages).
- **Concurrency & Leases**: `version: int = 1` for OCC; `lease_owner: Optional[str]`, `lease_expires_at: Optional[datetime]`.
- **Aggregated Artifacts**: `evidence: List[EvidenceItem]`, `hypotheses: List[Hypothesis]`, `verification_results: List[VerificationResult]`, `fix_proposals: List[FixProposal]`, `approvals: List[ApprovalRecord]`.
- **Audit Trails**: `transitions: List[StageTransition]` recording every stage progression with timestamps, plus cumulative token and call `telemetry`.
- **Bidirectional Serialization**: Strict `.to_dict()` and `.from_dict()` methods ensuring complete fidelity across storage layers.

### 3.2 Investigation Lifecycle & Orchestrator Responsibilities

The `IncidentOrchestrator` (`agents/orchestrator.py`) drives the 8-stage pipeline:
1. `logs`: Observational log scanning (`LogsAgent`).
2. `metrics`: Metric anomaly and spike detection (`MetricsAgent`).
3. `code`: Static code and git diff inspection (`CodeAgent`).
4. `evidence_fusion`: Deterministic cross-evidence consolidation (0 LLM calls).
5. `hypotheses`: Formulating 1–4 competing falsifiable hypotheses (`HypothesisEngine`, 1 LLM call).
6. `verification`: Deterministic falsification checks via AST/metrics/logs (`VerificationAgent`, 0 LLM calls).
7. `fix_proposals`: Synthesizing targeted unified diffs for CONFIRMED hypotheses only (`FixProposalAgent`).
8. `approvals`: Human approval recording gate (`ApprovalGate`).

**Strict Lifecycle Invariant**: At every stage transition, the orchestrator enforces:
$$\text{State Mutation} \longrightarrow \text{Durable Persistence} \longrightarrow \text{Event Publication}$$
If persistence fails, the in-memory mutation is not published and downstream stages halt. On cache hits, only `StageCached` is emitted—never `StageStarted` or `StageCompleted`.

### 3.3 Persistence Implementations & Optimistic Concurrency Control

Sentinel 2.0 provides pluggable persistence through `PersistenceRepository` (`core/persistence/repository.py`):

1. **FilesystemRepository (`core/persistence/filesystem.py`)**:
   - Atomic file persistence using temporary write files (`.tmp`) and `os.replace`.
   - Path-safety assertions blocking directory traversal, symlink escapes, benchmark test leakage, and sensitive API keys.
   - **Backend Capabilities & Boundaries**: Intended for local single-process development. Does not provide cross-process locking or OCC version checking. Does not store outbox events; reports `backend_supports_event_history = False`.

2. **PostgresRepository (`core/persistence/postgres.py`)**:
   - High-performance connection pooling via `psycopg-pool` and `psycopg 3`.
   - **Hybrid Relational/Document Storage**: Operational fields (`status`, `current_stage`, `version`, `started_at`, `lease_owner`, `lease_expires_at`) are stored in indexed relational columns of the `investigations` table, while the comprehensive domain structure resides in `state_payload JSONB`.
   - **Optimistic Concurrency Control (OCC)**: Every state update asserts `WHERE investigation_id = %s AND version = %s` while incrementing `version = version + 1`. If a concurrent worker modifies the record, zero rows are affected and a typed `ConcurrencyError` is raised immediately.
   - Reports `backend_supports_event_history = True`.

### 3.4 Transactional Outbox & Background Event Delivery

To avoid dual-write inconsistencies between database persistence and event emission:
- **Atomic Outbox Persistence**: When `PostgresRepository.save(state, events)` is called, state mutation and pending domain events are written to `investigations` and `event_outbox` (`core/persistence/sql/002_outbox_schema.sql`) inside the **same database transaction**. Duplicate event IDs are handled with `INSERT ... ON CONFLICT (event_id) DO NOTHING`, so a duplicate can never abort an otherwise valid state change.
- **Outbox Schema**: `event_outbox` captures `event_id` (VARCHAR, PRIMARY KEY), `investigation_id`, `event_type`, `payload JSONB`, `status`, `created_at`, `processed_at`, `retry_count`, and `error_message`. The additive Mission 16 migration (`003_outbox_delivery_claim.sql`) adds claim state: `claimed_by`, `claimed_at`, `claim_expires_at`, and `next_attempt_at`, plus the `idx_event_outbox_claim` index.
- **Atomic Claiming (Mission 16)**: `PostgresRepository.claim_pending(worker_id, limit, claim_ttl_seconds)` locks eligible rows in canonical `(created_at ASC, event_id ASC)` order with `SELECT ... FOR UPDATE SKIP LOCKED`, then claims exactly those rows. Concurrent worker processes therefore claim **disjoint** event sets; locks are held until commit.
- **EventDeliveryWorker (`api/event_worker/worker.py`)**: A standalone background worker runs the claim → deliver → finalise cycle. Each poll first calls `release_expired_claims()` (crash recovery), then `claim_pending()`, then delivers each event and records the outcome with `mark_processed()`, `schedule_retry()`, or `mark_failed()`. Retries use durable, database-scheduled bounded exponential backoff with full jitter — **no sleeping occurs inside the batch loop**.
- **Visibility Timeout / Crash Recovery**: Each claim carries a `claim_expires_at` (default TTL 300 s). If a worker crashes mid-delivery, `release_expired_claims()` returns the abandoned claim to `pending` so another worker can reclaim it. Completed (`processed`) and terminally `failed` events are never reclaimed.
- **Delivery Guarantee**: durable, concurrency-safe claims with **at-least-once** delivery. Because the destination is an in-process `EventBus`, exactly-once **external** delivery is **not** claimed; consumers must be idempotent and key on `event_id`.
- **Observational query**: `fetch_pending()` remains available for auditing and event-history reads but does **not** claim or mutate events; it must not drive delivery.

### 3.5 Execution Leasing & Crash Recovery

To prevent multiple server workers from executing or resuming the same investigation simultaneously:
- **Lease Attributes**: `lease_owner` (unique worker/instance token) and `lease_expires_at` (UTC expiry timestamp).
- **Lease Acquisition & Renewal**: Workers acquire leases with a configurable TTL (e.g., 300 seconds). In PostgreSQL, acquisition is guarded by OCC:
  ```sql
  UPDATE investigations
  SET lease_owner = %s, lease_expires_at = %s, version = version + 1
  WHERE investigation_id = %s AND version = %s
    AND (lease_expires_at IS NULL OR lease_expires_at < NOW())
  ```
- **Active Lease Protection**: While `is_lease_active()` evaluates to true, competing requests to resume or acquire receive `409 Conflict`.
- **Crash Recovery**: If a worker process terminates abruptly while an investigation is `RUNNING`, the lease naturally expires once `now >= lease_expires_at`. Subsequent workers or API resume requests detect that the lease is expired, claim ownership via OCC, restore the persisted state, and resume execution from the first uncompleted pipeline stage without re-running finished stages.

### 3.6 HTTP API Architecture & Route Contracts

The Sentinel 2.0 API is built on Starlette and served via Uvicorn (`api/app.py`, `api/routes.py`, `api/models.py`):
- `GET /health`: Returns the allowlisted liveness payload only — `{status, service, version}` (`status: "ok"`, `service: "sentinel"`, `version: "2.0"`). It does not report the persistence backend or outbox depth.
- `GET /ready`: Operational **readiness** probe (Mission 21). Runs a real, read-only persistence check (`PersistenceRepository.probe()`) and returns `200` with `{status: "ready", checks: {persistence: "ok"}}` when the backend answers within `SENTINEL_READINESS_TIMEOUT_SECONDS` (default `2.0`), otherwise `503` with `{status: "not_ready", checks: {persistence: "unavailable"}}`. The body is a fixed allowlist — exception messages, paths, credentials, DSNs and connection details are never exposed. Safe methods (`GET`, `HEAD`, and `OPTIONS`) remain exempt from authentication under read protection; non-safe methods remain protected when authentication is enabled (see *Readiness Probe Semantics* below). The trailing-slash spelling `GET /ready/` is treated identically by the authentication guard (Mission 23), so the `307` redirect Starlette issues for it is never answered by the guard as `401` first.
- `POST /incidents`: Opt-in, disabled-by-default ingestion of a JSON-inline incident bundle (`agents/bundle_ingest.py`; Mission 19 — see §4.8). Returns `201 Created` with `{incident_id, bundle_path, evidence_sources}` and a `Location` header. Replacement is unsupported (`overwrite=true` → `409 overwrite_not_supported`). Never starts an investigation.
- `POST /investigations`: Initiates an investigation given an `incident_id`. Validates input paths.
  - **Synchronous Mode (Default)**: Blocks until pipeline completes, returning `200 OK` with full investigation state.
  - **Asynchronous Mode (`Prefer: respond-async` or `?async=true`)**: Validates input, persists initial `RUNNING` state with lease, schedules execution in a background task, and returns `202 Accepted` with `AcceptedInvestigationResponse` (`investigation_id`, `status: RUNNING`, `message`, `status_url`, `events_url`) and `Location` header.
- `GET /investigations`: Returns `{investigations: [...]}` — every stored investigation ID via `repository.list()`. No pagination or status filtering is implemented (`limit`/`offset` are ignored).
- `GET /investigations/{id}`: Retrieves complete state and summary for a single investigation (`200 OK` or `404 Not Found`). Immediately queryable following 202 acceptance.
- `POST /investigations/{id}/resume`: Re-enters an interrupted or incomplete investigation (`PENDING`, `PARTIAL`, `FAILED`, or `RUNNING` with an expired lease). Rejects active unexpired leases with `409 Conflict`.
  - Supports synchronous execution (`200 OK`) and opt-in async execution (`202 Accepted` with `Prefer: respond-async` or `?async=true`).
- `POST /investigations/{id}/approval`: Records a human decision. The strict request body is `{proposal_id, decision, reviewer, notes?}`; `decision` accepts `approved` or `rejected`, and unknown fields are rejected (`400`). `proposal_id` values come from `GET /investigations/{id}/result`.
  > **Crucial Safety Rule**: Approval records the human decision in `ApprovalRecord` **ONLY**. It **NEVER** applies code patches to disk or modifies git state.
- `GET /investigations/{id}/events`: Content-negotiated event retrieval endpoint supporting JSON snapshots and live SSE streaming.
- `GET /investigations/{id}/result`: Read-only, allowlisted projection of the investigation's diagnosis (`200 OK` or `404 Not Found`). Returns hypotheses (IDs, claims, linked `evidence_ids`, verdicts), evidence (IDs, descriptions/excerpts, `file:line` references), verification results (overall verdict plus per-check `PASS`/`FAIL`/`INCONCLUSIVE` outcomes and source references) and fix proposals (IDs, summary, rationale, unified-diff `patch`, risks, rollback plan). Incomplete or in-progress investigations return empty sections with `result_available: false`; the internal state payload, raw stage outputs, `before`/`after` file bodies and `metadata` are never returned.
  - The returned `proposal_id` values are interoperable with `POST /investigations/{id}/approval`.
- `POST /knowledge/search`: Owner-scoped hybrid knowledge retrieval (Mission 29.5.1). Authenticated callers only; the request body is `{query, top_k?}` (`top_k` 1–20, default 5) and unknown fields — including any owner identifier — are rejected. Returns `KnowledgeSearchResponse` (`query`, `hits`, `semantic_count`, `keyword_count`); each hit carries chunk content, rank/RRF score, per-arm semantic/keyword scores, heading/line provenance and approved GitHub provenance fields. Owner and active-source filtering happen inside SQL; stale/deleted sources are never returned. Available only on the PostgreSQL backend (`503 knowledge_unavailable` otherwise). Retrieved chunks are **untrusted reference documentation — never incident evidence**: they receive no `EV-*` identifiers, never satisfy deterministic verification, and are not attached to investigations by this endpoint.

#### Readiness Probe Semantics (Mission 21)

`GET /ready` separates **liveness** (`/health`, a static always-200 payload) from **readiness** (does
the persistence dependency actually answer?).

- **Read-only probe**: `PersistenceRepository.probe()` is a new non-abstract method whose default
  implementation calls `self.list()`. `PostgresRepository` overrides it with a lightweight `SELECT 1`
  that acquires a pooled connection under a bounded acquisition timeout and pins the statement with a
  transaction-scoped `SET LOCAL statement_timeout`. The probe never mutates state, starts no
  investigation, and makes no LLM call.
- **Bounded, fail-fast admission**: probes execute on a dedicated module-level
  `ThreadPoolExecutor(max_workers=2, thread_name_prefix="sentinel-ready")` guarded by a non-blocking
  `BoundedSemaphore(2)`. Requests beyond that capacity are rejected immediately with the standard
  `503` body instead of being queued, so the executor's internal queue can never grow unbounded.
- **Slot retention on timeout**: the admission slot is released by a `Future` done-callback, i.e. when
  the underlying operation **actually finishes** — not when the HTTP response deadline expires.
  Abandoned work therefore stays bounded by the fixed capacity. This deliberately avoids an AnyIO
  `CapacityLimiter`, which would release its token as soon as the waiting coroutine is cancelled
  while the worker thread keeps running.
- **Deadline**: `SENTINEL_READINESS_TIMEOUT_SECONDS` (default `2.0`) bounds the *HTTP response*.
  Absent, empty, non-numeric, non-finite, zero or negative values fall back to `2.0`; valid positive
  values are capped at `30.0` seconds so one request cannot pin a slot indefinitely. The deadline
  does not cancel the underlying call.
- **Executor ownership & non-blocking shutdown (Mission 23)**: the readiness executor is **owned by
  the application instance** and is created and released within the Starlette `lifespan`. On shutdown
  it is torn down with `executor.shutdown(wait=False, cancel_futures=False)`, so a probe that has
  outlived its deadline — and is therefore still occupying a slot — cannot block process exit. The
  executor is only closed when the application owns it, mirroring the owned-pool rule.
- **Honest limitation**: the deadline bounds the response, not necessarily the lifetime of a blocked
  filesystem syscall or a stalled PostgreSQL operation — neither the default probe nor the
  `PostgresRepository` override can strictly bound every such operation. That work is not strictly
  cancellable and can outlive the deadline, but it remains constrained by the readiness admission
  capacity (two slots).

#### Asynchronous Dispatch Lifecycle & Limitations
1. **Durable Ownership & Persistence Pre-Condition (Before `202 Accepted`)**:
   - **Async Creation**: Sentinel atomically registers a process-local slot, generates a unique worker identifier (`worker_id`), acquires an execution lease on `initial_state`, and durably persists `status = RUNNING` before returning `202 Accepted`. The exact same `worker_id` is passed directly to the background `IncidentOrchestrator`, ensuring continuous agreement across persisted lease, active registry, and executing worker with zero handoff race window.
   - **Async Resume**: Sentinel validates resumability, acquires durable execution ownership in the repository under PostgreSQL optimistic concurrency control (OCC via `version` token assertion), transitions state to `RUNNING`, and saves the updated lease before returning `202 Accepted`. Competing resume requests across processes on PostgreSQL encounter `ConcurrencyError` and return `409 Conflict`, never `202`. If persistence or lease acquisition fails, the process-local registry slot is immediately cleared and an error response (`409`, `503`, or `500`) is returned.
   - **Immediate Queryability & Streaming**: Because durable ownership and state are committed before the response, clients can immediately query `status_url` (`GET /investigations/{id}`) and connect to `events_url` (`GET /investigations/{id}/events` via SSE) without race conditions.
2. **Background Execution**: Investigation work executes via Starlette `BackgroundTask` running within the server thread pool under the matching worker ID, preserving all previously completed stages. Process-local registry slots are released in a strict `finally` block upon completion or failure.
3. **Failure State Transition**: Unhandled exceptions in background tasks persist `status = FAILED` and release the execution lease, preventing orphaned `RUNNING` states.
4. **Process-Exit Boundary & Backend Concurrency Guarantees**:
   - In-process background tasks do not constitute an external distributed task queue. If the API process terminates unexpectedly during execution, the investigation lease naturally expires after its TTL (default 300s). Once expired, the investigation can be safely resumed via `POST /investigations/{id}/resume`.
   - **PostgreSQL**: Guarantees cross-process mutual exclusion via row-level locks and OCC `version` increments on lease acquisition and state save.
   - **Filesystem**: Guarantees atomic file writes and in-process mutual exclusion via threading locks, but cannot provide cross-process OCC race protection.

### 3.7 JSON Event History Snapshot & Live SSE Streaming

The event history endpoint (`GET /investigations/{id}/events`) provides two distinct modes based on the `Accept` header:

#### 1. JSON History Snapshot (`Accept: application/json`)
- Returns `InvestigationEventsResponse`: `investigation_id`, `total_events`, `backend_supports_event_history`, and `events: [...]`.
- On PostgreSQL, queries all events from `event_outbox` in deterministic order: `(created_at ASC, event_id ASC)`.
- On Filesystem, returns `200 OK` with `backend_supports_event_history: false` and an empty event array, truthfully reflecting that filesystem storage lacks a durable event log.
- **Timestamp monotonicity (Mission 23)**: `created_at` is generated by `core/events/base.py::_utcnow_iso()` and is now **strictly increasing within a single process** (a module-level lock nudges the timestamp by 1 µs when the wall clock has not advanced). This removes the Windows ~15.6 ms clock-resolution flake that produced identical timestamps for back-to-back events. The guarantee is **process-local only** — it is *not* globally monotonic across multiple processes, and no cross-process ordering claim is made. `event_id` remains the deterministic tie-break, so `(created_at ASC, event_id ASC)` stays a total order but simultaneous cross-process events are ordered arbitrarily. No schema change was required.

#### 2. Live Server-Sent Events (SSE) (`Accept: text/event-stream`)
- Emits real-time SSE frames using Starlette `StreamingResponse`.
- **Frame Format**:
  ```
  id: evt_01J9X...
  event: StageCompleted
  data: {"event_id": "evt_...", "stage": "verification", ...}
  ```
- **Cursor Ordering & Pagination**: Clients provide a cursor via `Last-Event-ID` header or `?last_event_id` query parameter. Cursors are resolved against persisted history. If an unresolvable cursor is supplied, the server does not fail with HTTP 400; instead, it returns HTTP 200, emits an informative SSE comment notice (`: notice: cursor '{last_event_id}' could not be resolved; delivering from beginning\n\n`), and restarts delivery from the beginning so that no events are omitted.
- Keyset pagination strictly guarantees `(created_at ASC, event_id ASC)` ordering across 200-event chunks without in-memory buffering or duplicate delivery.
- **Off-loop repository reads (Mission 23)**: all synchronous repository calls in the stream generator (`list_events` for the initial/next keyset page and `load` for the terminal-state drain) run via `await asyncio.to_thread(...)`. As an `async def` generator, the stream would otherwise execute blocking database I/O directly on the event loop, delaying keepalives for **every** connected client and stalling lifespan shutdown behind a slow query. **Honest limitation**: `asyncio.to_thread` uses the loop's shared default executor (`min(32, cpu_count + 4)`), so under heavy concurrent streaming the reads compete with other off-loaded work; a dedicated executor is deferred until a measured need exists.
- **Live Polling & Reconnection**: After historical events are caught up, the generator polls for new events at `poll_interval` (default 0.5s). Periodic keepalives (`: keep-alive\n\n`) prevent proxy timeouts.
- **Terminal Draining**: When an investigation reaches a terminal state (`COMPLETED`, `FAILED`, `PARTIAL`), the stream drains all pending persisted events before closing the connection cleanly. No synthetic `event: done` frame is emitted; the stream is concluded cleanly after delivering all persisted domain events.
- **Disconnect Safety**: Regularly checks client socket connection (`request.is_disconnected()`) to abort generator loops without leaking database pool connections.

### 3.8 Process-Local vs. Durable Behaviour Matrix

| Capability | Filesystem Backend (`SENTINEL_PERSISTENCE_BACKEND=filesystem`) | PostgreSQL Backend (`SENTINEL_PERSISTENCE_BACKEND=postgres`) |
|---|---|---|
| **Storage Substrate** | Local JSON files in `.sentinel/` | PostgreSQL 16 `investigations` & `event_outbox` |
| **Concurrency Safety** | Process-local file operations only | Transactional Optimistic Concurrency Control (`version`) |
| **Multi-Worker API** | Unsafe (risk of overwritten state files) | Safe (OCC blocks conflicting concurrent writes) |
| **Execution Leases** | Memory/file level; no distributed lock | Atomic OCC lease claims with lease expiry recovery |
| **Event Outbox** | Not supported | Transactional atomic state + event insertion |
| **Event Delivery Worker**| In-memory direct publish only | Dedicated background worker: atomic multi-worker claims, durable DB-scheduled retry backoff, claim-expiry crash recovery (Mission 16) |
| **Event History API** | `backend_supports_event_history = false` | Fully supported via durable `event_outbox` queries |
| **Event Timestamp Ordering** | Strictly increasing within a process (Mission 23); no cross-process guarantee | Strictly increasing within a process (Mission 23); durable total order is `(created_at ASC, event_id ASC)` with cross-process ties broken by `event_id` |
| **SSE Streaming** | Streams in-memory events during active run | Replays durable history + live streams from outbox |
| **Crash Recovery** | Manual resume; risk of unexpired lease block | Automatic crash recovery after TTL expiry via OCC |

---

## 4. CI/CD Architecture (Mission 14 Phase 4)

### 4.1 GitHub Actions Workflow

The `.github/workflows/ci.yml` workflow runs on every push to `main` and every pull request. It enforces both offline correctness and live PostgreSQL integration.

```
┌────────────────────────────────────────────────────────────────┐
│  Push / Pull Request                                           │
└───────────────────────┬────────────────────────────────────────┘
                        │
          ┌─────────────┴──────────────┐
          │                            │
          ▼                            ▼
┌─────────────────┐          ┌─────────────────────────────┐
│  offline job    │          │  postgres job               │
│  (ubuntu)       │          │  (ubuntu + postgres:16)     │
│                 │          │                             │
│  pip install    │          │  pip install                │
│  pytest         │          │  wait for pg_isready        │
│  (no DB)        │          │  schema apply (CLI)         │
│  validate_inc.  │          │  schema verify (CLI)        │
│  git diff       │          │  pytest (full suite + DB)   │
│  --check        │          │  assert skips ≤ 2           │
│                 │          │  validate_incidents.py      │
│  Verified:      │          │  git diff --check           │
│  654p, 4s, 1w   │          │                             │
└─────────────────┘          │  Verified (Linux + PG):     │
                             │  743 passed, 0 skipped      │
                             └─────────────────────────────┘
```

**Key properties:**
- **Truthful**: The `postgres` job fails if more than 2 tests skip on Linux CI; this enforces that PostgreSQL integration tests actually execute rather than silently skip. Skip count is parsed from `--junitxml` output — no redundant second test run.
- **Schema ownership**: The CI runner invokes `python -m core.persistence.schema apply` (not Docker entrypoint scripts), ensuring the same authoritative migration runner is used in CI and locally.
- **Offline exclusions**: The `offline` job excludes exactly four PostgreSQL-only modules. `test_persistence_contract.py` is intentionally **not** excluded because it contains only offline `TestFilesystemRepositoryContract` tests with no database dependency. `tests/test_pg_retry.py` is also **not** excluded: its 21 offline retry/wiring tests run in the offline job, while its 4 live integration tests skip gracefully and execute in the `postgres` job.
- **Symlink note**: The 2 Windows-symlink tests use a runtime probe (`_can_symlink()`) that attempts `Path.symlink_to()` in a temp directory. On Linux this succeeds without elevated privileges, so both tests execute and pass. Expected skip count on the `postgres` CI job: 0, with ≤2 as a conservative margin.
- **Mission 16 test delta (verified)**: The 4 new offline worker tests raise the `offline` job to 654 passed / 4 skipped, and the 6 new live outbox tests raise the `postgres` job to 743 passed / 0 skipped — both confirmed in [run 39277794918](https://github.com/groot34/sentinel/actions/runs/39277794918) (commit `aba70e1`); the diagram above shows that verified Mission 16 run.
- **Meaningful `git diff --check`**: Uses `fetch-depth: 0` so full history is available for PR base SHAs and HEAD~1 on pushes. On push events, checks `HEAD~1..HEAD`. On pull-request events, checks `${{ github.event.pull_request.base.sha }}...HEAD`. This validates the whitespace hygiene of actual committed changes, not just the always-clean CI working tree.

### 4.2 Schema Migration CLI

The authoritative migration runner (`core.persistence.schema`) has three sub-commands used in CI and locally:

| Command | Action |
|---|---|
| `python -m core.persistence.schema apply --url <url>` | Discover and apply pending migrations; verify schema on completion |
| `python -m core.persistence.schema verify --url <url>` | Verify all required tables, columns, and operational indexes |
| `python -m core.persistence.schema status --url <url>` | List applied migration versions from `schema_migrations` table |

### 4.3 Developer Workflow (Makefile Targets)

| Target | Command | Description |
|---|---|---|
| `make db-up` | `docker compose up -d postgres` + health poll | Start PostgreSQL 16 container |
| `make db-down` | `docker compose stop postgres` | Stop container; volume preserved |
| `make db-migrate` | `schema apply` + `schema verify` | Bootstrap or migrate schema |
| `make db-status` | `schema status` | Show applied migration versions |
| `make test-postgres` | `pytest` on 6 PG test modules | Run live integration tests only |
| `make test-all` | Full `pytest` + incident validation | Complete suite with PostgreSQL |
| `make test` | `pytest tests/` | Standard offline unit suite |

### 4.4 Transient PostgreSQL Failure Recovery (Mission 15)

**Retry boundary**: retry is applied only inside `PostgresRepository.save()` — the
single method that wraps **one complete transaction** (row lock
`SELECT ... FOR UPDATE`, state write, and atomic outbox inserts). The extracted
`_save_transaction()` performs only database work, so re-running the whole
transaction cannot repeat external side effects. No generic retry wrapper is
applied to arbitrary repository methods.

| Error | SQLSTATE | Behaviour |
|---|---|---|
| `serialization_failure` | `40001` | Retried — entire transaction, fresh connection per attempt |
| `deadlock_detected` | `40P01` | Retried — the whole transaction is re-run from a fresh connection, so safe here |
| OCC conflict (`ConcurrencyError`) | — | **Never retried**; propagates as `409 Conflict` |
| Constraint violations | `23505`/`23503`/… | **Never retried**; wrapped as `PersistenceError` |
| Validation / safety failures | — | **Never retried** |

**Isolation caveat**: Sentinel sets no explicit isolation level, so the server
default (**READ COMMITTED**) applies. Under READ COMMITTED, `40001` is not
naturally produced by row-lock contention (which surfaces as OCC
`ConcurrencyError`); `40P01` deadlocks can occur. This module therefore does not
claim serialisable isolation or phantom-read prevention — an explicit
`SERIALIZABLE` level was deliberately not introduced.

**Configuration (conservative defaults)**:

| Env var | Default | Meaning |
|---|---|---|
| `SENTINEL_PG_RETRY_MAX_ATTEMPTS` | `5` | Total attempts (≥ 1) |
| `SENTINEL_PG_RETRY_BASE_DELAY` | `0.05` s | Exponential backoff base |
| `SENTINEL_PG_RETRY_MAX_DELAY` | `1.0` s | Backoff ceiling (≤ 30 s) |

Backoff is exponential with full jitter (uniform in `[0, ceiling]`), bounded by
`max_delay_seconds`, to avoid synchronized retry storms. Malformed/out-of-range
env values are clamped, never crash repository construction.

**State integrity across attempts**: each attempt restores `state.version` to the
captured entry version before acquiring the lock, so retries never
double-increment the OCC token; outbox events are inserted only within the
committed attempt, so no duplicate events are persisted.

**Exhaustion**: when the budget is exhausted, `RetryExhaustedError` (subclass of
`PersistenceError`) is raised, chaining the last transient error. The existing API
handler maps it to **`503 persistence_unavailable`**. The in-memory state version
is restored on exhaustion.

**Testing seam**: because READ COMMITTED does not naturally emit `40001`, a
deterministic, test-only fault-injection seam
(`core.persistence.retry.inject_transient_fault`) raises synthetic
`SerializationFailure` at the transaction boundary. It is activated only by test
code; no hook is installed in production, so `maybe_inject_fault` is a no-op there.

> **Status**: Implemented and validated. The 21 offline retry tests pass locally;
> the 4 live PostgreSQL 16 integration tests executed and passed in CI's `postgres`
> job ([run 39048469043](https://github.com/groot34/sentinel/actions/runs/39048469043),
> commit `fa4f1c7` — 733 passed, 0 skipped). Live validation was performed in CI only
> (no local PostgreSQL instance was available).

### 4.5 Concurrent & Crash-Safe Outbox Delivery (Mission 16)

**Problem addressed**: the pre-Mission-16 worker read pending rows (a
non-claiming `SELECT`) and then delivered them. Two worker processes could read
the same batch, failed deliveries slept in-process (losing retry timing on
restart), and a swallowed `UniqueViolation` left the transaction aborted so a
valid state change could not commit.

**Schema** — `core/persistence/sql/003_outbox_delivery_claim.sql` (additive and
idempotent; `ADD COLUMN IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`):

| Column | Type | Purpose |
|---|---|---|
| `claimed_by` | `VARCHAR(128)` | Worker identity holding the current claim |
| `claimed_at` | `TIMESTAMPTZ` | When the claim was taken |
| `claim_expires_at` | `TIMESTAMPTZ` | Visibility timeout for the claim |
| `next_attempt_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | Earliest claimable time (durable retry scheduling) |

Plus index `idx_event_outbox_claim (status, next_attempt_at, created_at)`.

**Atomic claiming** — `PostgresRepository.claim_pending()`:

1. `SELECT event_id ... WHERE status = 'pending' AND next_attempt_at <= NOW() ORDER BY created_at ASC, event_id ASC LIMIT %s FOR UPDATE SKIP LOCKED`.
2. `UPDATE event_outbox SET status = 'processing', claimed_by = …, claimed_at = NOW(), claim_expires_at = NOW() + make_interval(secs => %s) WHERE event_id = ANY(%s::text[]) RETURNING …`.

`FOR UPDATE SKIP LOCKED` makes concurrent claimers skip rows locked by another
in-flight claim, so two workers never own the same event. `UPDATE ... RETURNING`
does **not** guarantee row order, so the deterministic `(created_at, event_id)`
order is restored from the locked id list.

**Durable retry & crash recovery** — `schedule_retry()` persists
`next_attempt_at`, increments `retry_count`, records `error_message`, and clears
the claim; `release_expired_claims()` returns claims past `claim_expires_at` to
`pending`. `mark_processed()` / `mark_failed()` clear the claim. The worker never
sleeps inside the batch loop; backoff is bounded exponential with full jitter
(defaults `base=2.0s`, `max=60.0s`), computed from an injectable clock and rng.

**Guarantee** — durable, concurrency-safe claims with **at-least-once** delivery.
Because the destination is an in-process `EventBus`, exactly-once **external**
delivery is **not** claimed; consumers must be idempotent and key on `event_id`.

**Tests** — 4 new offline worker tests (`tests/test_event_worker.py`, now 11) and
6 new live PostgreSQL integration tests (`tests/test_outbox.py`): disjoint
concurrent claims, stale-claim recovery, future-retry and completed-event
exclusion, deterministic ordering for tied timestamps, duplicate-ID
non-abortion, and terminal failure retention.

> **Status**: validated. GitHub Actions [run 39277794918](https://github.com/groot34/sentinel/actions/runs/39277794918)
> (commit `aba70e1`) passed both jobs — `offline` 654 passed / 4 skipped / 1 warning and
> `postgres` (PostgreSQL 16) 743 passed / 0 skipped / 3 warnings (`Total skipped: 0`), so all
> 6 live outbox tests executed; migrations `001`–`003` applied and schema verification passed;
> incident validation 51/51 in both jobs. Locally (Windows, no database): full suite 695 passed /
> 48 skipped / 1 warning; offline-job subset 652 passed / 6 skipped; incident validation 51/51.

### 4.6 Investigation Result Projection (Mission 17)

**Problem addressed**: `GET /investigations/{id}` is a control-plane view — it returns lifecycle and stage summaries but deliberately omits the diagnosis. Before Mission 17 there was no read-only way for an API consumer to retrieve the hypotheses, evidence, verification checks, and fix proposals that the pipeline had already produced.

**Endpoint** — `GET /investigations/{id}/result` returns `200 OK` with an allowlisted projection; `400` invalid id, `404` not found, `503` repository unavailable.

**Response** — `InvestigationResultResponse`:

| Field | Contents |
|---|---|
| `investigation_id`, `status`, `current_stage`, `completed_at` | Envelope |
| `result_available` | `true` when any of the four sections below is populated |
| `hypotheses` | `hypothesis_id`, `claim`, `evidence_ids`, `verdict` (joined from verification; `null` before verification), `supporting_reasoning`, `falsification_criteria`, `verification_plan` |
| `evidence` | `evidence_id`, `source`, `type`, `reference` (incident-relative `file:line`), `description`, `excerpt`, `timestamp`, `interpretation`, `metric`, `value` |
| `verification` | per-hypothesis `verdict`, `confidence`, `reasoning`, and `checks` (`check_id`, `description`, `result` = `PASS`/`FAIL`/`INCONCLUSIVE`, `reference`, `detail`) |
| `proposals` | `proposal_id`, `hypothesis_id`, `status`, `summary`, `rationale`, unified-diff `patch`, `expected_effect`, `risks`, `validation_plan`, `rollback_plan`, `evidence_ids`, `changes` (`file`, `description`, `start_line`, `end_line`), `human_approval_notice` |

**Projection rules**:
1. Hypotheses, evidence, and proposals are read from their persisted state collections; verification outcomes are read from `stages["verification"].output` — the only persisted representation that retains each check's discrete `result` and `reference`.
2. Seven `ConfigDict(extra="forbid")` Pydantic models in `api/models.py` form a strict allowlist; the raw state payload, stage outputs, `metadata`, secrets, and `before`/`after` file bodies are never returned.
3. `reference` is emitted **verbatim** (incident-relative); only free-form check `detail` passes through `sanitize_error_message()`.
4. Absent/partial/malformed input yields empty lists or `None` rather than a fabricated value or a `500`.

**Boundary** — strictly read-only: the handler calls `repository.load()` only, never mutates state, and never applies patches. Returned `proposal_id` values are accepted directly by `POST /investigations/{id}/approval`.

**Backend scope** — backend-agnostic: both `FilesystemRepository` and `PostgresRepository` reconstruct `InvestigationState` via `from_dict()`, so the projection reads an identical shape.

**Tests** — 12 tests in `tests/test_investigation_result_api.py` driving the real `create_app()` app via `TestClient`.

> **Status**: implementation complete, validated in CI. Locally (Windows, no database):
> `tests/test_investigation_result_api.py` 12 passed; full offline suite 707 passed / 48 skipped /
> 1 warning (755 collected); incident validation 51/51; `git diff --check` clean. Missions 17–18 are
> green in GitHub Actions [run 39635055973](https://github.com/groot34/sentinel/actions/runs/39635055973)
> (commit `07a72d5`, `postgres` 853 passed / 0 skipped). The PostgreSQL path was **not** exercised
> locally (Docker unavailable) — the backend-agnostic claim rests on code inspection.

### 4.7 Incident Bundle Contract & Preflight Validation (Mission 18)

**Problem addressed**: the shape of an "incident bundle" was implicit — scattered across agent
defaults (`DEFAULT_RELATIVE_LOG`, `DEFAULT_RELATIVE_METRICS`, `DIFF_PATH`, `SERVICE_DIR`) and the
`agents/metric_tools.py` docstring. An invalid bundle was only discovered once a stage ran, i.e.
after Groq credits had been spent.

**Component** — `agents/bundle_validator.py`: a deterministic, read-only validator that owns the
contract. Zero LLM calls, no new dependencies, no infrastructure. It opens only
`logs/application.log` and `metrics/metrics.csv` by canonical relative path; it never enumerates
the bundle and never opens `ground_truth.md`, `results_baseline.csv`, or `baseline_summary.json`.

| Entry | Required | Notes |
|---|---|---|
| incident directory (named `<incident_id>`) | **yes** | the only required entry |
| `logs/application.log` | no | log evidence; Unicode-tolerant (`errors="ignore"`) |
| `metrics/metrics.csv` | no | wide CSV; header + `timestamp` column (ISO-8601 UTC ending in `Z`, e.g. `2026-08-28T14:00:00Z`) + numeric columns |
| `git_diff.patch` | no | unified diff evidence |
| `service/` | no | Python source tree (`tests/`, `__pycache__`, `.pytest_cache` skipped) |
| `docker-compose.yml` | no | deployment context; not evidence on its own |
| `ground_truth.md` | evaluation only | never read at runtime |

**Fatal vs. partial** — the pipeline is designed for partial evidence, so *no* evidence source is
individually mandatory. Fatal: a nonexistent path (`FileNotFoundError`), a non-directory path
(`NotADirectoryError`), an invalid or mismatched incident ID, a symlinked bundle or an entry
symlink escaping the root, an entry whose type contradicts the contract, a declared channel
directory (`logs/`, `metrics/`) whose expected file is absent, a present-but-empty or
malformed `metrics/metrics.csv`, and a present-but-invalid metrics timestamp
(`metrics_timestamp_invalid` — a `timestamp` value that is not an ISO-8601 UTC instant ending in
`Z`, matching the documented contract and every fixture). Not fatal (warnings): an absent evidence
source, an empty log file (`empty_log_file`), and a bundle with no evidence at all
(`no_evidence_sources`).

**Read isolation & containment ordering** — containment is verified *before* any evidence file is
opened: a canonical evidence path (`logs/application.log` or `metrics/metrics.csv`) that resolves
outside the bundle root is reported as `bundle_escapes_root` but is never read or parsed, so
escaped cell content cannot leak into a `400` detail. *Residual limitation (accepted):* the bundle
is validated before the pipeline re-reads it, so a symlink swapped in between the preflight check
and the read is not re-checked — a narrow TOCTOU window that is documented rather than closed by
architectural change.

**Results** — `validate_incident_bundle(incident_dir, expected_id=None)` returns a frozen
`BundleValidationResult` (never raises for content problems) carrying `evidence_sources` and
severity-tagged `BundleIssue`s with stable codes and actionable `path: detail` messages.
`require_valid_incident_bundle(...)` raises `FileNotFoundError` / `NotADirectoryError` /
`InvalidIncidentBundleError`. A CLI (`python -m agents.bundle_validator <dir> [--incident-id ID]`)
exits `0` for valid and `1` for invalid.

**Where it runs** — `IncidentOrchestrator._validate_incident_dir()` invokes
`require_valid_incident_bundle()` at the top of both `investigate()` and `resume()`, before
`_run_pipeline()` and therefore before the first stage — so no LLM client is constructed and no
Groq call is made for an invalid bundle. `api/errors.py` maps `InvalidIncidentBundleError` to
`400 invalid_incident_bundle` (registered in `api/app.py`; Starlette resolves the most specific
handler by MRO, so it wins over the `Exception` catch-all). The existing path-containment checks
in `api/routes.py` (resolved parent must be the incident root, directory name must equal the ID,
symlinked bundle dirs rejected) are unchanged and run before the orchestrator is called.

**Compatibility** — the canonical 10 fixtures report exactly
`("logs/application.log", "metrics/metrics.csv", "git_diff.patch", "service")` and zero warnings.
Legacy/partial fixtures remain valid: empty incident directories, bundles with only
`logs.txt`/`metrics.json`/`diff.patch`, and minimal `logs/`+`metrics/` bundles all pass. The
GitHub Actions `python tests/validate_incidents.py` suite is unaffected (it still requires
`ground_truth.md` for *evaluation*, a separate concern from the runtime contract).

**Tests** — 98 tests in `tests/test_bundle_validator.py` covering the 8 required categories: valid
canonical bundles, missing required files, empty/malformed files, legitimate partial-evidence
bundles, invalid IDs and path traversal, actionable error messages, validation-before-LLM
(asserting `get_llm_client` is never called), and no source mutation / no `ground_truth.md`
access. Additional coverage enforces the metrics timestamp contract (valid `Z`-form, fractional
seconds, malformed and offset/date-only edge cases) and file-symlink escapes for both
`logs/application.log` and `metrics/metrics.csv` — including a file-open trace proving escaped
content is never read.

> **Status**: implementation complete, validated in CI. Locally (Windows, no database):
> `tests/test_bundle_validator.py` 92 passed / 6 skipped (symlinks), incident validation 51/51,
> `git diff --check` clean. Mission 18 is green in GitHub Actions
> [run 39635055973](https://github.com/groot34/sentinel/actions/runs/39635055973) (commit `07a72d5`);
> Mission 19 is green in [run 42043017041](https://github.com/groot34/sentinel/actions/runs/42043017041).
> PostgreSQL was not exercised locally.

### 4.8 Safe Incident Bundle Ingestion (Mission 19)

**Problem addressed**: the API could only accept an incident by `incident_id` and resolved it under
the server's incident root, so a client needed direct write access to the server filesystem before
any investigation could start. Mission 19 adds `POST /incidents`, letting a client submit a
**text-only** bundle as JSON-inline content.

**Component** — `agents/bundle_ingest.py` owns the whole flow (limits, path policy, strict JSON
decoding, staging, and publishing) so the route holds no filesystem logic. Request/response schemas
are `IncidentBundleIngestRequest` / `IncidentBundleIngestResponse` in `api/models.py`.

**Opt-in, disabled by default** — `SENTINEL_ALLOW_INCIDENT_INGESTION` (read by
`ingestion_enabled()`, mirroring the `SENTINEL_PERSISTENCE_BACKEND` convention) must be a truthy
token (`1`/`true`/`yes`/`on`); `create_app(ingestion_enabled=...)` overrides it for tests. When
disabled the route returns `404 ingestion_disabled` **before touching the filesystem**. Enabling it
adds **no** authentication: it is intended for trusted/local deployments and the default bind
address is `127.0.0.1`.

**Request contract** — a strict Pydantic model (`extra="forbid"`): `incident_id` (canonical ID
rules, shared with `POST /investigations`), `files` (non-empty object of relative POSIX path →
UTF-8 string), and an optional boolean `overwrite` that must be omitted or `false` — `true` is
rejected (see *Overwrite is unsupported* below). The body is decoded by
`parse_json_object_strict()`, whose `object_pairs_hook` rejects duplicate object keys.

**Path policy** — an allowlist (`validate_bundle_relative_path()`): exactly `logs/application.log`,
`metrics/metrics.csv`, `git_diff.patch`, `docker-compose.yml`, and any file beneath `service/`.
Rejected: non-strings, empty paths, NUL bytes, backslashes, Windows drive prefixes, absolute paths,
empty/`.`/`..` segments, paths over 512 chars or deeper than 16 segments, reserved evaluation
artefacts (`ground_truth.md`, `ground_truth.json`, `results_baseline.csv`, `baseline_summary.json`),
and anything off the allowlist.

**Resource limits** — `IngestionLimits` read from the environment with documented defaults: 200
files, 2 MiB per file, 20 MiB total, and a 24 MiB raw request-body cap (headroom for JSON
overhead). Bytes are counted over UTF-8-encoded content, **before** any staging file is created.
The route enforces the raw body cap **while the body is read**: `_read_body_within_limit()` consumes
`request.stream()` chunk by chunk and aborts as soon as the running total exceeds the limit, so an
oversized request is never fully buffered or parsed. `Content-Length`, when present, is only an
early hint (a declared value over the cap is rejected up front and a malformed one as `400`); it is
never trusted as the enforcement mechanism, because it may be absent, chunked, or understated.
Exceeding any limit yields `413 payload_too_large`.

**Safe atomic staging & publication** — `ingest_incident_bundle()` validates the submission first,
reserves the incident ID against concurrent same-ID ingestion (`_INFLIGHT_IDS`), and creates a unique
`.ingest-*` staging container inside the incident root. Files are written as regular UTF-8 text with
exclusive-create semantics (`open(..., "x")`) after a resolved-containment check against the staging
root, so client paths and symlinks are never followed. The staged bundle must pass
`require_valid_incident_bundle(staged_root, expected_id=incident_id)` (§4.7) before publication. Any
failure (path, limit, validation, or write) removes the staging tree in a `finally` block and
publishes nothing, so a partially written bundle is never visible. Publication happens inside a
check-then-publish critical section and is a **single `os.rename` that only ever creates a new
incident directory**: an existing entry at the target path (regular directory, file, or symlink) is
reported as a conflict and left untouched. The lock used is the API's active-claim `_ACTIVE_LOCK`,
and a `registry_guard` runs under it to veto publication while the incident is in
`_ACTIVE_INVESTIGATIONS` or holds an active persisted lease.

**Overwrite is unsupported** — `overwrite=true` raises `OverwriteUnsupportedError` **before any
staging file is created** (so a rejected request writes nothing) and maps to `409
overwrite_not_supported`. There is no portable *crash-safe*, cross-process directory-swap
primitive, so the previous design's best-effort "move aside / move in / restore on failure" swap —
which could permanently lose the previous valid bundle on a mid-replacement crash — was removed
rather than presented as a guarantee it could not honour. An incident is created once; re-ingesting
requires a new `incident_id`.

**Error contract** — `404 ingestion_disabled`; `400 invalid_json` (malformed/non-object/duplicate
keys); `400 invalid_ingest_request` (shape violations incl. invalid `incident_id`); `400
invalid_file_path` (path policy); `400 invalid_incident_bundle` (preflight); `409 conflict` (exists,
concurrent same-ID ingestion, or running/actively leased); `409 overwrite_not_supported`; `413
payload_too_large`; `503 storage_unavailable`. All error bodies pass through
`sanitize_error_message`, so absolute server paths, file contents, secrets, and ground truth never
appear in responses.

**Concurrency & coordination limitations (honest)** — the single-rename publish means two
concurrent ingestions of the same new ID cannot both succeed (the loser's rename fails against the
now-existing directory and conflicts), and this holds **regardless of the submissions' contents**:
the loser only ever sees the winner's bundle, never overwriting, mixing with, or mutating it. The
guarantee comes from the rename being the sole publish step — **not** from the in-process lock — so
it holds across multiple Uvicorn worker processes. It is unconditional because a published bundle is
never an *empty* directory (the service refuses an empty `files` map up front), and only an empty
directory is what POSIX `rename` could otherwise replace (on Windows `os.rename` never replaces an
existing entry at all). Coordination with *running investigations* is process-local (the shared
`_ACTIVE_LOCK` / `_ACTIVE_INVESTIGATIONS` registry) plus the durable lease; across multiple worker
processes only the durable lease is visible, but the rename still guarantees no corruption.
`POST /incidents` never starts an investigation — clients continue with `POST /investigations`.

**Tests** — `tests/test_incident_ingestion_api.py` (85 passed + 1 skipped symlink test locally;
offline; real app + `TestClient` with isolated temp dirs, plus a raw-ASGI harness for misleading
`Content-Length`) covers the opt-in gate, exact contents, every path-policy rejection, malformed
bodies/IDs, all limits (including multi-byte UTF-8 and streaming enforcement with truthful,
misleading, and chunked `Content-Length`, and a valid within-limit request), staging cleanup,
duplicate rejection, `overwrite=true` rejection with byte-for-byte preservation of the existing
bundle, a defense-in-depth containment check in the write helper, concurrent same-ID ingestion of
**different** content (API-level and cross-process with the in-process registry/lock neutralised —
exactly one `201`/publish and one `409`/conflict, the winner's files intact and no staging leaks),
empty-bundle service refusal, active/leased refusal, a symlinked target refusal, injected storage
failures, duplicate-never-touches-existing-bundle, no absolute-path leakage / no evaluation-file
access, and compatibility of the existing investigation routes. The full offline suite is **884
passed / 55 skipped** locally.

### 4.9 API-Key Authentication (Mission 20)

**Problem addressed**: every HTTP endpoint — including the state-changing `POST /investigations`,
`…/resume`, `…/approval`, and (when opted in) `POST /incidents` — was served without any
authentication. The default bind address is `127.0.0.1`, which bounds exposure locally, but any
networked deployment had no way to require a credential.

**Component** — `api/auth.py` owns a small, dependency-free guard: `AuthConfig`,
`load_auth_config()`, `AuthConfigurationError`, and `ApiKeyAuthMiddleware`. `create_app()` gained
optional `auth_enabled` / `api_key` / `auth_protect_reads` parameters (explicit values win; `None`
reads the environment, mirroring `ingestion_enabled`) and installs the guard as middleware. The
secret is held only inside the middleware; `create_app()` exposes a **redacted** view (no key) as
`app.state.auth_config` so enablement is introspectable without retaining a second copy.

**Opt-in, disabled by default** — `SENTINEL_API_AUTH_ENABLED` must be a truthy token
(`1`/`true`/`yes`/`on`); while disabled the middleware is inert and behaviour is identical to
before. `SENTINEL_API_KEY` supplies the static key and `SENTINEL_API_AUTH_PROTECT_READS` optionally
extends protection to `GET`/`HEAD`/`OPTIONS`. A non-empty value that is neither a recognised truthy
nor falsey token is treated as **disabled** and logged (sanitised — the value itself is not echoed),
so a typo cannot silently disable the guard.

**Policy** — every method other than `GET`, `HEAD`, `OPTIONS` is protected automatically, so a
future mutating route is protected without further wiring. `GET /health` and `GET /ready` bypass
authentication for safe methods (`GET`/`HEAD`/`OPTIONS`) only — liveness and readiness probes must
not require credentials, while a non-safe method on either path remains protected when the guard is
enabled. Public-path membership is judged on the path with any trailing slash stripped (Mission 23),
so `GET /ready/` is treated identically to `GET /ready`. This matters because Starlette answers
`/ready/` with a `307` redirect **after** middleware has run: without the normalisation the redirect
target could be answered as `401` under read protection. Read endpoints stay open unless read
protection is enabled; this preserves local workflows, and operators exposing the API on a network
should enable it.

**Transport & comparison** — clients send `Authorization: Bearer <key>`. The middleware parses the
scheme case-insensitively and compares tokens with `hmac.compare_digest` over UTF-8-encoded `bytes`
on both sides, so a non-ASCII credential can never raise or take a data-dependent code path.
**Exactly one** `Authorization` header is required; duplicate headers are rejected outright rather
than silently trusting the first value (proxies and servers disagree on which one wins). Missing
and invalid credentials share one generic `401 {"error":"unauthorized"}` response (with
`WWW-Authenticate: Bearer`), so the response is not an oracle. The key is never logged, echoed, or
included in an error payload.

**Pure ASGI, not `BaseHTTPMiddleware`** — for authorised requests the middleware forwards the
original `receive`/`send` to the downstream app, so Server-Sent Events streaming (§3.7) and
Starlette `BackgroundTask` dispatch are byte-for-byte unaffected. For rejected requests it
short-circuits with a `JSONResponse` **before** the downstream app runs, so a protected request body
is never read (important for the streamed-body limit in §4.8).

**Fail closed** — `load_auth_config()` raises `AuthConfigurationError` when authentication is
enabled without a non-empty key, so `create_app()` cannot construct such an app and
`python -m api` prints a sanitised error and exits `1` instead of silently serving unprotected
requests.

**Independence** — authentication and ingestion are orthogonal: enabling the guard never enables
`POST /incidents`, which keeps its own `SENTINEL_ALLOW_INCIDENT_INGESTION` opt-in (§4.8).

**Limitations (honest)** — a single static shared key: **no** OAuth/JWT issuance, user accounts,
roles/RBAC, rate limiting, or key rotation. Browsers' `EventSource` cannot set an `Authorization`
header, so protecting the SSE endpoint requires a header-capable client; the endpoint remains
unguarded by default for exactly that reason.

**Tests** — `tests/test_api_auth.py` (63 tests at Mission 20, 64 after Mission 21's safe-method
regression test; Mission 23 added 2 `/ready/` trailing-slash regression tests, so the file holds
**66**, all passed locally; offline; real app + `TestClient` plus direct ASGI-level middleware calls) covers disabled-by-default compatibility,
credential rejection (missing/wrong/empty/malformed-scheme/non-ASCII via raw ASGI header bytes),
valid credentials preserving synchronous and asynchronous dispatch plus resume/approval
pass-through, ingestion independence, fail-closed construction and `python -m api` startup, secret
non-leakage, that `hmac.compare_digest` is actually invoked, the read-protection policy with
`/health` public, SSE pass-through with unmodified streaming messages, a fail-closed route-coverage
regression over every non-safe method, and rejection before the request body is consumed. It also
covers indistinguishable missing-vs-wrong responses, duplicate `Authorization` header rejection, the
sanitised warning for an unrecognised `SENTINEL_API_AUTH_ENABLED` value, accepted truthy values,
`HEAD`/`OPTIONS` handling, header-name case handling, and that `app.state.auth_config` does not
retain the secret. The full offline suite is now **1080 passed / 70 skipped** locally (Mission 23).

### 4.10 Production Readiness & Containerised Deployment (Mission 22)

**Goal**: make the existing API/worker deployable as a containerised, non-root stack without
changing runtime behaviour, and make the durable PostgreSQL settings environment-driven.

**Image (`Dockerfile`)** — `python:3.12-slim`, `WORKDIR /app`. Installs **runtime-only**
dependencies from `requirements-runtime.txt` (the split is `requirements-runtime.txt` ←
`requirements-dev.txt` ← umbrella `requirements.txt`, so test/dev tooling is never in the
image). Copies only `api/`, `agents/`, `core/` and `schemas/`. Runs as the non-root user
`sentinel` (UID 10001); `/app/.sentinel_persistence` and `/app/incidents` are created and
`chown`-ed so mounted volumes inherit writable ownership. `HEALTHCHECK` probes `GET /ready`
via `urllib.request` (no `curl`/`wget`). `CMD ["python", "-m", "api", "--host", "0.0.0.0",
"--port", "8000"]` in exec form so uvicorn receives `SIGTERM` directly.

**Compose (`docker-compose.yml`)** — `postgres` (`postgres:16-alpine`, named volume
`sentinel_pgdata`, `pg_isready` healthcheck, loopback-bound host port), `sentinel-api`
(published `${SENTINEL_API_HOST_PORT:-8000}`, `sentinel_incidents` volume, 1.0 CPU / 1 GB)
and `sentinel-worker` (`command: ["python", "-m", "api.event_worker"]`, inherited `/ready`
healthcheck disabled, 0.5 CPU / 512 MB). Both application services use `restart:
unless-stopped`, `init: true` and `depends_on: postgres: condition: service_healthy`. The
stack is local-development only and does **not** run migrations (see §4.2).

**Application lifecycle** — the Starlette `lifespan` (re)builds the persistence repository,
readiness runtime and owned PostgreSQL pool. Shutdown is **idempotent** (`app.state.shutdown_complete`),
closes the pool off the event loop (`asyncio.to_thread`) and only closes a pool the app owns
(`_owns_pool`); the readiness executor is shut down non-blockingly (`executor.shutdown(wait=False)`),
and cleanup runs from a `finally` block so it executes even after a startup failure.

**Worker shutdown** — the worker registers `SIGTERM`/`SIGINT` handlers that only set a
`threading.Event`; the current batch completes and the loop exits before the next poll (the
poll interval uses `Event.wait(timeout)`, so it is interruptible). **Honest limitation**: an
in-flight synchronous PostgreSQL call cannot be forcibly interrupted; a blocked batch is
terminated by the orchestrator and its un-acknowledged claims are recovered once the 300 s
claim TTL (`DEFAULT_CLAIM_TTL_SECONDS`) expires via `release_expired_claims()` (§4.5).

**Environment-driven configuration (Task 7)**

| Env var | Default | Meaning |
|---|---|---|
| `SENTINEL_PG_POOL_MIN_SIZE` | `1` | Minimum pooled connections (≥ 1) |
| `SENTINEL_PG_POOL_MAX_SIZE` | `10` | Maximum pooled connections (≥ min) |
| `SENTINEL_PG_POOL_TIMEOUT_SECONDS` | `30.0` | Seconds to wait for a pooled connection (finite, > 0) |

These are validated once by `pool_config_from_env()` (frozen `PoolConfig`) and shared by both
the API and the worker; invalid numerics or `min > max` raise a clear sanitised error.
`SENTINEL_PG_RETRY_*` (§4.4) keeps its existing clamped semantics. `LOG_LEVEL` controls the
`api`/`agents`/`core` application loggers (never the root or uvicorn loggers); `INCIDENTS_DIR`
sets the bundle root; the unused `SENTINEL_ENV` variable was removed.

**Tests** — Mission 22 added 78 tests: `tests/test_app_lifecycle.py`, `tests/test_config_env.py`
and `tests/test_worker_shutdown.py` (Tasks 1–6) plus 28 in `tests/test_pg_pool_config.py`
(Task 7). Verified green in CI ([run 42043017041](https://github.com/groot34/sentinel/actions/runs/42043017041)).

### 4.11 Integration Hardening & Deployment Validation (Mission 23)

**Goal**: exercise the Mission 22 stack for real in a local container runtime, close the live-PostgreSQL
verification gap on pool configuration and readiness, and fix two integration defects found while doing
so (SSE event-loop starvation, cross-tick event-timestamp ties). No schema migration, dependency, or
documented API-contract change.

**Local Docker/Compose validation** — the `postgres:16-alpine`, `sentinel-api` and `sentinel-worker`
services were built and started locally. Confirmed: the image runs as non-root `uid=10001(sentinel)`;
the runtime image contains only runtime dependencies (no `pytest`, no `tests/`, no dev artefacts);
`docker compose config --quiet` exits `0`; `/health` and `/ready` both answer `200`; the worker logs its
start line with `restarts=0`; API and worker share the `investigations`, `event_outbox` and
`schema_migrations` tables; and `docker compose down --volumes --remove-orphans` tears the stack down
cleanly. Migrations applied from a fresh volume (`001`–`003`) and re-apply is idempotent.

**Live PostgreSQL pool verification** — `tests/test_pg_pool_live.py` (12 tests) exercises the
`SENTINEL_PG_POOL_*` configuration from §4.10 against a real PostgreSQL 16 instance: min/max sizing,
pool exhaustion and acquisition-timeout behaviour, and connection reuse across sequential and
concurrent calls. This is the first end-to-end exercise of `pool_config_from_env()` against a live
server.

**Readiness & authentication consistency** — the readiness executor is **owned by the application
instance** and released non-blockingly on shutdown (§3.6, *Readiness Probe Semantics*), so a probe that
has outlived its deadline cannot hang process exit. Public-path membership in `api/auth.py` is judged on
the trailing-slash-stripped path, so `GET /ready/` is authenticated identically to `GET /ready` (§4.9).
The `PostgresRepository.probe()` override was exercised against a live PostgreSQL 16 instance.

**SSE keepalive reliability** — synchronous repository reads in the SSE generator were moved off the
event loop with `asyncio.to_thread` (§3.7), so a slow query no longer delays keepalives for other clients
or blocks lifespan shutdown. `tests/test_sse_backpressure.py` (9 tests) covers concurrent-client
fan-out, keepalives under load, a deliberately slow repository call, paused-consumer resume without
loss, disconnect handling, and shutdown with active/stalled connections. **Honest limitation**: the
default executor is shared, so SSE reads compete with other off-loaded work under heavy concurrency.

**Event timestamp ordering** — `core/events/base.py::_utcnow_iso()` now emits **strictly increasing**
timestamps within a process (§3.7), removing the Windows ~15.6 ms clock-tick tie flake. The guarantee is
**process-local only**; the durable contract remains `(created_at ASC, event_id ASC)` with `event_id` as
the tie-break. `tests/test_event_ordering.py` (9 tests: 6 offline + 3 live) covers the monotonic
generator and live ordering/pagination.

**Tests** — Mission 23 added 34 tests: `tests/test_pg_pool_live.py` (12), `tests/test_sse_backpressure.py`
(9), `tests/test_event_ordering.py` (9), plus 2 each in `tests/test_api_auth.py` and
`tests/test_app_lifecycle.py`. Collected total 1150. Offline **1080 passed / 70 skipped / 1 warning**;
CI offline-job command **1037 passed / 28 skipped / 1 warning**; live PostgreSQL 16 **1141 passed /
9 skipped / 1 warning**. Local validation complete; a **fresh CI run against the final Mission 23 tree
is still pending** — the latest green baseline is [run 42043017041](https://github.com/groot34/sentinel/actions/runs/42043017041) (Missions 19–22).
