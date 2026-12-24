# Mission 30 — Repository Audit and Implementation Plan

**Audit date:** 2026-12-24 · **Branch:** `main` @ `d479710` · **Mode:** read-only (no code, tests, config, DB, or git state modified; only this file created)

---

## 1. Executive summary

Sentinel 2.0 is a substantially complete, well-engineered pipeline: deterministic evidence extraction, LLM hypothesis generation, zero-LLM deterministic verification, one-proposal-per-confirmed-hypothesis fix generation, immutable approval snapshots, owner-scoped auth, transactional outbox + SSE, and a React workspace that already renders evidence ↔ hypothesis ↔ verification ↔ proposal links.

Mission 30's five goals are **partially served by existing structures but are not product-visible**:

- **Traceability data exists but is truncated at the API boundary.** `causal_role` and `knowledge_references` are generated and persisted inside `InvestigationState`, but `_project_hypotheses` (`api/routes.py:740`) drops them — they never reach the frontend. There is **no product-side root-cause selection**; `_extract_sentinel_root_cause` lives only in the eval harness (`eval/run_sentinel_eval.py:120`).
- **No certainty taxonomy in the product.** The backend emits flat CONFIRMED/REJECTED/INCONCLUSIVE verdicts per hypothesis. `causal_role` (root_cause/contributing_factor/symptom) is the only symptom-vs-cause signal, and it is invisible to the UI.
- **No fix-proposal reconciliation.** `fix_proposal_agent` emits one proposal per CONFIRMED hypothesis; nothing detects conflicting changes to the same file, contradictory policies, or symptom-level proposals. The inc_07 double-proposal conflict passed all structural checks.
- **No investigation summary / timeline of *findings*.** The workspace shows stage progress, event history, GitHub context, and a flat hypothesis list — no "what happened / what we observed / why this root cause / what remains uncertain" narrative, and no unresolved-questions concept.
- **All investigation state is one JSONB blob.** `investigations.state_payload` holds evidence, hypotheses, verification, proposals, approvals and `metadata` (including RAG references). Traceability is preserved but not relationally queryable; a Mission 30 "explanation" layer can be built on the existing projection without new tables, or normalized later.

**Recommended shape:** one data/projection work package (expose causal roles, knowledge references, root-cause selection, certainty classification through API), one explanation/summary work package (backend-computed investigation summary + unresolved questions), one proposal-reconciliation work package (deterministic conflict detection — no LLM needed for v1), and one workspace-UX work package that consumes them. RAG stays disabled; all new surfaces must render correctly with `SENTINEL_KNOWLEDGE_RAG_ENABLED=false`.

---

## 2. Verified repository and Git state

| Item | Verified state |
|---|---|
| Branch / HEAD | `main` @ `d479710` "fix: reject duplicate session cookies and verify auth e2e" |
| Tracked modifications | **31 files** — all consistent with WP1–WP4 RAG/verification work (`agents/*`, `api/*`, `core/persistence/schema.py`, `schemas/hypothesis_schema.json`, frontend api/types/App/styles, `eval/*`, tests, `.env.example`, CI, docker-compose, requirements) |
| Untracked | **~295 files** in 32 top-level entries: `core/knowledge/`, `core/embeddings/`, `core/persistence/knowledge_store.py`, `sql/009_knowledge_rag.sql`, `eval/knowledge*/`, `eval/rag_ab*/`, `eval/retrieval_metrics.py`, `KnowledgePage.*`, 16 knowledge/RAG test files, `docs/EMBEDDINGS.md` |
| Staged / committed this session | none |
| Suspicious/accidental | none found. Root-level `run_fix_proposals.py`, `run_hypothesis_verification.py`, `baseline/`, `trajectories/` are **tracked** legacy eval artifacts, not accidents. Earlier stray `nul` file already removed in prior session. `eval/rag_ab/results/archive_run{1,2}` preserved intentionally. |
| `.env` | untouched; `.env.example` modified (tracked change, reviewed earlier) |

Classification: ~31 modified + ~16 untracked code/test/doc paths = **product/RAG implementation**; `eval/**` (~258 files) = **datasets, reports, archives**; `eval/sample_runs`, `eval/results*`, `eval/baseline_summary.json`, `final_summary.json` = **historical eval artifacts**; `trajectories/`, `baseline/` = session documentation (tracked). Nothing requires human review as suspicious; the volume of untracked eval output is expected but means the working tree is fragile — **do not clean**.

