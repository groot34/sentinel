import { useCallback, useEffect, useMemo, useState } from "react";

import {
  ApiError,
  deleteKnowledgeSource,
  getKnowledgeSource,
  ingestGitHubKnowledgeSources,
  ingestKnowledgeSource,
  listGitHubConnections,
  listKnowledgeSources,
} from "../api/client";
import type {
  GitHubConnection,
  GitHubKnowledgeIngestResponse,
  KnowledgeSourceSummary,
} from "../api/types";
import { EmptyState, ErrorState, LoadingState } from "../components/States";
import { formatTimestamp } from "../lib/format";
import { githubRepoLabel, shortCommitSha } from "../lib/github";
import {
  MAX_DOCUMENT_BYTES,
  MAX_GITHUB_PATHS,
  batchOutcomeKind,
  describeKnowledgeError,
  fileOutcomeLabel,
  fileOutcomeTone,
  parseRepoPaths,
  sourceStatusLabel,
  sourceStatusTone,
  sourceTypeLabel,
} from "../lib/knowledge";

const PAGE_SIZE = 20;

const SOURCE_TYPE_OPTIONS = [
  { value: "", label: "All types" },
  { value: "doc", label: "Document" },
  { value: "runbook", label: "Runbook" },
  { value: "github_doc", label: "GitHub doc" },
  { value: "github_issue", label: "GitHub issue" },
  { value: "github_pr", label: "GitHub PR" },
];

const SOURCE_STATUS_OPTIONS = [
  { value: "", label: "All statuses" },
  { value: "active", label: "Active" },
  { value: "stale", label: "Stale" },
  { value: "deleted", label: "Deleted" },
];

/** UTF-8 byte length of a string (matches the backend's 1 MiB input cap). */
function utf8Bytes(value: string): number {
  return new TextEncoder().encode(value).length;
}

interface DetailState {
  loading: boolean;
  source: KnowledgeSourceSummary | null;
  error: string | null;
}

/**
 * Knowledge Base — owner-scoped reference documents used as RAG context.
 *
 * Lists, filters, inspects, ingests (local paste or explicit GitHub files)
 * and deletes knowledge sources through the authenticated API. Reference
 * knowledge is supplementary context only — it is never incident evidence.
 */
