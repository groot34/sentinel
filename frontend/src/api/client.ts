/**
 * Thin typed client for the Sentinel 2.0 HTTP API.
 *
 * The base URL is read from `VITE_SENTINEL_API_BASE_URL`. It defaults to an
 * empty string so requests are same-origin, which the Vite dev server proxies
 * to the backend (see `vite.config.ts`). Only set the variable when the
 * frontend is served from a different origin than the API.
 */

import type {
  AcceptedInvestigation,
  IncidentBundleIngestResponse,
  ApprovalSnapshotResponse,
  AuthMeResponse,
  AuthUser,
  AuthUserResponse,
  ConnectRepositoryRequest,
  DisconnectConnectionResponse,
  EventHistoryResponse,
  GitHubConnection,
  GitHubKnowledgeIngestRequest,
  GitHubKnowledgeIngestResponse,
  IngestKnowledgeSourceRequest,
  InvestigationDetail,
  InvestigationResult,
  KnowledgeSourceSummary,
  ListConnectionsResponse,
  ListInvestigationsResponse,
  ListKnowledgeSourcesResponse,
  SubmitApprovalRequest,
  SubmitApprovalResponse,
  VerifyConnectionResponse,
} from "./types";

export const API_BASE_URL: string = (
  import.meta.env.VITE_SENTINEL_API_BASE_URL ?? ""
).replace(/\/+$/, "");

/** Canonical incident-ID rule, shared with the backend request model. */
export const INCIDENT_ID_PATTERN = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$/;

/** Error thrown for any non-2xx API response or transport failure. */
export class ApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(status: number, code: string, detail: string) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
  }
}

/** Build an absolute URL for an API path, honouring the configured base URL. */
export function apiUrl(path: string): string {
  return `${API_BASE_URL}${path}`;
}

/**
 * Parse an error response body into an {@link ApiError}.
 *
 * The backend returns `{"error": <code>, "detail": <message>}`; anything else
 * (HTML error pages, empty bodies, network failures) falls back to a generic
 * message so the UI always has something meaningful to show.
 */
async function toApiError(response: Response): Promise<ApiError> {
  let code = "request_failed";
  let detail = `Request failed with status ${response.status}.`;
  try {
    const body = (await response.json()) as Partial<{
      error: string;
      detail: string;
    }>;
    if (typeof body.error === "string") code = body.error;
    if (typeof body.detail === "string" && body.detail) detail = body.detail;
  } catch {
    // Non-JSON body — keep the generic message built above.
  }
  return new ApiError(response.status, code, detail);
}

/**
 * Window event dispatched whenever the API answers 401. The auth provider
 * listens for it to drop the in-memory session, so an expired/revoked cookie
 * returns the user to the login screen instead of leaving stale UI around.
 * It never triggers a redirect by itself — routing stays declarative.
 */
export const UNAUTHORIZED_EVENT = "sentinel:unauthorized";

interface RawResponse<T> {
  data: T;
  status: number;
}

async function requestRaw<T>(
  path: string,
  init?: RequestInit,
): Promise<RawResponse<T>> {
  let response: Response;
  try {
    // credentials: "include" attaches the HttpOnly session cookie to
    // same-origin requests (and to the configured cross-origin base URL).
    // No token is ever read or stored by frontend code.
    response = await fetch(apiUrl(path), { credentials: "include", ...init });
  } catch {
    throw new ApiError(
      0,
      "network_error",
      `Could not reach the Sentinel API at ${apiUrl(path)}. Is the backend running?`,
    );
  }
  if (!response.ok) {
    if (response.status === 401 && typeof window !== "undefined") {
      window.dispatchEvent(new Event(UNAUTHORIZED_EVENT));
    }
    throw await toApiError(response);
  }
  // 204 carries no body.
  if (response.status === 204) {
    return { data: undefined as T, status: response.status };
  }
  return { data: (await response.json()) as T, status: response.status };
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return (await requestRaw<T>(path, init)).data;
}

/** `GET /investigations` — every stored investigation ID. */
export async function listInvestigations(): Promise<string[]> {
  const data = await request<ListInvestigationsResponse>("/investigations");
  return data.investigations;
}

/** `GET /investigations/{id}` — persisted investigation state. */
export function getInvestigation(id: string): Promise<InvestigationDetail> {
  return request<InvestigationDetail>(
    `/investigations/${encodeURIComponent(id)}`,
  );
}

/** `GET /investigations/{id}/result` — diagnosis (evidence, hypotheses, …). */
export function getInvestigationResult(
  id: string,
): Promise<InvestigationResult> {
  return request<InvestigationResult>(
    `/investigations/${encodeURIComponent(id)}/result`,
  );
}

/** `GET /investigations/{id}/events` (JSON) — durable event history snapshot. */
export function getEventHistory(id: string): Promise<EventHistoryResponse> {
  return request<EventHistoryResponse>(
    `/investigations/${encodeURIComponent(id)}/events`,
    { headers: { Accept: "application/json" } },
  );
}