---

## 3. Repository structure and architecture overview

```
agents/            logs_agent, metrics_agent, code_agent, hypothesis_engine,
                   verification_agent(+tools), fix_proposal_agent(+tools),
                   approval_gate, orchestrator (2009 LOC), bundle_ingest/validator,
                   github_context
api/               app.py (Starlette wiring), routes.py (3548 LOC), models.py
                   (1369 LOC, allowlisted response schemas), auth/session_auth/
                   identity/rate_limit, event_worker/
core/domain/       models.py (pydantic domain), state.py (InvestigationState),
                   knowledge.py, user.py
core/persistence/  postgres.py (state_payload JSONB), repository.py, outbox.py,
                   sessions.py, users.py, knowledge_store.py, schema.py +
                   sql/001–009
core/knowledge/    retriever.py (hybrid RRF), reference.py (RAG flag, top_k=3,
                   citation validation), ingest/chunker/normalise/limits,
                   github_ingest.py
core/embeddings/   FastEmbed BAAI/bge-small-en-v1.5, dim 384
core/events/       DomainEvent types + bus
frontend/src/      pages (Dashboard, CreateInvestigation, Workspace, Knowledge,
                   Connections, Login/Register), components (ResultPanel,
                   HypothesisCard, EvidenceExplorer, ProposalCard,
                   EventTimeline, ApprovalSnapshotView, GitHub*), lib/diagnosis.ts
                   (pure joins over API projection)
eval/              run_sentinel_eval, rag_ab_eval, knowledge_eval,
                   knowledge_experiments, retrieval_metrics, evaluator,
                   rag_ab/results (reports + archives), knowledge/ (v2 dataset)
tests/             87 files incl. conftest (live PG :5433), eval, ownership,
                   auth, RAG suites
```

Pipeline (verified in `agents/orchestrator.py`):

```
CANONICAL_STAGE_ORDER = [logs, metrics, code, evidence_fusion,
                         hypotheses, verification, fix_proposals, approvals]
```

- `POST /investigations` → bundle ingest + validation → background run with execution lease; `Prefer: respond-async` → 202.
- Evidence stages emit `EV-LOG/MET/CODE-*` items → `state.evidence` (dedup by ID).
- `_ensure_reference_knowledge` (orchestrator:1366) retrieves RAG refs **once**, persists outcome marker in `state.metadata[KNOWLEDGE_REFERENCES_METADATA_KEY]`, reuses on resume; refs never become evidence, never get EV-ids, never reach verification.
- `hypothesis_engine` generates hypotheses with optional validated `causal_role` + `knowledge_references` (citation URIs validated against retrieved set).
- `verification_agent` is **zero-LLM**: `_checks_to_verdict` (verification_agent.py:104) — CONFIRMED iff ≥1 discriminating check PASS and none FAIL; `EVIDENCE_GROUNDING` checks are non-discriminating by construction.
- `fix_proposal_agent`: **one Groq call per CONFIRMED hypothesis**; `proposal_id`/`hypothesis_id`/`evidence_ids` pinned server-side (`_normalise_proposal`).
- `approval_gate`: non-interactive mode auto-REJECTs; API path records decisions + immutable snapshot (`core/approval_snapshots.py`, `approval_snapshots` table, integrity hash).
- Events: `InvestigationStarted/Resumed`, `StageStarted/Completed/Failed/Cached/Skipped`, `InvestigationCompleted` — persisted to `event_outbox`, delivered via SSE + history API.

---

## 4. Backend investigation lifecycle — Mission 30 mapping

