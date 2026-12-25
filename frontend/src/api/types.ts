/**
 * TypeScript mirrors of the Sentinel 2.0 API response models.
 *
 * These are hand-written against `api/models.py` so the UI is typed against the
 * real allowlisted payloads. Only the fields the UI consumes are declared; the
 * backend already projects an explicit allowlist, so nothing internal leaks in.
 */

/** Overall investigation status (mirrors `IncidentStatus`). */
export type InvestigationStatus =
  | "PENDING"
  | "RUNNING"
  | "COMPLETED"
  | "PARTIAL"
  | "FAILED";

/** Terminal statuses — no further events will be produced. */
export const TERMINAL_STATUSES: readonly InvestigationStatus[] = [
  "COMPLETED",
  "PARTIAL",
  "FAILED",
];

export function isTerminalStatus(status: string): boolean {
  return (TERMINAL_STATUSES as readonly string[]).includes(status);
}

/** `GET /investigations` → `ListInvestigationsResponse` */
export interface ListInvestigationsResponse {
  investigations: string[];
}

/** One pipeline stage summary (`StageSummaryResponse`). */
export interface StageSummary {
  status: string;
  llm_calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  error?: string | null;
  cache_hit: boolean;
}

/** One recorded human approval decision (`ApprovalRecordResponse`). */
export interface ApprovalRecord {
  proposal_id: string;
  status: string;
  decision: string;
  approved_by: string;
  timestamp: string;
  notes?: string | null;
}

/** The only decisions the approval endpoint accepts (`SubmitApprovalRequest`). */
export type ApprovalDecision = "approved" | "rejected";

/** `POST /investigations/{id}/approval` request body (`SubmitApprovalRequest`). */
export interface SubmitApprovalRequest {
  proposal_id: string;
  decision: ApprovalDecision;
  reviewer: string;
  notes?: string;
}

/** `POST /investigations/{id}/approval` → `SubmitApprovalResponse`. */
export interface SubmitApprovalResponse {
  investigation_id: string;
  /** The persisted decision. Its `status` is `APPROVED` or `REJECTED`. */
  approval: ApprovalRecord;
  /** The investigation's own status (e.g. `COMPLETED`) — not the decision. */
  status: string;
  human_approval_notice: string;
}

/** Integrity metadata for a captured snapshot (`ApprovalSnapshotIntegrityResponse`). */
export interface ApprovalSnapshotIntegrity {
  algorithm: string;
  /** Hex digest of the canonical snapshot, recorded at capture time. */
  hash: string;
  /** Always `true` when present — the snapshot is only returned after a match. */
  verified: boolean;
}

/**
 * One hypothesis as captured in a snapshot, with the verdict/confidence that
 * were known when the decision was recorded (joined at capture time).
 */
export interface SnapshotHypothesis extends HypothesisResult {
  verdict?: string | null;
  confidence?: number | null;
}

/** Decision block captured in the snapshot document. */
export interface SnapshotDecision {
  proposal_id?: string | null;
  decision?: string | null;
  reviewer?: string | null;
  timestamp?: string | null;
  notes?: string | null;
}

/**
 * The canonical snapshot document (see `core/approval_snapshots.py`).
 *
 * Sections mirror the allowlisted result shapes, so the same renderers apply.
 * Sections can be absent when the investigation had no such data at decision
 * time; nothing is back-filled.
 */
export interface ApprovalSnapshotDocument {
  snapshot_version: number;
  investigation_id: string;
  proposal_id?: string | null;
  decision: SnapshotDecision;
  proposal?: ProposalResult | null;
  hypothesis?: SnapshotHypothesis | null;
  evidence: EvidenceResult[];
  verification: VerificationResult[];
}

/**
 * `GET /investigations/{id}/approval/{proposalId}/snapshot`
 * → `ApprovalSnapshotResponse`.
 *
 * `snapshot_available` is `false` for a *legacy* approval — one recorded before
 * snapshot capture existed (or by the non-interactive pipeline gate), or on a
 * backend that cannot store snapshots. Then `snapshot` is empty and `message`
 * explains that the historical context was never captured; the current
 * investigation evidence is deliberately never substituted for it.
 */