/**
 * Optional GitHub association for a new investigation.
 *
 * Only the connection *identifier* and an optional ref are ever sent — never a
 * credential. The backend resolves the owner/repository from the stored
 * connection and defaults the ref to the connection's default branch.
 */
export interface CreateInvestigationOptions {
  githubConnectionId?: string;
  githubRef?: string;
}

/**
 * `POST /investigations` — start a real investigation.
 *
 * `Prefer: respond-async` asks the backend to accept the run and return
 * `202 Accepted` immediately, so the UI can navigate straight to the workspace
 * and follow progress over SSE instead of blocking on the whole pipeline.
 *
 * When `options.githubConnectionId` is supplied, the run is enriched with
 * read-only repository context. Only backend-supported fields are sent, so a
 * bundle-only request is byte-for-byte the previous `{"incident_id": ...}`.
 */
export function createInvestigation(
  incidentId: string,
  options: CreateInvestigationOptions = {},
): Promise<AcceptedInvestigation> {
  const body: Record<string, string> = { incident_id: incidentId };
  if (options.githubConnectionId) {
    body.github_connection_id = options.githubConnectionId;
    if (options.githubRef) body.github_ref = options.githubRef;
  }
  return request<AcceptedInvestigation>("/investigations", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Prefer: "respond-async",
    },
    body: JSON.stringify(body),
  });
}

/**
 * `POST /incidents` — ingest a JSON-inline incident bundle.
 *
 * `files` maps bundle-relative POSIX paths to UTF-8 text content. The backend
 * enforces a strict path allowlist (`logs/application.log`,
 * `metrics/metrics.csv`, `git_diff.patch`, `docker-compose.yml`, `service/**`)
 * and rejects evaluation artefacts such as `ground_truth.md`. Ingestion never
 * starts an investigation — call {@link createInvestigation} afterwards.
 *
 * Requires the deployment to enable `SENTINEL_ALLOW_INCIDENT_INGESTION`;
 * otherwise the endpoint answers 404 `ingestion_disabled`.
 */
export function ingestIncidentBundle(
  incidentId: string,
  files: Record<string, string>,
): Promise<IncidentBundleIngestResponse> {
  return request<IncidentBundleIngestResponse>("/incidents", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ incident_id: incidentId, files }),
  });
}

/** URL of the SSE stream for one investigation (used by `EventSource`). */
export function eventStreamUrl(id: string): string {
  return apiUrl(`/investigations/${encodeURIComponent(id)}/events`);
}

/**
 * `POST /investigations/{id}/approval` — record a human decision for one fix
 * proposal.
 *
 * The backend records the reviewer's decision and returns the persisted
 * approval record. It does NOT apply the patch, write files, commit or deploy;
 * `human_approval_notice` in the response states this explicitly.
 */