| Requirement | Where it lives today | Gap |
|---|---|---|
| A. Evidence-backed explanations | Evidence items carry `description/excerpt/interpretation/reference/timestamp`; hypotheses carry `claim/supporting_reasoning/evidence_ids/falsification_criteria/verification_plan`; verification carries `reasoning/checks[].detail/reference` | No composed "explanation" object; no per-claim evidence trace beyond hypothesis level; no uncertainty statement |
| B. Certainty taxonomy | `causal_role` ∈ {root_cause, contributing_factor, symptom} on Hypothesis (optional, LLM-assigned, unvalidated); verdicts CONFIRMED/REJECTED/INCONCLUSIVE; `confidence` float on verification | `causal_role` not projected to API/UI; no "likely cause" tier between confirmed and inconclusive; no unresolved-questions field |
| C. Traceability chain | `Evidence.evidence_id → Hypothesis.evidence_ids → VerificationResult.hypothesis_id/checks[].evidence → FixProposal.evidence_ids` — all persisted in `state_payload`, projected by `_project_*` (routes.py:553–804) | Chain is complete **except** `causal_role`/`knowledge_references` dropped at `_project_hypotheses`; verification `check_code_or_query`/`execution_output` not projected (only description/result/detail/reference) |
| D. Proposal reconciliation | Nothing. Proposals independent; `changes[].file` available for deterministic overlap detection | Missing entirely — see §8 |
| E. Workspace coherence | `WorkspacePage` → `ResultPanel` → `HypothesisCard`/`EvidenceExplorer`/`ProposalCard`; `lib/diagnosis.ts` does evidence↔hypothesis joins client-side | No summary section, no knowledge-reference display, no conflict UI, no "unresolved questions", no causal-role badges |

---

## 5. Database and persistence assessment

**Schema (verified `core/persistence/sql/` + `schema.py` EXPECTED_TABLES):**

- `investigations`: `investigation_id, status, current_stage, version, llm_call_count, started_at, completed_at, error, state_payload (JSONB), owner_user_id, lease fields…` — **entire domain state in one JSONB document**.
- `event_outbox`: durable events w/ claim columns for concurrent delivery.
- `approval_snapshots`: immutable decision-time capture + `integrity_hash`.
- `github_integrations`, `users`, `auth_sessions`, `knowledge_sources`, `knowledge_chunks` (owner-scoped, composite FK `(source_id, owner_user_id)`).

**Implications for Mission 30:**

1. **Traceability is preserved but opaque.** Evidence→hypothesis→verification→proposal relationships exist only inside `state_payload` JSON. No FK or index supports "which evidence supported the confirmed root cause" queries. Acceptable for UI-driven features (projection already joins in Python); a blocker only if reporting/analytics are wanted.
2. **`state.metadata` is the RAG-reference store** (`KNOWLEDGE_REFERENCES_METADATA_KEY`). It persists and survives resume, but `_project_investigation_result_response` never emits it → **knowledge references are invisible to API consumers and UI** (verified: no `knowledge_references`/`causal_role` anywhere under `api/`, `frontend/`).
3. **Duplication risk:** `state.verification_results` (normalized `VerificationResult` records) vs `state.stages["verification"].output.results` (raw checks). `_project_verification` deliberately reads the **stage output** because normalized records lose check granularity — two representations of the same fact; any new explanation layer must pick the stage output as authoritative (as routes.py already does).
4. **No schema change strictly required** for Mission 30 v1: `causal_role`/`knowledge_references`/conflict annotations can ride inside existing JSON payloads and projection models. If proposal-conflict *persistence* is desired (e.g. stored conflict records), a new column/table or a `state.metadata` key suffices — decide in WP planning; do not migrate speculatively.
5. Ownership: `owner_user_id` on investigations + knowledge tables; auth sessions FK→users; approval snapshots have **no owner column** — access is gated through the parent investigation (verify in routes before relying on it).

---

## 6. Frontend and UX assessment

Verified component inventory and behaviour:

- **`WorkspacePage.tsx`** — loads `getInvestigation` + `getInvestigationResult` + `getEventHistory` in parallel; SSE via `useEventStream` while non-terminal; merges history+live (`mergeEvents`); renders facts bar, stage list, `EventTimeline`, `GitHubContextPanel`, `ResultPanel`. Handles loading/404/error/partial states.
- **`ResultPanel.tsx`** — `DiagnosisSummary` counters (hypotheses/confirmed/rejected/inconclusive/unverified/evidence/proposals) → hypothesis cards → `EvidenceExplorer` → proposals. **No root-cause section, no knowledge references, no conflicts, no unresolved questions, no incident-impact summary.**
- **`HypothesisCard.tsx`** — claim, supporting reasoning, evidence chips (click→focus in explorer), verdict badge + confidence, check list with `discriminating`/`evidence grounding` badge, falsification criteria + verification plan in `<details>`. **Does not render `causal_role` or `knowledge_references` (fields absent from `HypothesisResult` type).**
- **`EvidenceExplorer.tsx`** — grouped/filterable/searchable evidence with citation backlinks (`citedByHypotheses`, `citedByProposals`), GitHub provenance badges, focus/highlight. Solid traceability UI already.
- **`ProposalCard.tsx` + `lib/proposals.ts`** — per-proposal card: changes, patch preview (parsed unified diff), risks, validation/rollback, approve/reject flow with reviewer+notes, immutable snapshot viewer (`ApprovalSnapshotView`). **No cross-proposal comparison or conflict indication.**
- **`EventTimeline.tsx`** — durable event stream; stage-level only (no finding-level events exist to show).
- **`KnowledgePage.tsx`** (untracked, new) — source management UI exists; **no per-investigation view of which references were used**.
- **`DashboardPage`/`CreateInvestigationPage`** — list + bundle/GitHub ingest; no summary cards of investigation outcomes beyond status.