export interface ApprovalSnapshotResponse {
  investigation_id: string;
  proposal_id: string;
  snapshot_available: boolean;
  decision?: string | null;
  reviewer?: string | null;
  decided_at?: string | null;
  notes?: string | null;
  snapshot_version?: number | null;
  integrity?: ApprovalSnapshotIntegrity | null;
  message?: string | null;
  snapshot: Partial<ApprovalSnapshotDocument>;
}

/** `GET /investigations/{id}` → `GetInvestigationResponse` */
export interface InvestigationDetail {
  investigation_id: string;
  status: InvestigationStatus | string;
  current_stage?: string | null;
  started_at: string;
  completed_at?: string | null;
  error?: string | null;
  llm_call_count: number;
  version: number;
  lease_owner?: string | null;
  lease_expires_at?: string | null;
  stages: Record<string, StageSummary>;
  approvals: ApprovalRecord[];
  /** GitHub retrieval context; null/absent for bundle-only or legacy runs. */
  github_context?: GitHubContext | null;
  /** Requested GitHub association; null/absent when GitHub was not used. */
  github_association?: GitHubAssociation | null;
}

/** `POST /investigations` with `Prefer: respond-async` → `AcceptedInvestigationResponse` */
export interface AcceptedInvestigation {
  investigation_id: string;
  status: string;
  message: string;
  status_url: string;
  events_url: string;
}

/** One durable outbox event (`EventHistoryItemResponse`). */
export interface EventHistoryItem {
  event_id: string;
  investigation_id: string;
  event_type: string;
  timestamp?: string | null;
  created_at: string;
  processed_at?: string | null;
  status: string;
  retry_count: number;
  error_message?: string | null;
  payload: Record<string, unknown>;
}

/** `GET /investigations/{id}/events` (JSON) → `EventHistoryResponse` */
export interface EventHistoryResponse {
  investigation_id: string;
  total: number;
  events: EventHistoryItem[];
  backend_supports_event_history: boolean;
}

/** One persisted evidence item (`EvidenceResultResponse`). */
export interface EvidenceResult {
  evidence_id: string;
  source?: string | null;
  type?: string | null;
  reference?: string | null;
  description?: string | null;
  excerpt?: string | null;
  timestamp?: string | null;
  interpretation?: string | null;
  metric?: string | null;
  value?: number | null;
  /**
   * Nested GitHub provenance, present only on GitHub-derived evidence (added in
   * Phase 4). Bundle-derived evidence never carries this; the UI must not
   * label an item as GitHub evidence unless this is present.
   */
  github?: GitHubProvenance | null;
}

/** LLM-generated causal classification (`causal_role`), never a verdict. */
export type CausalRole =
  | "root_cause"
  | "contributing_factor"
  | "symptom"
  | "unlabeled";

/** One persisted hypothesis (`HypothesisResultResponse`). */
export interface HypothesisResult {
  hypothesis_id: string;
  claim: string;
  evidence_ids: string[];
  verdict?: string | null;
  supporting_reasoning?: string | null;
  falsification_criteria: string[];
  verification_plan: string[];
  /** Causal label only — absent on records predating Mission 30.1. */
  causal_role?: CausalRole;
  /** Advisory knowledge-base URIs cited by the hypothesis; never evidence. */
  knowledge_references?: string[];
}

/* ─────────────────────────────────────────────────────────────────────────
 * Investigation explanation & certainty projection (Mission 30.1).
 *
 * Deterministic read-time derivation — mirrors
 * InvestigationExplanationResponse / KnowledgeReferencesResponse.
 * ───────────────────────────────────────────────────────────────────────── */

/** One hypothesis inside an explanation certainty group. */
export interface ExplanationHypothesis {
  hypothesis_id: string;
  claim: string;
  causal_role: CausalRole;
  verdict?: string | null;
  confidence?: number | null;
  evidence_ids: string[];
  supporting_reasoning?: string | null;
  verification_reasoning?: string | null;
}

/** Deterministic open question derived from investigation state. */
export interface UnresolvedQuestion {
  kind:
    | "inconclusive_verification"
    | "missing_verification"
    | "missing_evidence"
    | "stage_incomplete"
    | string;
  hypothesis_id?: string | null;
  stage?: string | null;
  detail?: string | null;
  evidence_ids?: string[];
}

/**
 * Certainty/certainty-grouped explanation. `root_cause` is only populated
 * when the shared selection resolves to a CONFIRMED hypothesis.
 */