export function submitApproval(
  id: string,
  body: SubmitApprovalRequest,
): Promise<SubmitApprovalResponse> {
  return request<SubmitApprovalResponse>(
    `/investigations/${encodeURIComponent(id)}/approval`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

/**
 * `GET /investigations/{id}/approval/{proposalId}/snapshot` — the immutable
 * evidence snapshot captured when the decision was recorded.
 *
 * The backend verifies the snapshot's integrity digest before returning it, so
 * a `snapshot_integrity_failed` error (HTTP 500) means the stored snapshot was
 * corrupted or tampered with. A legacy approval with no snapshot returns
 * `snapshot_available: false` plus an explanatory `message`; current
 * investigation evidence is never substituted for it.
 */
export function getApprovalSnapshot(
  id: string,
  proposalId: string,
): Promise<ApprovalSnapshotResponse> {
  return request<ApprovalSnapshotResponse>(
    `/investigations/${encodeURIComponent(id)}/approval/${encodeURIComponent(proposalId)}/snapshot`,
  );
}

/* ─────────────────────────────────────────────────────────────────────────
 * GitHub repository connections (read-only integrations).
 *
 * These endpoints never accept or return a GitHub credential. The token is
 * resolved server-side; the frontend only ever sends repository coordinates.
 * ───────────────────────────────────────────────────────────────────────── */

/**
 * `GET /integrations/github/connections` — every configured connection.
 *
 * A backend that does not wire the integration returns 503
 * (`github_integration_unavailable`); callers surface that as a normal error so
 * the GitHub experience degrades gracefully instead of blocking the rest of
 * the UI. A malformed/absent `connections` array is treated as empty.
 */
export async function listGitHubConnections(): Promise<GitHubConnection[]> {
  const data = await request<ListConnectionsResponse>(
    "/integrations/github/connections",
  );
  return data.connections ?? [];
}

/** `POST /integrations/github/connections` — connect a repository. */
export function connectGitHubRepository(
  body: ConnectRepositoryRequest,
): Promise<GitHubConnection> {
  return request<GitHubConnection>("/integrations/github/connections", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

/** `POST /integrations/github/connections/{id}/verify` — re-validate access. */
export function verifyGitHubConnection(
  connectionId: string,
): Promise<VerifyConnectionResponse> {
  return request<VerifyConnectionResponse>(
    `/integrations/github/connections/${encodeURIComponent(connectionId)}/verify`,
    { method: "POST" },
  );
}

/**
 * `DELETE /integrations/github/connections/{id}` — disconnect a repository.
 *
 * Disconnect is idempotent: `deleted` reports whether a stored connection was
 * actually removed, and the request succeeds either way.
 */
export function disconnectGitHubConnection(
  connectionId: string,
): Promise<DisconnectConnectionResponse> {
  return request<DisconnectConnectionResponse>(
    `/integrations/github/connections/${encodeURIComponent(connectionId)}`,
    { method: "DELETE" },
  );
}

/* ─────────────────────────────────────────────────────────────────────────
 * Cookie-session authentication endpoints (Mission 28.1.3.3).
 *
 * The browser manages the HttpOnly `sentinel_session` cookie; these helpers
 * only ever send credentials *to* the backend and receive the safe user
 * profile back. Session tokens and password hashes never reach this layer.
 * ───────────────────────────────────────────────────────────────────────── */

/** `GET /auth/me` — validate the current session cookie. */
export function getSession(): Promise<AuthMeResponse> {
  return request<AuthMeResponse>("/auth/me");
}

/** `POST /auth/login` — exchange email/password for a session cookie. */
export async function login(
  email: string,
  password: string,
): Promise<AuthUser> {
  const data = await request<AuthUserResponse>("/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email, password }),
  });
  return data.user;
}

/**
 * `POST /auth/register` — create an account and start a session.
 *
 * Registration may be disabled server-side; the backend then answers 403 with
 * `error: "registration_disabled"`, surfaced to the caller as an ApiError.
 */
export async function register(
  email: string,
  password: string,
  displayName?: string,
): Promise<AuthUser> {
  const body: Record<string, string> = { email, password };
  if (displayName) body.display_name = displayName;
  const data = await request<AuthUserResponse>("/auth/register", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return data.user;
}

/** `POST /auth/logout` — revoke the session and clear the cookie (204). */
export async function logout(): Promise<void> {
  await request<void>("/auth/logout", { method: "POST" });
}

/* ─────────────────────────────────────────────────────────────────────────
 * Knowledge base (Mission 29.6). Owner-scoped reference documents used as
 * RAG context — never incident evidence. No embeddings, chunk contents or
 * credentials are ever returned by these endpoints.
 * ───────────────────────────────────────────────────────────────────────── */

export interface KnowledgeSourceListParams {
  status?: string;
  source_type?: string;
  limit?: number;
  offset?: number;
}

/** `GET /knowledge/sources` — owner-scoped, filterable, paginated. */
export async function listKnowledgeSources(
  params: KnowledgeSourceListParams = {},
): Promise<ListKnowledgeSourcesResponse> {
  const query = new URLSearchParams();
  if (params.status) query.set("status", params.status);
  if (params.source_type) query.set("source_type", params.source_type);
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  const suffix = query.size > 0 ? `?${query.toString()}` : "";
  return request<ListKnowledgeSourcesResponse>(
    `/knowledge/sources${suffix}`,
  );
}

/** `GET /knowledge/sources/{id}` — one source summary (404 if foreign/missing). */
export function getKnowledgeSource(
  sourceId: string,
): Promise<KnowledgeSourceSummary> {
  return request<KnowledgeSourceSummary>(
    `/knowledge/sources/${encodeURIComponent(sourceId)}`,
  );
}

export interface IngestKnowledgeSourceResult {
  source: KnowledgeSourceSummary;
  /** True when the API answered 201 (new source); false for 200 refresh/no-op. */
  created: boolean;
}

/**
 * `POST /knowledge/sources` — ingest a local doc/runbook.
 *
 * The backend is idempotent: identical content is a no-op and changed
 * content refreshes atomically. 201 means a new source was created; 200
 * means an existing source was updated or left unchanged — the response
 * does not distinguish those two, so callers should word it accordingly.
 */
export async function ingestKnowledgeSource(
  body: IngestKnowledgeSourceRequest,
): Promise<IngestKnowledgeSourceResult> {
  const { data, status } = await requestRaw<KnowledgeSourceSummary>(
    "/knowledge/sources",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
  return { source: data, created: status === 201 };
}

/**
 * `POST /knowledge/sources/github` — ingest explicit files from an existing
 * connection. Per-file outcomes may be mixed; inspect `outcome_counts`.
 */
export function ingestGitHubKnowledgeSources(
  body: GitHubKnowledgeIngestRequest,
): Promise<GitHubKnowledgeIngestResponse> {
  return request<GitHubKnowledgeIngestResponse>(
    "/knowledge/sources/github",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
  );
}

/** `DELETE /knowledge/sources/{id}` — owner-scoped hard delete (204). */
export async function deleteKnowledgeSource(
  sourceId: string,
): Promise<void> {
  await request<void>(
    `/knowledge/sources/${encodeURIComponent(sourceId)}`,
    { method: "DELETE" },
  );
}