**Engineer journey today:** create → watch stages/events → open workspace → see counters + hypothesis cards (flat list, mixed roles) → click evidence chips → review proposals → approve/reject individually. Missing: "so what" summary, cause-vs-symptom distinction, knowledge context, conflict warnings, open questions.

---

## 7. Evidence / hypothesis / verification traceability assessment

**Chain integrity (verified):**

```
EV-* evidence ──cited_by──> HYP-* (evidence_ids, min 1)
HYP-* ──verified_by──> VER-* (hypothesis_id; checks[] w/ evidence refs,
                      check_type, discriminating flag, reference file:line)
HYP-* ──addressed_by──> FIX-* (hypothesis_id pinned; evidence_ids = hyp's)
FIX-* ──decided_by──> approval record + immutable snapshot (hash-verified)
```

- Deterministic dedup by ID in `InvestigationState.add_*` (state.py:390+).
- Frontend `lib/diagnosis.ts` joins verification↔hypothesis↔evidence and reports **missing citations explicitly** (`missingEvidenceIds`) rather than fabricating — good.
- Verification verdict derivation is honest: grounding-only → INCONCLUSIVE (tested: `test_grounding_only_check_is_inconclusive`).
- **Gaps:** (a) `causal_role`/`knowledge_references` dropped at projection; (b) check `check_code_or_query`/`execution_output` not exposed — an engineer cannot see *what deterministic check ran*, only its description/result; (c) no link from verification back to the verification *plan steps* as executed; (d) no persisted "investigation conclusion" object — conclusion is implicit in verdict distribution.

---

## 8. Fix proposal reconciliation assessment

**Current behaviour (verified `agents/fix_proposal_agent.py`):**

- One proposal per CONFIRMED hypothesis (`filter_confirmed_hypotheses`); independent Groq calls; IDs pinned; evidence provenance locked to parent hypothesis.
- inc_07 produced FIX-001 (revert retry limits: `MAX_RETRIES=10→2, BACKOFF=0→0.5`) and FIX-002 (exponential backoff + jitter) — **mutually exclusive policies on the same file `service/app.py`; both passed structural validation; nothing flags the conflict.**
- Approvals are per-proposal and independent — an operator can approve two conflicting proposals.

**What reconciliation needs (deterministic, no LLM required for v1):**

- Same-file overlap: `changes[].file` intersection across proposals.
- Same-hypothesis duplicates (unlikely given 1:1, but guard).
- Contradictory numeric/config values in patches targeting same file — heuristic diff inspection; keep conservative (flag "possible conflict — human judgement required", never auto-resolve).
- Symptom-vs-root-cause: proposal's parent hypothesis `causal_role` == `symptom`/`contributing_factor` → warn "addresses symptom, not confirmed root cause" (requires causal_role exposure first).
- Store conflict annotations as derived data (computed at projection time or persisted in `state.metadata`); **never merge proposals, never pick a winner**.

---

## 9. Security and reliability assessment

**Verified strengths:** owner-scoped queries everywhere checked (`owner_user_id` on investigations/knowledge/integrations); session cookies + CSRF + rate limiting; allowlisted response models (no raw state_payload leak); `sanitize_error_message` on stage errors/check details; persistence safety scan rejects unsafe state (incl. RAG marker degradation path, orchestrator:1441–1462); approval snapshots integrity-hashed; GitHub read-only with pinned SHAs; RAG refs structurally barred from evidence/verification; bundle validator enforces containment/readable paths.

**Risks relevant to Mission 30:**