export interface InvestigationExplanation {
  root_cause?: ExplanationHypothesis | null;
  confirmed_findings: ExplanationHypothesis[];
  likely_causes: ExplanationHypothesis[];
  contributing_factors: ExplanationHypothesis[];
  symptoms: ExplanationHypothesis[];
  rejected: ExplanationHypothesis[];
  unresolved_questions: UnresolvedQuestion[];
}

/**
 * One retrieved knowledge reference — contextual background documentation,
 * explicitly NOT incident evidence (no EV-* id, never a verification input).
 */
export interface KnowledgeReference {
  uri?: string | null;
  source_id?: string | null;
  chunk_id?: string | null;
  source_type?: string | null;
  content?: string | null;
  rank?: number | null;
  rrf_score?: number | null;
  heading_path?: string[] | null;
  start_line?: number | null;
  end_line?: number | null;
  repo_full_name?: string | null;
  commit_sha?: string | null;
  path?: string | null;
  requested_ref?: string | null;
  blob_url?: string | null;
  connection_id?: string | null;
  file_sha?: string | null;
}

/**
 * Knowledge references retrieved for an investigation. `status` is `ok`,
 * `skipped`, `unavailable` or `none` (RAG disabled — the normal case).
 */
export interface KnowledgeReferences {
  status: string;
  reason?: string | null;
  references: KnowledgeReference[];
}

/** One deterministic verification check (`VerificationCheckResponse`). */
export interface VerificationCheck {
  check_id?: string | null;
  description?: string | null;
  result?: string | null;
  reference?: string | null;
  detail?: string | null;
  evidence_ids: string[];
  /** Deterministic check family, e.g. `code_invariant` | `metric_correlation`. */
  check_type?: string | null;
  /**
   * Whether the check tests the mechanism the hypothesis asserts. `false`
   * marks the evidence-grounding fallback — a PASS that only confirms the
   * referenced evidence exists and cannot, alone, confirm a hypothesis.
   */
  discriminating?: boolean | null;
  /**
   * Sanitised check code/query text (Mission 30.4). Secrets are redacted
   * server-side; absent on records without persisted execution detail.
   */
  check_code_or_query?: string | null;
  /** Sanitised execution output; line breaks preserved. */
  execution_output?: string | null;
}

/** Verification outcome for one hypothesis (`VerificationResultResponse`). */
export interface VerificationResult {
  hypothesis_id: string;
  verdict: string;
  confidence?: number | null;
  reasoning?: string | null;
  checks: VerificationCheck[];
}

/** One proposed file change (`FileChangeResponse`). */
export interface FileChange {
  file: string;
  description?: string | null;
  start_line?: number | null;
  end_line?: number | null;
}

/** One persisted fix proposal (`ProposalResultResponse`). */
export interface ProposalResult {
  proposal_id: string;
  hypothesis_id?: string | null;
  status?: string | null;
  summary?: string | null;
  rationale?: string | null;
  patch?: string | null;
  expected_effect?: string | null;
  risks: string[];
  validation_plan: string[];
  rollback_plan?: string | null;
  evidence_ids: string[];
  changes: FileChange[];
  human_approval_notice?: string | null;
}

/**
 * Deterministic advisory relationship between two fix proposals
 * (`ProposalRelationshipResponse`, Mission 30.3).
 *
 * `conflict` = strong evidence of incompatible recommendations;
 * `possible_conflict` = meaningful overlap needing engineer review;
 * `related` = shared context only — never proof of compatibility.
 * Advisory only: never merges, ranks, blocks or applies proposals.
 */
export interface ProposalRelationship {
  relationship_id: string;
  proposal_ids: string[];
  classification: string;
  reasons: string[];
  affected_files: string[];
  affected_parameters: string[];
  human_review_required: boolean;
}

/** `GET /investigations/{id}/result` → `InvestigationResultResponse` */
export interface InvestigationResult {
  investigation_id: string;
  status: string;
  current_stage?: string | null;
  completed_at?: string | null;
  result_available: boolean;
  hypotheses: HypothesisResult[];
  evidence: EvidenceResult[];
  verification: VerificationResult[];
  proposals: ProposalResult[];
  /** Deterministic explanation/certainty projection (Mission 30.1). */
  explanation?: InvestigationExplanation | null;
  /** Contextual knowledge references — background only, never evidence. */
  knowledge_references?: KnowledgeReferences | null;
  /** Deterministic proposal relationships — advisory, never blocking. */
  proposal_relationships?: ProposalRelationship[];
  /** GitHub retrieval context; null/absent for bundle-only or legacy runs. */
  github_context?: GitHubContext | null;
  /** Requested GitHub association; null/absent when GitHub was not used. */
  github_association?: GitHubAssociation | null;
}