export function KnowledgePage() {
  // ── Source list ──────────────────────────────────────────────────────
  const [sources, setSources] = useState<KnowledgeSourceSummary[] | null>(null);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState("");
  const [typeFilter, setTypeFilter] = useState("");
  const [offset, setOffset] = useState(0);
  const [notice, setNotice] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const data = await listKnowledgeSources({
        status: statusFilter || undefined,
        source_type: typeFilter || undefined,
        limit: PAGE_SIZE,
        offset,
      });
      setSources(data.items ?? []);
      setTotal(data.total ?? 0);
    } catch (error) {
      setLoadError(describeKnowledgeError(error));
      setSources(null);
    } finally {
      setLoading(false);
    }
  }, [statusFilter, typeFilter, offset]);

  useEffect(() => {
    void load();
  }, [load]);

  function changeFilter(setter: (v: string) => void, value: string) {
    setter(value);
    setOffset(0);
    setNotice(null);
    setActionError(null);
  }

  // ── Source detail ────────────────────────────────────────────────────
  const [detail, setDetail] = useState<DetailState | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);

  async function openDetail(sourceId: string) {
    setDetail({ loading: true, source: null, error: null });
    setConfirmDeleteId(null);
    try {
      const source = await getKnowledgeSource(sourceId);
      setDetail({ loading: false, source, error: null });
    } catch (error) {
      setDetail({
        loading: false,
        source: null,
        error: describeKnowledgeError(error),
      });
    }
  }

  async function handleDelete(sourceId: string) {
    setDeleting(true);
    setActionError(null);
    try {
      await deleteKnowledgeSource(sourceId);
      setConfirmDeleteId(null);
      setDetail(null);
      setNotice("Knowledge source deleted.");
      await load();
    } catch (error) {
      setActionError(describeKnowledgeError(error));
      setConfirmDeleteId(null);
      // A 404 means it is already gone — refresh to reflect reality.
      if (error instanceof ApiError && error.status === 404) {
        setDetail(null);
        await load();
      }
    } finally {
      setDeleting(false);
    }
  }

  // ── Local document ingestion ─────────────────────────────────────────
  const [docType, setDocType] = useState<"doc" | "runbook">("doc");
  const [docUri, setDocUri] = useState("");
  const [docContent, setDocContent] = useState("");
  const [docMetadata, setDocMetadata] = useState("");
  const [docError, setDocError] = useState<string | null>(null);
  const [docSubmitting, setDocSubmitting] = useState(false);
  const docBytes = useMemo(() => utf8Bytes(docContent), [docContent]);

  async function handleIngestDoc(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setDocError(null);
    setNotice(null);
    setActionError(null);

    const uri = docUri.trim();
    if (!uri) {
      setDocError("A source URI is required (e.g. docs/architecture.md).");
      return;
    }
    if (!docContent.trim()) {
      setDocError("Document content cannot be empty.");
      return;
    }
    if (docBytes > MAX_DOCUMENT_BYTES) {
      setDocError(
        `Document is ${docBytes.toLocaleString()} bytes — the limit is ` +
          `${MAX_DOCUMENT_BYTES.toLocaleString()} bytes (1 MiB).`,
      );
      return;
    }
    let metadata: Record<string, unknown> | undefined;
    if (docMetadata.trim()) {
      try {
        const parsed: unknown = JSON.parse(docMetadata);
        if (typeof parsed !== "object" || parsed === null || Array.isArray(parsed)) {
          setDocError("Metadata must be a JSON object.");
          return;
        }
        metadata = parsed as Record<string, unknown>;
      } catch {
        setDocError("Metadata is not valid JSON.");
        return;
      }
    }

    setDocSubmitting(true);
    try {
      const result = await ingestKnowledgeSource({
        source_type: docType,
        uri,
        content: docContent,
        ...(metadata ? { metadata } : {}),
      });
      const verb = result.created
        ? "Created"
        : "Source already existed — content refreshed or already up to date";
      setNotice(`${verb}: ${result.source.uri}`);
      setDocUri("");
      setDocContent("");
      setDocMetadata("");
      await load();
    } catch (error) {
      setDocError(describeKnowledgeError(error));
    } finally {
      setDocSubmitting(false);
    }
  }

  // ── GitHub ingestion ─────────────────────────────────────────────────
  const [connections, setConnections] = useState<GitHubConnection[] | null>(null);
  const [connectionsError, setConnectionsError] = useState<string | null>(null);
  const [ghConnectionId, setGhConnectionId] = useState("");
  const [ghRef, setGhRef] = useState("");
  const [ghPaths, setGhPaths] = useState("");
  const [ghError, setGhError] = useState<string | null>(null);
  const [ghSubmitting, setGhSubmitting] = useState(false);
  const [ghResult, setGhResult] = useState<GitHubKnowledgeIngestResponse | null>(null);

  const connectedRepos = useMemo(
    () => (connections ?? []).filter((c) => c.status === "connected"),
    [connections],
  );

  useEffect(() => {
    let cancelled = false;
    listGitHubConnections()
      .then((list) => {
        if (cancelled) return;
        setConnections(list);
        const first = list.find((c) => c.status === "connected");
        if (first) {
          setGhConnectionId(first.connection_id);
          setGhRef(first.default_branch || "");
        }
      })
      .catch((error) => {
        if (!cancelled) setConnectionsError(describeKnowledgeError(error));
      });
    return () => {
      cancelled = true;
    };
  }, []);

  function selectConnection(connectionId: string) {
    setGhConnectionId(connectionId);
    const conn = connectedRepos.find((c) => c.connection_id === connectionId);
    if (conn?.default_branch && !ghRef.trim()) {
      setGhRef(conn.default_branch);
    }
  }

  async function handleIngestGitHub(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setGhError(null);
    setGhResult(null);
    setNotice(null);
    setActionError(null);

    if (!ghConnectionId) {
      setGhError("Choose a connected GitHub repository.");
      return;
    }
    const ref = ghRef.trim();
    if (!ref) {
      setGhError("A git ref is required (e.g. main).");
      return;
    }
    const parsed = parseRepoPaths(ghPaths);
    if (parsed.error) {
      setGhError(parsed.error);
      return;
    }

    setGhSubmitting(true);
    try {
      const result = await ingestGitHubKnowledgeSources({
        connection_id: ghConnectionId,
        ref,
        paths: parsed.paths,
      });
      setGhResult(result);
      const kind = batchOutcomeKind(result.outcome_counts ?? {});
      if (kind === "success") {
        setNotice(
          `Ingested ${parsed.paths.length} file(s) from ` +
            `${result.owner}/${result.repo}@${result.requested_ref}.`,
        );
      } else if (kind === "partial") {
        setNotice(
          `Partial ingestion from ${result.owner}/${result.repo}: ` +
            "some files were skipped or failed — see details below.",
        );
      } else {
        setGhError(
          `No files were ingested from ${result.owner}/${result.repo}. ` +
            "See per-file outcomes below.",
        );
      }
      await load();
    } catch (error) {
      setGhError(describeKnowledgeError(error));
    } finally {
      setGhSubmitting(false);
    }
  }

  const ghKind = ghResult ? batchOutcomeKind(ghResult.outcome_counts ?? {}) : null;
  const pageStart = total === 0 ? 0 : offset + 1;
  const pageEnd = Math.min(offset + PAGE_SIZE, total);

  return (
    <section className="page">
      <div className="page__head">
        <div>
          <h1>Knowledge base</h1>
          <p className="page__subtitle">
            Reference documents and runbooks used as supplementary context
            during investigations. Knowledge is never treated as incident
            evidence.
          </p>
        </div>
      </div>

      {notice && (
        <div className="alert alert--info" role="status">
          {notice}
        </div>
      )}
      {actionError && (
        <div className="alert alert--error" role="alert">
          {actionError}
        </div>
      )}

      {/* ── Add local document ─────────────────────────────────────── */}
      <form className="card form" onSubmit={handleIngestDoc} noValidate>
        <h2>Add a document</h2>
        <p className="muted">
          Paste a document or runbook (maximum 1 MiB). It is chunked and
          embedded locally; identical content is not duplicated.
        </p>
        <div className="field-grid">
          <div className="field">
            <label htmlFor="kb_type">Type</label>
            <select
              id="kb_type"
              className="input"
              value={docType}
              onChange={(e) => setDocType(e.target.value as "doc" | "runbook")}
              disabled={docSubmitting}
            >
              <option value="doc">Document</option>
              <option value="runbook">Runbook</option>
            </select>
          </div>
          <div className="field">
            <label htmlFor="kb_uri">Source URI</label>
            <input
              id="kb_uri"
              className="input"
              type="text"
              autoComplete="off"
              placeholder="docs/architecture.md"
              value={docUri}
              onChange={(e) => setDocUri(e.target.value)}
              disabled={docSubmitting}
            />
          </div>
        </div>
        <div className="field">
          <label htmlFor="kb_content">Content</label>
          <textarea
            id="kb_content"
            className="input"
            rows={8}
            placeholder="Paste the document text here…"
            value={docContent}
            onChange={(e) => setDocContent(e.target.value)}
            disabled={docSubmitting}
          />
          <p className="muted">
            {docBytes.toLocaleString()} / {MAX_DOCUMENT_BYTES.toLocaleString()}{" "}
            bytes (UTF-8)
          </p>
        </div>
        <div className="field">
          <label htmlFor="kb_metadata">Metadata (optional JSON)</label>
          <input
            id="kb_metadata"
            className="input"
            type="text"
            autoComplete="off"
            placeholder='{"team": "platform"}'
            value={docMetadata}
            onChange={(e) => setDocMetadata(e.target.value)}
            disabled={docSubmitting}
          />
        </div>
        {docError && (
          <div className="alert alert--error" role="alert">
            {docError}
          </div>
        )}
        <div className="form__actions">
          <button
            type="submit"
            className="button button--primary"
            disabled={docSubmitting}
          >
            {docSubmitting ? "Ingesting…" : "Ingest document"}
          </button>
        </div>
      </form>

      {/* ── Add from GitHub ────────────────────────────────────────── */}
      <form className="card form" onSubmit={handleIngestGitHub} noValidate>
        <h2>Add files from GitHub</h2>
        <p className="muted">
          Ingest explicit files from a connected repository. The ref is pinned
          to a single commit; up to {MAX_GITHUB_PATHS} paths per batch. No
          repository crawling.
        </p>
        {connectionsError && (
          <div className="alert alert--error" role="alert">
            {connectionsError}
          </div>
        )}
        {!connectionsError && connections !== null && connectedRepos.length === 0 && (
          <p className="muted">
            No connected repositories —{" "}
            <a href="/connections">manage GitHub connections</a> first.
          </p>
        )}
        <div className="field-grid">
          <div className="field">
            <label htmlFor="kb_gh_conn">Repository</label>
            <select
              id="kb_gh_conn"
              className="input"
              value={ghConnectionId}
              onChange={(e) => selectConnection(e.target.value)}
              disabled={ghSubmitting || connectedRepos.length === 0}
            >
              {connectedRepos.map((c) => (
                <option key={c.connection_id} value={c.connection_id}>
                  {githubRepoLabel(c.owner, c.repo) ?? c.connection_id}
                </option>
              ))}
            </select>
          </div>
          <div className="field">
            <label htmlFor="kb_gh_ref">Git ref</label>
            <input
              id="kb_gh_ref"
              className="input"
              type="text"
              autoComplete="off"
              placeholder="main"
              value={ghRef}
              onChange={(e) => setGhRef(e.target.value)}
              disabled={ghSubmitting}
            />
          </div>
        </div>
        <div className="field">
          <label htmlFor="kb_gh_paths">
            File paths (one per line, max {MAX_GITHUB_PATHS})
          </label>
          <textarea
            id="kb_gh_paths"
            className="input"
            rows={4}
            placeholder={"README.md\ndocs/architecture.md"}
            value={ghPaths}
            onChange={(e) => setGhPaths(e.target.value)}
            disabled={ghSubmitting}
          />
        </div>
        {ghError && (
          <div className="alert alert--error" role="alert">
            {ghError}
          </div>
        )}
        <div className="form__actions">
          <button
            type="submit"
            className="button button--primary"
            disabled={
              ghSubmitting ||
              connectedRepos.length === 0 ||
              connections === null
            }
          >
            {ghSubmitting ? "Ingesting…" : "Ingest from GitHub"}
          </button>
        </div>
      </form>

      {/* ── GitHub batch result ────────────────────────────────────── */}
      {ghResult && (
        <div className="card">
          <h2>GitHub ingestion result</h2>
          <p className="muted">
            {githubRepoLabel(ghResult.owner, ghResult.repo)} @{" "}
            {ghResult.requested_ref} — pinned commit{" "}
            <span className="mono" title={ghResult.commit_sha}>
              {shortCommitSha(ghResult.commit_sha)}
            </span>
          </p>
          {ghKind === "partial" && (
            <div className="alert alert--warn" role="status">
              Partial success — some files were skipped or failed. Review the
              per-file outcomes below.
            </div>
          )}
          {ghKind === "failure" && (
            <div className="alert alert--error" role="alert">
              No files in this batch were ingested.
            </div>
          )}
          <ul className="cards">
            {ghResult.files.map((f) => (
              <li key={f.path} className="card card--nested">
                <div className="card__head">
                  <span className="mono">{f.path}</span>
                  <span className={`badge badge--${fileOutcomeTone(f.outcome)}`}>
                    {fileOutcomeLabel(f.outcome)}
                  </span>
                </div>
                {f.detail && <p className="card__body muted">{f.detail}</p>}
              </li>
            ))}
          </ul>
        </div>
      )}

      {/* ── Source list ────────────────────────────────────────────── */}
      <div className="card">
        <div className="card__head">
          <h2>Sources</h2>
          <div className="field-grid" style={{ marginBottom: 0 }}>
            <div className="field">
              <label htmlFor="kb_f_type" className="sr-only">
                Filter by type
              </label>
              <select
                id="kb_f_type"
                className="input"
                value={typeFilter}
                onChange={(e) => changeFilter(setTypeFilter, e.target.value)}
              >
                {SOURCE_TYPE_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="field">
              <label htmlFor="kb_f_status" className="sr-only">
                Filter by status
              </label>
              <select
                id="kb_f_status"
                className="input"
                value={statusFilter}
                onChange={(e) => changeFilter(setStatusFilter, e.target.value)}
              >
                {SOURCE_STATUS_OPTIONS.map((o) => (
                  <option key={o.value} value={o.value}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
          </div>
        </div>

        {loading && <LoadingState message="Loading knowledge sources…" />}

        {!loading && loadError && (
          <ErrorState
            title="Could not load knowledge sources"
            message={loadError}
            onRetry={() => void load()}
          />
        )}

        {!loading && !loadError && sources && sources.length === 0 && (
          <EmptyState
            title="No knowledge sources"
            message="Add a document above or ingest files from a connected GitHub repository to build your knowledge base."
          />
        )}

        {!loading && !loadError && sources && sources.length > 0 && (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th scope="col">Source</th>
                    <th scope="col">Type</th>
                    <th scope="col">Status</th>
                    <th scope="col">Chunks</th>
                    <th scope="col">Updated</th>
                    <th scope="col" aria-label="Actions" />
                  </tr>
                </thead>
                <tbody>
                  {sources.map((s) => (
                    <tr key={s.source_id} className="table__row">
                      <td className="table__title">
                        <span className="mono">{s.uri}</span>
                        {s.provenance?.repo_full_name && (
                          <span className="muted">
                            {" "}
                            · {s.provenance.repo_full_name}
                            {s.provenance.commit_sha
                              ? ` @${shortCommitSha(s.provenance.commit_sha)}`
                              : ""}
                          </span>
                        )}
                      </td>
                      <td>{sourceTypeLabel(s.source_type)}</td>
                      <td>
                        <span
                          className={`badge badge--${sourceStatusTone(s.status)}`}
                          title={s.status}
                        >
                          {sourceStatusLabel(s.status)}
                        </span>
                      </td>
                      <td>{s.chunk_count}</td>
                      <td>{formatTimestamp(s.updated_at)}</td>
                      <td className="table__actions">
                        <button
                          type="button"
                          className="button button--ghost"
                          onClick={() => void openDetail(s.source_id)}
                        >
                          Details
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            <div className="pager">
              <span className="muted">
                {pageStart}–{pageEnd} of {total}
              </span>
              <div className="approval__actions">
                <button
                  type="button"
                  className="button button--ghost"
                  disabled={offset === 0 || loading}
                  onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
                >
                  Previous
                </button>
                <button
                  type="button"
                  className="button button--ghost"
                  disabled={pageEnd >= total || loading}
                  onClick={() => setOffset(offset + PAGE_SIZE)}
                >
                  Next
                </button>
              </div>
            </div>
          </>
        )}
      </div>

      {/* ── Source detail ───────────────────────────────────────────── */}
      {detail && (
        <div className="card">
          <div className="card__head">
            <h2>Source detail</h2>
            <button
              type="button"
              className="button button--ghost"
              onClick={() => setDetail(null)}
            >
              Close
            </button>
          </div>
          {detail.loading && <LoadingState message="Loading source…" />}
          {detail.error && (
            <ErrorState
              title="Could not load source"
              message={detail.error}
            />
          )}
          {detail.source && (
            <>
              <div className="evidence__meta-grid">
                <div className="evidence__meta">
                  <span className="evidence__meta-label">URI</span>
                  <span className="evidence__meta-value mono">
                    {detail.source.uri}
                  </span>
                </div>
                <div className="evidence__meta">
                  <span className="evidence__meta-label">Type</span>
                  <span className="evidence__meta-value">
                    {sourceTypeLabel(detail.source.source_type)}
                  </span>
                </div>
                <div className="evidence__meta">
                  <span className="evidence__meta-label">Status</span>
                  <span className="evidence__meta-value">
                    <span
                      className={`badge badge--${sourceStatusTone(detail.source.status)}`}
                    >
                      {sourceStatusLabel(detail.source.status)}
                    </span>
                  </span>
                </div>
                <div className="evidence__meta">
                  <span className="evidence__meta-label">Chunks</span>
                  <span className="evidence__meta-value">
                    {detail.source.chunk_count}
                  </span>
                </div>
                <div className="evidence__meta">
                  <span className="evidence__meta-label">Content hash</span>
                  <span className="evidence__meta-value mono">
                    {detail.source.content_hash.slice(0, 12)}…
                  </span>
                </div>
                <div className="evidence__meta">
                  <span className="evidence__meta-label">Created</span>
                  <span className="evidence__meta-value">
                    {formatTimestamp(detail.source.created_at)}
                  </span>
                </div>
                <div className="evidence__meta">
                  <span className="evidence__meta-label">Updated</span>
                  <span className="evidence__meta-value">
                    {formatTimestamp(detail.source.updated_at)}
                  </span>
                </div>
              </div>

              {detail.source.ingestion && (
                <div className="evidence__meta-grid">
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Embedder</span>
                    <span className="evidence__meta-value mono">
                      {detail.source.ingestion.embedding_provider ?? "—"}
                      {detail.source.ingestion.embedding_model
                        ? ` / ${detail.source.ingestion.embedding_model}`
                        : ""}
                    </span>
                  </div>
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Chunker</span>
                    <span className="evidence__meta-value mono">
                      {detail.source.ingestion.chunker_version ?? "—"}
                    </span>
                  </div>
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Normalised chars</span>
                    <span className="evidence__meta-value">
                      {detail.source.ingestion.normalised_chars ?? "—"}
                    </span>
                  </div>
                </div>
              )}

              {detail.source.provenance && (
                <div className="evidence__meta-grid">
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Repository</span>
                    <span className="evidence__meta-value mono">
                      {detail.source.provenance.repo_full_name ?? "—"}
                    </span>
                  </div>
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Path</span>
                    <span className="evidence__meta-value mono">
                      {detail.source.provenance.path ?? "—"}
                    </span>
                  </div>
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Ref</span>
                    <span className="evidence__meta-value mono">
                      {detail.source.provenance.requested_ref ?? "—"}
                    </span>
                  </div>
                  <div className="evidence__meta">
                    <span className="evidence__meta-label">Commit</span>
                    <span
                      className="evidence__meta-value mono"
                      title={detail.source.provenance.commit_sha ?? undefined}
                    >
                      {shortCommitSha(detail.source.provenance.commit_sha) ?? "—"}
                    </span>
                  </div>
                </div>
              )}

              <div className="approval__actions">
                {confirmDeleteId === detail.source.source_id ? (
                  <>
                    <span className="muted">
                      Delete <span className="mono">{detail.source.uri}</span>{" "}
                      and all its chunks? This cannot be undone.
                    </span>
                    <button
                      type="button"
                      className="button button--danger"
                      disabled={deleting}
                      onClick={() =>
                        void handleDelete(detail.source!.source_id)
                      }
                    >
                      {deleting ? "Deleting…" : "Confirm delete"}
                    </button>
                    <button
                      type="button"
                      className="button button--ghost"
                      disabled={deleting}
                      onClick={() => setConfirmDeleteId(null)}
                    >
                      Cancel
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="button button--danger"
                    onClick={() => setConfirmDeleteId(detail.source!.source_id)}
                  >
                    Delete source
                  </button>
                )}
              </div>
            </>
          )}
        </div>
      )}
    </section>
  );
}