1. **Untrusted LLM output → UI.** `claim`, `supporting_reasoning`, `rationale`, `risks`, check `detail` are LLM text rendered in React — React escapes by default; ensure any new "explanation" fields follow the same allowlist projection (no raw `state_payload` passthrough).
2. **`causal_role` is LLM-assigned and unvalidated.** If UI elevates it to "confirmed root cause" badge, a hallucinated role could mislead. Mitigation: display role as *label* alongside verdict; only CONFIRMED + role=root_cause may be styled as root cause; inconclusive-role hypotheses must not be promoted.
3. **Knowledge references are untrusted content.** If surfaced in UI, render as *reference/background* with source URI + explicit "not incident evidence" labelling; never merge into evidence explorer IDs.
4. **Conflict detection must be advisory.** False-positive conflict warnings erode trust; false negatives are acceptable in v1 (humans still approve each proposal). No auto-rejection.
5. **Approval bypass:** approvals remain per-proposal; conflict warnings must not change approval semantics. Consider (open question) whether approving proposal A should warn if conflicting B already approved — flag, don't block, unless product decides otherwise.
6. **Resume/replay:** `state.metadata` RAG marker reuse is correct; any new persisted derivation (conflicts, summary) must be deterministic-on-read or stored idempotently so resume doesn't duplicate.
7. **Partial failures:** pipeline PARTIAL/FAILED states already surface via `result_available`/status; new summary must degrade gracefully ("investigation incomplete — N stages failed").

---

## 10. Existing tests and validation coverage

**Genuinely tested (verified by file inspection + prior runs):**

- Backend: 87 test files; live-PG suites (`test_postgres_*`, `test_pg_pool_live`, `test_schema_migration`, `test_user_ownership`, `test_api_ownership`, `test_auth_e2e`, `test_event_*`, `test_investigation_leasing`, `test_orchestrator_resume`, `test_sse_backpressure`). Last full run: **2538 passed / 11 skipped / 0 failed** (recorded; not re-run — audit is read-only).
- Verification semantics: `test_verification_agent.py` (16), `test_verification_tools.py`, incl. inc_10 fixture regression (index CONFIRMED / leak REJECTED), grounding-only→INCONCLUSIVE, causal-role root-cause selection in `eval/run_sentinel_eval`.
- RAG: 16 knowledge test files + `test_rag_ab_eval.py` (45 tests incl. accounting/ledger isolation) + retrieval regression gate.
- Frontend: Vitest+Testing Library per component (`HypothesisCard`, `ProposalCard` 443 LOC test, `EvidenceExplorer`, `ResultPanel`, `WorkspacePage`, `KnowledgePage` 742 LOC test).
- Eval artifacts: `eval/rag_ab/results/report/rag_ab_report.{json,md}` — 9/10 pairs scored, all equal CORRECT; inc_10 quota-blocked (documented).

**Mocked/inferred only:** semantic citation support, unsupported-claim detection, fix adequacy (explicitly `not_measured` — no LLM judge by design); conflict detection (does not exist); root-cause selection is eval-only, untested in product path.

---

## 11. Confirmed issues, prioritised

| # | Severity | Finding | Evidence |
|---|---|---|---|
| 1 | **High** | Product has no root-cause/certainty model surfaced: `causal_role` + `knowledge_references` persisted but dropped by `_project_hypotheses`; `HypothesisResultResponse`/TS types lack fields; root-cause selection exists only in eval harness | `api/routes.py:740-761`, `api/models.py:578`, `frontend/src/api/types.ts:216`, `eval/run_sentinel_eval.py:120` |
| 2 | **High** | Conflicting fix proposals undetected (inc_07 real case: two mutually exclusive retry policies, same file, both structurally valid, independently approvable) | `agents/fix_proposal_agent.py`, `frontend/src/components/ProposalCard.tsx` (no cross-proposal logic) |
| 3 | **High** | No investigation-level explanation/summary or unresolved-questions concept anywhere in backend projection or UI | `api/models.py:662 InvestigationResultResponse`, `ResultPanel.tsx` |
| 4 | **Medium** | Knowledge references invisible post-investigation: stored in `state.metadata`, never projected; engineer cannot see what background informed hypotheses | `orchestrator.py:1366-1463`, `routes.py:807-839` |
| 5 | **Medium** | Verification check execution detail (`check_code_or_query`, `execution_output`) not exposed — traceability chain has a visible gap between "plan" and "result" | `_project_verification` routes.py:674-737 |
| 6 | **Medium** | Dual verification representations (`state.verification_results` vs `stages.verification.output.results`) — drift risk for any new consumer | `state.py`, routes.py:674 comment |
| 7 | **Medium** | All domain state in single `state_payload` JSONB — fine for UI, but no relational traceability; Mission 30 must not assume queryable relationships | `sql/001_initial_schema.sql`, `postgres.py:431` |
| 8 | **Low** | `causal_role` unvalidated LLM label — needs careful UI semantics (label, not fact) | `hypothesis_engine.py:133-149` |
| 9 | **Low** | No finding-level domain events (e.g. `RootCauseIdentified`, `ProposalConflictDetected`) — timeline shows stages only | `core/events/events.py` |
| 10 | **Low** | inc_10 fresh paired eval still incomplete (quota) — diagnostic gap, not product defect | `eval/rag_ab/results/report/` |