/* ─────────────────────────────────────────────────────────────────────────
 * Knowledge base (Mission 29.6).
 *
 * Mirrors the allowlisted backend projections — no embeddings, raw chunk
 * contents, credential references or arbitrary metadata ever appear here.
 * ───────────────────────────────────────────────────────────────────────── */

/** Knowledge source kinds (`KNOWLEDGE_SOURCE_TYPES`). */
export type KnowledgeSourceType =
  | "doc"
  | "runbook"
  | "github_issue"
  | "github_pr"
  | "github_doc";

/** Source lifecycle status (`KNOWLEDGE_SOURCE_STATUSES`). */
export type KnowledgeSourceStatus = "active" | "stale" | "deleted";

/** Allowlisted ingestion-pipeline facts (`KnowledgeSourceIngestionInfo`). */
export interface KnowledgeSourceIngestionInfo {
  normalised_chars?: number | null;
  chunk_count?: number | null;
  chunker_version?: string | null;
  embedding_provider?: string | null;
  embedding_model?: string | null;
}

/** Approved GitHub provenance fields (`KnowledgeSourceProvenance`). */
export interface KnowledgeSourceProvenance {
  repo_full_name?: string | null;
  commit_sha?: string | null;
  requested_ref?: string | null;
  path?: string | null;
  blob_url?: string | null;
  file_sha?: string | null;
}

/** One knowledge source summary (`KnowledgeSourceSummaryResponse`). */
export interface KnowledgeSourceSummary {
  source_id: string;
  source_type: KnowledgeSourceType | string;
  uri: string;
  status: KnowledgeSourceStatus | string;
  content_hash: string;
  chunk_count: number;
  created_at?: string | null;
  updated_at?: string | null;
  ingestion?: KnowledgeSourceIngestionInfo | null;
  provenance?: KnowledgeSourceProvenance | null;
}

/** `GET /knowledge/sources` → `ListKnowledgeSourcesResponse`. */
export interface ListKnowledgeSourcesResponse {
  items: KnowledgeSourceSummary[];
  total: number;
  limit: number;
  offset: number;
}

/** `POST /knowledge/sources` request (`IngestKnowledgeSourceRequest`). */
export interface IngestKnowledgeSourceRequest {
  source_type: "doc" | "runbook";
  uri: string;
  content: string;
  metadata?: Record<string, unknown>;
}

/** `POST /knowledge/sources/github` request (`GitHubKnowledgeIngestRequest`). */
export interface GitHubKnowledgeIngestRequest {
  connection_id: string;
  ref: string;
  paths: string[];
}

/** Per-file outcome (`GitHubIngestedFileResponse`). */
export interface GitHubIngestedFile {
  path: string;
  outcome: string;
  source_id?: string | null;
  content_hash?: string | null;
  detail?: string | null;
  source?: KnowledgeSourceSummary | null;
}

/** `POST /knowledge/sources/github` → `GitHubKnowledgeIngestResponse`. */
export interface GitHubKnowledgeIngestResponse {
  connection_id: string;
  /** GitHub repository owner login (from the stored connection). */
  owner: string;
  repo: string;
  requested_ref: string;
  commit_sha: string;
  files: GitHubIngestedFile[];
  outcome_counts: Record<string, number>;
}

/** Standardized error payload (`ErrorResponse`). */
export interface ApiErrorResponse {
  error: string;
  detail: string;
}

/* ─────────────────────────────────────────────────────────────────────────
 * GitHub repository integration (Mission 27.3.2 / 27.3.3).
 *
 * Mirrors the backend allowlist models. Credentials are never accepted or
 * returned: the token is resolved server-side, and `credential_ref` is absent
 * from every response schema, so these interfaces have no credential fields.
 * ───────────────────────────────────────────────────────────────────────── */

/**
 * A persisted GitHub connection (`GitHubConnectionResponse`).
 *
 * `status` is `connected` | `error` | `disabled`; the UI distinguishes these.
 */
