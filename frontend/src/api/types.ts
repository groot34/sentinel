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

/** One persisted hypothesis (`HypothesisResultResponse`). */
export interface HypothesisResult {
  hypothesis_id: string;
  claim: string;
  evidence_ids: string[];
  verdict?: string | null;
  supporting_reasoning?: string | null;
  falsification_criteria: string[];
  verification_plan: string[];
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
  /** GitHub retrieval context; null/absent for bundle-only or legacy runs. */
  github_context?: GitHubContext | null;
  /** Requested GitHub association; null/absent when GitHub was not used. */
  github_association?: GitHubAssociation | null;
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