---

## 12. Mission 30 requirements → existing implementation map

| Mission 30 need | Exists today | Missing |
|---|---|---|
| A. Evidence-backed explanations | All raw materials persisted + projected (evidence, reasoning, checks, refs) | Composed explanation object; per-conclusion evidence rollup; uncertainty statement |
| B. Certainty levels | verdicts + `causal_role` + confidence | Surfacing; taxonomy mapping (confirmed fact / confirmed RC / likely / contributing / symptom / rejected / open question); UI badges |
| C. Traceability | Complete ID chain end-to-end incl. snapshots | `causal_role`/refs projection; check execution detail; optional plan↔result join |
| D. Proposal reconciliation | Independent proposals w/ file+evidence links | Conflict detection (file overlap, policy contradiction, symptom-level), advisory surfacing, UI grouping |
| E. Workspace coherence | Strong component base, evidence explorer, timeline, snapshots | Summary section, knowledge-refs panel, conflict panel, unresolved questions, partial-failure framing |

---

## 13. Files/modules likely to require changes

**Backend**
- `api/models.py` — extend `HypothesisResultResponse` (+`causal_role`, `knowledge_references` allowlisted shape), `InvestigationResultResponse` (+`summary`/`explanation`, `knowledge_references` marker, `conflicts`), possibly new `InvestigationSummaryResponse`, `ProposalConflictResponse`, `OpenQuestionResponse`.
- `api/routes.py` — `_project_hypotheses` (pass through new fields), `_project_investigation_result_response` (attach derived summary/conflicts/knowledge context); possibly new deterministic helpers module.
- New module e.g. `core/investigation/explanation.py` (or `core/domain/explanation.py`) — **pure deterministic derivation** from `InvestigationState`: root-cause selection (port `_extract_sentinel_root_cause` logic from `eval/run_sentinel_eval.py:120-170` into product code), certainty classification, open questions, proposal conflicts. No LLM.
- `agents/orchestrator.py` — only if persisting derived artifacts; preferred: compute at read/projection time (no pipeline change, resume-safe).
- `core/knowledge/reference.py` — expose reference display metadata (title/URI/snippet) already present in refs.
- `schemas/hypothesis_schema.json` — already has `causal_role`/`knowledge_references`; verify optional-field tolerance (done in WP4).
- Optional: `core/events/events.py` — finding-level events (defer; not required for v1).

**Frontend**
- `frontend/src/api/types.ts` — mirror new response fields.
- `frontend/src/lib/diagnosis.ts` (or new `lib/explanation.ts`) — pure joins: root cause, certainty groups, conflicts, open questions.
- `frontend/src/components/ResultPanel.tsx` — add Summary/Root-cause section, Knowledge references block, Conflicts block, Open questions.
- `frontend/src/components/HypothesisCard.tsx` — causal-role badge, knowledge-reference citations (visually distinct from evidence).
- `frontend/src/components/ProposalCard.tsx` / `lib/proposals.ts` — conflict badges + grouped "conflicting proposals" treatment.
- Possibly new small components (`RootCausePanel`, `ConflictNotice`, `KnowledgeReferenceList`) — reuse `EvidenceExplorer` chip patterns.
- `frontend/src/styles.css` — badge/panel styles.

**Data model:** no migration required for v1 (all derived at projection). If conflicts/summary are persisted later: `state.metadata` keys or migration `010_*` — decide then.

---

## 14. Proposed target architecture and data flow