export interface GitHubConnection {
  connection_id: string;
  provider: string;
  label: string;
  owner: string;
  repo: string;
  default_branch: string;
  visibility: string;
  status: string;
  scopes: string[];
  last_verified_at?: string | null;
  created_at: string;
  updated_at: string;
}

/** `GET /integrations/github/connections` → `ListConnectionsResponse`. */
export interface ListConnectionsResponse {
  connections: GitHubConnection[];
}

/** `POST /integrations/github/connections` request (`ConnectRepositoryRequest`). */
export interface ConnectRepositoryRequest {
  owner: string;
  repo: string;
  label?: string;
  default_branch?: string;
}

/** `POST /integrations/github/connections/{id}/verify` → `VerifyConnectionResponse`. */
export interface VerifyConnectionResponse {
  connection: GitHubConnection;
  verified: boolean;
  message: string;
  verified_at?: string | null;
}

/** `DELETE /integrations/github/connections/{id}` → `DisconnectConnectionResponse`. */
export interface DisconnectConnectionResponse {
  connection_id: string;
  deleted: boolean;
}

/** Nested `github` provenance carried on GitHub-derived evidence. */
export interface GitHubProvenance {
  owner?: string | null;
  repo?: string | null;
  connection_id?: string | null;
  ref?: string | null;
  commit_sha?: string | null;
  path?: string | null;
  /** Source URL pinned to the resolved commit SHA. */
  source_url?: string | null;
  /** Line anchor (e.g. `#L42`), when the source URL carried one. */
  line_anchor?: string | null;
  retrieved_at?: string | null;
  content_hash?: string | null;
}

/** One skipped file in a GitHub retrieval (`GitHubSkippedFileResponse`). */
export interface GitHubSkippedFile {
  path?: string | null;
  reason?: string | null;
  detail?: string | null;
}

/** A non-fatal GitHub retrieval error (`GitHubContextErrorResponse`). */
export interface GitHubContextError {
  reason?: string | null;
  message?: string | null;
}

/**
 * Investigation-level GitHub retrieval context (`GitHubContextResponse`).
 *
 * Present only when the investigation used a GitHub connection; a bundle-only
 * or legacy investigation carries no `github_context`.
 */
export interface GitHubContext {
  provider?: string | null;
  connection_id?: string | null;
  owner?: string | null;
  repo?: string | null;
  requested_ref?: string | null;
  commit_sha?: string | null;
  retrieved_at?: string | null;
  retrieved_file_count?: number | null;
  evidence_count?: number | null;
  total_bytes?: number | null;
  truncated?: boolean | null;
  truncation_reason?: string | null;
  /** Retrieval status: `success` | `partial` | `failure`. */
  status?: string | null;
  skipped: GitHubSkippedFile[];
  error?: GitHubContextError | null;
}

/** Requested GitHub association (`GitHubAssociationResponse`). */
export interface GitHubAssociation {
  connection_id?: string | null;
  ref?: string | null;
}

/* ─────────────────────────────────────────────────────────────────────────
 * Cookie-session authentication (Mission 28.1.3.3).
 *
 * These mirror the backend /auth/* response models. Only safe user fields are
 * ever returned — no password hashes, token material or session internals.
 * ───────────────────────────────────────────────────────────────────────── */

/** Safe public projection of a user (`AuthUserResponse`). */
export interface AuthUser {
  user_id: string;
  email: string | null;
  display_name: string | null;
  role: string;
}

/** Session metadata returned by `GET /auth/me` (`AuthSessionInfoResponse`). */
export interface AuthSessionInfo {
  expires_at: string;
}

/** `GET /auth/me` response (`AuthMeResponse`). */
export interface AuthMeResponse {
  user: AuthUser;
  session: AuthSessionInfo;
}

/** `POST /auth/login` / `POST /auth/register` response body. */
export interface AuthUserResponse {
  user: AuthUser;
}

/* ─────────────────────────────────────────────────────────────────────────
 * Incident bundle ingestion (POST /incidents).
 * ───────────────────────────────────────────────────────────────────────── */

/** `POST /incidents` response (`IncidentBundleIngestResponse`). */
export interface IncidentBundleIngestResponse {
  incident_id: string;
  bundle_path: string;
  evidence_sources: string[];
}