```
InvestigationState (state_payload, unchanged writes)
        │
        ▼  deterministic derivation at projection time (new core module)
InvestigationExplanation {
  root_causes:        [{hypothesis_id, claim, confidence, evidence_ids}]
  certainty_groups:   confirmed_facts / confirmed_root_causes / likely /
                      contributing / symptoms / rejected / open_questions
  knowledge_context:  retrieval marker + references (labelled non-evidence)
  proposal_conflicts: [{proposal_ids, files, kind, explanation}]
  unresolved:         inconclusive hypotheses w/o verdict + failed stages
}
        │
        ▼  allowlisted API projection (routes.py + models.py)
GET /investigations/{id}/result  (+ optional /explanation sub-resource)
        │
        ▼  frontend lib joins + components
Workspace: Summary → Root cause → Certainty map → Evidence/Hypotheses
           → Verification → Knowledge refs → Proposals+conflicts → Approvals
```

Key principle: **derive, don't store** — same pattern as `_project_verification` already uses; guarantees resume/replay consistency and zero migration risk.

---

## 15. Recommended implementation work packages

**WP-M30.1 — Explanation & certainty projection (backend + types)**
- Objective: expose causal_role, knowledge_references, root-cause selection, certainty classification, open questions via `/result`.
- Backend: new deterministic `core/investigation/explanation.py`; extend response models + `_project_hypotheses`/`_project_investigation_result_response`; port root-cause logic from eval harness (keep eval behaviour identical — share the function).
- Frontend: types + `lib/explanation.ts` + minimal display (badges on HypothesisCard, summary counters in ResultPanel).
- Tests: unit tests for derivation (incl. inc_10 fixture: index=root_cause CONFIRMED, leak=symptom REJECTED), projection allowlist tests, frontend join tests, ownership unchanged.
- Acceptance: engineer can see which CONFIRMED hypothesis is root cause vs contributing/symptom; inconclusive/unverified never promoted; RAG-off renders identically minus refs.
- Risk: LLM `causal_role` absent on older records → fallback = treat as unlabeled, never guess.

**WP-M30.2 — Investigation summary & workspace coherence (frontend-led)**
- Objective: "what happened / observed / why / uncertain" section; unresolved questions; partial-failure framing; knowledge-references panel (clearly non-evidence).
- Backend: reuse M30.1 payload; maybe small additions (per-stage failure reasons already in `stages[].error`).
- Frontend: `ResultPanel` restructure into sections; new components; reuse existing panels/styles.
- Tests: component tests incl. empty/partial states; realdata fixture test.
- Acceptance: completed and PARTIAL investigations both produce coherent summary; no new backend calls beyond existing endpoints.
- Risk: scope creep — keep summary deterministic text composed from existing fields, no generative AI narrative in v1.

**WP-M30.3 — Fix proposal reconciliation (deterministic)**
- Objective: detect & explain conflicts; surface in API + UI; human judgement required.
- Backend: `detect_proposal_conflicts(proposals)` — same-file overlap, patch-target overlap, status-aware (only PROPOSED), symptom-parent warning via causal_role; emit `conflicts` in result projection. No merging, no winner.
- Frontend: conflict badges on ProposalCard + conflicts summary block; disable nothing.
- Tests: inc_07 fixture conflict detected; non-conflicting multi-file proposals pass; conflicting approvals still allowed (advisory only); snapshot integrity unaffected.
- Acceptance: inc_07 replay shows conflict notice naming FIX-001/FIX-002 + shared file; approving both remains possible with warning visible.
- Risk: heuristic false positives — conservative thresholds, "possible conflict" wording.

**WP-M30.4 — Verification traceability depth (small)**
- Objective: expose check `check_code_or_query`/`execution_output` (sanitized) + link plan steps→checks where derivable.
- Backend: extend `VerificationCheckResponse` (+ optional fields, sanitized); frontend renders collapsed "check detail".
- Tests: projection tests, sanitization tests.
- Acceptance: engineer can inspect what deterministic check ran; no secrets/paths leak (reuse `sanitize_error_message`).
- Risk: payload size — bound/truncate outputs.

**Order:** M30.1 → (M30.2 ∥ M30.3) → M30.4. M30.1 unblocks everything; M30.2/M30.3 independent after it; M30.4 optional/polish.

---

## 16. Dependencies and implementation order

```
M30.1 (explanation projection)
   ├─> M30.2 (workspace UI consumes summary/certainty/refs)
   ├─> M30.3 (conflict detection uses causal_role + proposals)
   └─> M30.4 (independent, anytime)
```

Shared prerequisite: none beyond current tree. All work is additive; RAG flag stays `false` — every feature must be verified in RAG-off mode (knowledge blocks render "not enabled/retrieved" states).

---

## 17. Regression risks and compatibility considerations

- **Additive API fields only** — old frontends/backends tolerate; response models use optional fields.
- **Eval harness coupling:** `_extract_sentinel_root_cause` in `eval/run_sentinel_eval.py` must be refactored to import the product function (or vice versa) — keep eval outputs byte-identical; `test_eval.py`/`test_rag_ab_eval.py` guard this.
- **`causal_role` optional** — legacy investigations lack it; derivation must degrade (role=unlabeled), never crash; snapshot documents may lack new fields (`Partial<>` already tolerated in TS).
- **state_payload size** — derived data computed at read time adds CPU per request; negligible at current scale; cache in-process if profiling shows need.
- **Approval snapshots** capture result-shaped sections — new fields flow into future snapshots automatically; old snapshots unchanged (versioned `snapshot_version`).
- **Prompt/schema:** no prompt changes needed for M30 v1 (causal_role already generated); changing hypothesis prompts would invalidate eval comparability — avoid.
- **Frontend tests** use fixtures mirroring API — update `frontend/src/test/fixtures.ts` + `diagnosis.realdata.test.ts`.

---

## 18. Acceptance criteria for Mission 30

1. For any completed investigation, API returns: root cause(s) with evidence links, certainty-grouped hypotheses (confirmed RC / contributing / symptom / rejected / inconclusive / unverified), knowledge references labelled non-evidence, proposal conflicts, unresolved questions.
2. UI workspace shows all of the above without new endpoints beyond `/result` (or one additive sub-resource), works for PARTIAL/FAILED investigations, and is identical-minus-refs when RAG disabled.
3. inc_07 investigation shows detected conflict between FIX-001/FIX-002 with explanation; both remain individually approvable; approval snapshots unaffected.
4. inc_10 fixture: index-drop shown as root cause (CONFIRMED), connection-leak shown as rejected symptom — never promoted.
5. No LLM calls added to read paths; no migrations required; no pipeline/prompt/model changes; RAG remains disabled by default.
6. Full backend suite + frontend Vitest green; focused new tests for every derivation rule.

---

## 19. Open questions requiring human decision

1. **Root-cause authority:** should product *select* a single root cause (eval-style) or present all CONFIRMED root_cause-role hypotheses ranked? (Recommend: ranked list, confidence-ordered, no forced single winner.)
2. **Conflict severity policy:** advisory-only vs. requiring explicit override note when approving a proposal that conflicts with an already-approved one? (Recommend v1: advisory; revisit after usage data.)
3. **Unresolved questions source:** derive purely from inconclusive hypotheses + failed stages, or add an LLM-generated "open questions" field at investigation end (costs tokens, needs eval)? (Recommend v1: deterministic only.)
4. **Persisted vs derived explanation:** compute per-request (simple, always fresh) vs. persist snapshot at completion (stable audit trail, needs storage decision)? (Recommend derived v1; revisit if audit requirements demand immutability — approval snapshots already provide decision-time immutability.)
5. **Multi-proposal generation:** keep 1-per-confirmed-hypothesis, or dedupe/scope proposals upstream? (Out of scope v1; conflicts handled downstream.)

---

## 20. Explicit list of things that should NOT be changed

- `SENTINEL_KNOWLEDGE_RAG_ENABLED` default (`false`) and retrieval path.
- Verification engine (`verification_agent.py`, `verification_tools.py`) — deterministic verdict semantics are the product's core guarantee.
- Hypothesis/verification/fix prompts and `openai/gpt-oss-120b` model config — protects eval comparability.
- `state_payload` schema / `investigations` table shape — no migration needed; do not normalize prematurely.
- Approval flow, snapshot capture, integrity hashing, non-interactive auto-reject.
- Outbox/event/SSE delivery and lease/recovery logic.
- Ownership isolation (`owner_user_id` filtering) and auth/session/CSRF/rate-limit code.
- `eval/` harness behaviour — refactor imports only if needed to share root-cause logic; do not change metrics.
- Git history, `.env`, database volumes, untracked eval archives (`archive_run1/2`, `results/**`).
- Frontend routing/page structure — extend `ResultPanel`/components, don't redesign.
