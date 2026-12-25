import { useCallback, useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";

import {
  ApiError,
  INCIDENT_ID_PATTERN,
  createInvestigation,
  ingestIncidentBundle,
  listGitHubConnections,
} from "../api/client";
import type { GitHubConnection } from "../api/types";
import { GitHubUrlInput } from "../components/GitHubUrlInput";
import { githubRepoLabel, shortCommitSha } from "../lib/github";
import {
  collectGitHubEvidence,
  type GitHubCollectionResult,
  type GitHubRepoMetadata,
} from "../lib/githubProvider";
import {
  EMPTY_BUNDLE_DRAFT,
  buildBundleFiles,
  readCodeFiles,
  validateBundleDraft,
  type BundleDraft,
} from "../lib/bundle";

/** Return the first validation message for an incident ID, or null when valid. */
export function validateIncidentId(value: string): string | null {
  const trimmed = value.trim();
  if (!trimmed) return "An incident ID is required.";
  if (!INCIDENT_ID_PATTERN.test(trimmed)) {
    return (
      "Use 1–128 characters: letters, digits, hyphen or underscore, " +
      "starting with a letter or digit."
    );
  }
  return null;
}

/**
 * Validate the optional GitHub selection.
 *
 * GitHub is optional, but once it is switched on a connection is required: the
 * UI never silently drops back to bundle-only mode when the user asked for
 * repository context.
 */
export function validateGitHubSelection(
  enabled: boolean,
  connectionId: string,
): string | null {
  if (!enabled) return null;
  if (!connectionId.trim()) {
    return "Select a GitHub connection, or turn GitHub integration off.";
  }
  return null;
}

/** Turn a failed submission into a helpful, human-readable message. */
export function describeSubmitError(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case "incident_not_found":
        return (
          `${error.message} The incident bundle must already exist in the ` +
          "backend's incidents directory."
        );
      case "github_connection_unusable":
        return (
          `${error.message} Verify the connection on the GitHub connections ` +
          "page, or start the investigation without GitHub."
        );
      case "connection_not_found":
        return (
          `${error.message} It may have been disconnected; refresh the GitHub ` +
          "connections list."
        );
      case "github_integration_unavailable":
        return `${error.message} Start the investigation without GitHub instead.`;
      case "network_error":
        return error.message;
      case "ingestion_disabled":
        return (
          `${error.message} Bundle upload is not enabled on this ` +
          "deployment — use an existing incident ID instead."
        );
      case "invalid_file_path":
      case "invalid_ingest_request":
      case "invalid_incident_bundle":
      case "payload_too_large":
        return `${error.message} Check the bundle file paths and sizes.`;
      case "conflict":
        return (
          `${error.message} Pick a different incident ID, or investigate ` +
          "the existing bundle by its ID."
        );
      case "storage_unavailable":
        return `${error.message} Try again in a moment.`;
      default:
        return `${error.message} (${error.code})`;
    }
  }
  if (error instanceof Error) return error.message;
  return "The investigation could not be started.";
}

/**
 * Create Investigation form.
 *
 * Posts to `POST /investigations` with the backend's exact request shape and
 * `Prefer: respond-async`, so the run is accepted immediately and the workspace
 * can follow it over SSE. A successful run is navigated to by its ID.
 *
 * GitHub enrichment is optional: when switched on, an existing connection (and
 * an optional branch/tag/commit ref) is attached. The connections list is only
 * fetched once GitHub is enabled, so a bundle-only submission is unchanged.
 */
export function CreateInvestigationPage() {
  const navigate = useNavigate();
  const [incidentId, setIncidentId] = useState("");
  const [mode, setMode] = useState<"existing" | "new">("new");
  const [draft, setDraft] = useState<BundleDraft>(EMPTY_BUNDLE_DRAFT);
  const [codeInputKey, setCodeInputKey] = useState(0);
  const [touched, setTouched] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const [githubEnabled, setGithubEnabled] = useState(false);
  const [connections, setConnections] = useState<GitHubConnection[] | null>(null);
  const [connectionsLoading, setConnectionsLoading] = useState(false);
  const [connectionsError, setConnectionsError] = useState<string | null>(null);
  const [selectedConnectionId, setSelectedConnectionId] = useState("");
  const [githubRef, setGithubRef] = useState("");
  const [githubUrlMetadata, setGithubUrlMetadata] = useState<GitHubRepoMetadata | null>(null);
  const [githubCollection, setGithubCollection] = useState<{
    status: "idle" | "loading" | "ok" | "error";
    result: GitHubCollectionResult | null;
    error: string | null;
  }>({ status: "idle", result: null, error: null });

  const validationError = useMemo(() => validateIncidentId(incidentId), [incidentId]);
  const bundleError = useMemo(
    () => (mode === "new" ? validateBundleDraft(draft) : null),
    [mode, draft],
  );
  const showValidationError = touched && validationError !== null;

  const githubValidationError = useMemo(() => {
    if (!githubEnabled) return null;
    // Allow either a connection OR a resolved URL
    if (!selectedConnectionId.trim() && !githubUrlMetadata) {
      return "Select a GitHub connection or paste a repository URL.";
    }
    return null;
  }, [githubEnabled, selectedConnectionId, githubUrlMetadata]);

  const loadConnections = useCallback(async () => {
    setConnectionsLoading(true);
    setConnectionsError(null);
    try {
      const loaded = await listGitHubConnections();
      setConnections(loaded);
      // Only auto-select a single *usable* connection. Unusable connections
      // (error/disabled) are never auto-selected, and multiple usable
      // connections require an explicit choice from the operator.
      const connected = loaded.filter((c) => c.status === "connected");
      if (connected.length === 1) {
        setSelectedConnectionId((current) => current || connected[0].connection_id);
      }
    } catch (error) {
      setConnectionsError(
        error instanceof ApiError ? error.message : "Could not load connections.",
      );
      setConnections(null);
    } finally {
      setConnectionsLoading(false);
    }
  }, []);

  // Fetch the connections lazily — only once GitHub is switched on — so a
  // bundle-only investigation never issues a GitHub request.
  useEffect(() => {
    if (githubEnabled && connections === null && !connectionsLoading && !connectionsError) {
      void loadConnections();
    }
  }, [githubEnabled, connections, connectionsLoading, connectionsError, loadConnections]);

  const selectedConnection = useMemo(
    () =>
      connections?.find((c) => c.connection_id === selectedConnectionId) ?? null,
    [connections, selectedConnectionId],
  );

  async function handleCodeFiles(event: React.ChangeEvent<HTMLInputElement>) {
    const files = event.target.files;
    if (!files || files.length === 0) return;
    const codeFiles = await readCodeFiles(files);
    setDraft((d) => ({ ...d, codeFiles: [...d.codeFiles, ...codeFiles] }));
    // Reset the input so picking the same folder again still fires onChange.
    event.target.value = "";
    setCodeInputKey((k) => k + 1);
  }

  async function handleCollectGitHub() {
    if (!githubUrlMetadata) return;
    setGithubCollection({ status: "loading", result: null, error: null });
    try {
      const result = await collectGitHubEvidence(
        `${githubUrlMetadata.owner}/${githubUrlMetadata.repo}`,
        githubUrlMetadata.ref || githubUrlMetadata.default_branch,
      );
      setGithubCollection({ status: "ok", result, error: null });
    } catch (error) {
      setGithubCollection({
        status: "error",
        result: null,
        error: error instanceof Error ? error.message : "Collection failed.",
      });
    }
  }

  async function handleSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setTouched(true);
    setSubmitError(null);
    if (validationError || githubValidationError) return;
    if (mode === "new" && bundleError) return;

    setSubmitting(true);
    try {
      if (mode === "new") {
        const files = buildBundleFiles(draft);

        // A collected GitHub URL (no saved connection) merges into the
        // bundle as service/ files plus a provenance.json manifest.
        // Manual uploads win on path collisions; a failed or skipped
        // collection never blocks the supplied evidence.
        const collected =
          githubEnabled && githubUrlMetadata && !selectedConnectionId
            ? githubCollection.result
            : null;
        if (collected) {
          for (const item of collected.evidence) {
            if (!(item.source_path in files)) {
              files[item.source_path] = item.content;
            }
          }
          files["provenance.json"] = JSON.stringify(
            {
              version: 1,
              sources: [
                {
                  type: "github",
                  url: `https://github.com/${githubUrlMetadata!.owner}/${githubUrlMetadata!.repo}`,
                  owner: githubUrlMetadata!.owner,
                  repo: githubUrlMetadata!.repo,
                  requested_ref:
                    githubUrlMetadata!.ref || githubUrlMetadata!.default_branch || null,
                  commit_sha: collected.commit_sha ?? null,
                  collected_files: collected.evidence.map(
                    (e) => e.provenance.repo_path ?? e.source_path,
                  ),
                  warnings: collected.warnings,
                  retrieved_at: new Date().toISOString(),
                },
              ],
            },
            null,
            2,
          );
        }

        await ingestIncidentBundle(incidentId.trim(), files);
      }
      const accepted = await createInvestigation(incidentId.trim(), {
        ...(githubEnabled && selectedConnectionId
          ? { githubConnectionId: selectedConnectionId }
          : {}),
        ...(githubEnabled && githubRef.trim() ? { githubRef: githubRef.trim() } : {}),
      });
      navigate(`/investigations/${encodeURIComponent(accepted.investigation_id)}`);
    } catch (error) {
      setSubmitError(describeSubmitError(error));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <section className="page page--narrow">
      <div className="page__head">
        <div>
          <h1>New investigation</h1>
          <p className="page__subtitle">
            Connect evidence sources or paste logs directly — a source-code
            folder is never required.
          </p>
        </div>
      </div>

      <section className="provider-grid" aria-label="Evidence sources">
        <article className="provider-card">
          <header className="provider-card__head">
            <h2>GitHub</h2>
            <span className="badge badge--ok">Available</span>
          </header>
          <p>
            Paste a public repository URL — Sentinel fetches read-only source
            context automatically. Saved connections enable private repos.
          </p>
          <p className="provider-card__meta">Read-only · public repos anonymous</p>
        </article>
        <article className="provider-card">
          <header className="provider-card__head">
            <h2>Manual evidence</h2>
            <span className="badge badge--ok">Available</span>
          </header>
          <p>
            Paste logs, metrics, diffs or a source folder below. Logs alone are
            enough to start an investigation.
          </p>
          <p className="provider-card__meta">No account needed</p>
        </article>
        <article className="provider-card provider-card--soon">
          <header className="provider-card__head">
            <h2>GitLab</h2>
            <span className="badge badge--muted">Coming soon</span>
          </header>
          <p>Repository context from GitLab — planned via the same provider contract.</p>
        </article>
        <article className="provider-card provider-card--soon">
          <header className="provider-card__head">
            <h2>Vercel</h2>
            <span className="badge badge--muted">Coming soon</span>
          </header>
          <p>Deployment and runtime logs from Vercel projects — planned.</p>
        </article>
        <article className="provider-card provider-card--soon">
          <header className="provider-card__head">
            <h2>Render</h2>
            <span className="badge badge--muted">Coming soon</span>
          </header>
          <p>Service logs from Render — planned.</p>
        </article>
      </section>

      <form className="card form" onSubmit={handleSubmit} noValidate>
        <fieldset className="field">
          <legend>Incident source</legend>
          <label className="field__radio">
            <input
              type="radio"
              name="incident_mode"
              checked={mode === "new"}
              onChange={() => setMode("new")}
              disabled={submitting}
            />{" "}
            <strong>New incident</strong> — paste or upload your own diagnostic
            data (recommended)
          </label>
          <label className="field__radio">
            <input
              type="radio"
              name="incident_mode"
              checked={mode === "existing"}
              onChange={() => setMode("existing")}
              disabled={submitting}
            />{" "}
            Existing bundle — reuse data already stored on the backend
          </label>
        </fieldset>

        <div className="field">
          <label htmlFor="incident_id">Incident ID</label>
          <input
            id="incident_id"
            name="incident_id"
            type="text"
            autoComplete="off"
            autoFocus
            placeholder={mode === "new" ? "my_checkout_timeout" : "inc_01_n_plus_one_query"}
            value={incidentId}
            aria-invalid={showValidationError}
            aria-describedby="incident_id_help"
            onChange={(event) => setIncidentId(event.target.value)}
            onBlur={() => setTouched(true)}
            disabled={submitting}
          />
          <p id="incident_id_help" className="field__help">
            {mode === "existing" ? (
              <>
                The ID of an incident bundle that already exists in the backend's
                <code> incidents/</code> directory (for example{" "}
                <code>inc_01_n_plus_one_query</code>).
              </>
            ) : (
              <>
                A unique ID for your incident — letters, digits, hyphen or
                underscore. It names the stored bundle; choose something
                memorable like <code>checkout_504_errors</code>.
              </>
            )}
          </p>
          {showValidationError && (
            <p className="field__error" role="alert">
              {validationError}
            </p>
          )}
        </div>

        {mode === "new" && (
          <div className="card card--nested">
            <h2 className="card__title">Incident bundle</h2>
            <p className="field__help">
              Provide whatever diagnostic data you have. At least one channel
              is required; the more evidence, the better the investigation.
              All fields are optional individually.
            </p>

            <div className="field">
              <label htmlFor="bundle_logs">Application logs</label>
              <textarea
                id="bundle_logs"
                className="input input--mono"
                rows={8}
                placeholder={"2026-12-25T10:00:00Z ERROR payment timeout after 30000ms\n2026-12-25T10:00:01Z WARN retrying charge..."}
                value={draft.logs}
                onChange={(e) => setDraft((d) => ({ ...d, logs: e.target.value }))}
                disabled={submitting}
              />
              <p className="field__help">
                Paste log lines — errors, stack traces, request IDs. Stored as{" "}
                <code>logs/application.log</code>.
              </p>
            </div>

            <div className="field">
              <label htmlFor="bundle_metrics">Metrics (CSV)</label>
              <textarea
                id="bundle_metrics"
                className="input input--mono"
                rows={6}
                placeholder={"timestamp,cpu_percent,latency_ms,error_rate\n2026-12-25T10:00:00Z,97.2,1240,0.31"}
                value={draft.metrics}
                onChange={(e) => setDraft((d) => ({ ...d, metrics: e.target.value }))}
                disabled={submitting}
              />
              <p className="field__help">
                First column must be <code>timestamp</code> in ISO-8601 UTC
                (ending <code>Z</code>); every other column numeric. Stored as{" "}
                <code>metrics/metrics.csv</code>.
              </p>
            </div>

            <div className="field">
              <label htmlFor="bundle_diff">Code diff (optional)</label>
              <textarea
                id="bundle_diff"
                className="input input--mono"
                rows={6}
                placeholder={"diff --git a/app.py b/app.py\n@@ ..."}
                value={draft.gitDiff}
                onChange={(e) => setDraft((d) => ({ ...d, gitDiff: e.target.value }))}
                disabled={submitting}
              />
              <p className="field__help">
                The suspicious change — a <code>git diff</code>, patch file, or
                the relevant function before/after. Stored as{" "}
                <code>git_diff.patch</code>.
              </p>
            </div>

            <div className="field">
              <label htmlFor="bundle_code">Source code folder (optional)</label>
              <input
                key={codeInputKey}
                id="bundle_code"
                type="file"
                // @ts-expect-error webkitdirectory is not in React's typings
                webkitdirectory=""
                multiple
                onChange={handleCodeFiles}
                disabled={submitting}
              />
              <p className="field__help">
                Pick the service's source folder — its structure is preserved
                under <code>service/</code>.
              </p>
              {draft.codeFiles.length > 0 && (
                <ul className="bundle-file-list">
                  {draft.codeFiles.map((f) => (
                    <li key={f.path}>
                      <code>{f.path}</code>{" "}
                      <button
                        type="button"
                        className="button button--ghost button--small"
                        onClick={() =>
                          setDraft((d) => ({
                            ...d,
                            codeFiles: d.codeFiles.filter((x) => x.path !== f.path),
                          }))
                        }
                        disabled={submitting}
                      >
                        remove
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>

            {touched && bundleError && (
              <p className="field__error" role="alert">
                {bundleError}
              </p>
            )}
          </div>
        )}

        <div className="field field--check">
          <label htmlFor="github_enabled">
            <input
              id="github_enabled"
              name="github_enabled"
              type="checkbox"
              checked={githubEnabled}
              onChange={(event) => setGithubEnabled(event.target.checked)}
              disabled={submitting}
            />{" "}
            Enrich with a GitHub repository (optional)
          </label>
          <p className="field__help">
            Adds read-only repository context to the diagnosis. Paste a public
            GitHub URL above, or select a saved connection for private repos.
          </p>
        </div>

        {githubEnabled && (
          <>
            <GitHubUrlInput
              onResolved={(metadata) => {
                setGithubUrlMetadata(metadata);
                // A new resolution invalidates any previous collection.
                setGithubCollection({ status: "idle", result: null, error: null });
                // Clear connection selection when URL is used
                setSelectedConnectionId("");
              }}
              disabled={submitting}
            />

            {githubUrlMetadata && (
              <div className="alert alert--info" role="status">
                <strong>Resolved:</strong> {githubUrlMetadata.owner}/{githubUrlMetadata.repo}
                {githubUrlMetadata.ref && ` @ ${githubUrlMetadata.ref}`}
                {githubUrlMetadata.default_branch && !githubUrlMetadata.ref &&
                  ` (default: ${githubUrlMetadata.default_branch})`}
                {githubUrlMetadata.description && (
                  <span className="muted"> — {githubUrlMetadata.description}</span>
                )}
              </div>
            )}

            {githubUrlMetadata && !selectedConnectionId && (
              <div className="field">
                <button
                  type="button"
                  className="button button--secondary"
                  onClick={handleCollectGitHub}
                  disabled={submitting || githubCollection.status === "loading"}
                >
                  {githubCollection.status === "loading"
                    ? "Collecting repository evidence…"
                    : githubCollection.result
                      ? "Re-collect repository evidence"
                      : "Collect repository evidence"}
                </button>
                <p className="field__help">
                  Fetches read-only source files (bounded) from the resolved
                  commit and merges them into this investigation's evidence.
                  Optional — your pasted evidence works without it.
                </p>
              </div>
            )}

            {githubCollection.status === "ok" && githubCollection.result && (
              <div className="alert alert--ok" role="status">
                <strong>Collected {githubCollection.result.count} file
                {githubCollection.result.count === 1 ? "" : "s"}</strong>
                {githubCollection.result.commit_sha && (
                  <span className="muted">
                    {" "}at commit{" "}
                    <code>{shortCommitSha(githubCollection.result.commit_sha)}</code>
                  </span>
                )}
                {githubCollection.result.requested_ref && (
                  <span className="muted">
                    {" "}(ref {githubCollection.result.requested_ref})
                  </span>
                )}
                {githubCollection.result.warnings.length > 0 && (
                  <ul className="collection-warnings">
                    {githubCollection.result.warnings.map((w, i) => (
                      <li key={i} className="muted">{w}</li>
                    ))}
                  </ul>
                )}
                {githubCollection.result.count === 0 && (
                  <p className="muted">
                    No collectable source files found — the repository will not
                    add code context, but the investigation can still proceed.
                  </p>
                )}
              </div>
            )}

            {githubCollection.status === "error" && (
              <div className="alert alert--warn" role="alert">
                <strong>GitHub collection failed:</strong> {githubCollection.error}
                <p className="muted">
                  Repository resolution succeeded, but source files were not
                  imported. Your manually supplied evidence is unaffected —
                  you can still start the investigation, or retry collection.
                </p>
              </div>
            )}

            {connectionsLoading && (
              <p className="muted" role="status">
                Loading GitHub connections…
              </p>
            )}

            {connectionsError && (
              <div className="alert alert--error" role="alert">
                {connectionsError} GitHub enrichment cannot be used right now;
                turn it off to start a bundle-only investigation.
              </div>
            )}

            {!connectionsLoading && !connectionsError && connections && connections.length === 0 && (
              <div className="alert alert--info" role="status">
                No saved GitHub connections. Paste a public repository URL above,
                or add a connection on the{" "}
                <Link to="/connections">GitHub connections</Link> page for private repos.
              </div>
            )}

            {!connectionsLoading && !connectionsError && connections && connections.length > 0 && (
              <>
                <div className="field">
                  <label htmlFor="github_connection">GitHub connection — saved</label>
                  <select
                    id="github_connection"
                    name="github_connection"
                    className="input"
                    value={selectedConnectionId}
                    onChange={(event) => {
                      setSelectedConnectionId(event.target.value);
                      // Clear URL metadata when a connection is selected
                      if (event.target.value) setGithubUrlMetadata(null);
                    }}
                    disabled={submitting}
                  >
                    <option value="">Select a connection…</option>
                    {connections.map((connection) => (
                      <option
                        key={connection.connection_id}
                        value={connection.connection_id}
                        disabled={connection.status !== "connected"}
                      >
                        {githubRepoLabel(connection.owner, connection.repo)}
                        {connection.status !== "connected"
                          ? ` (${connection.status})`
                          : ""}
                      </option>
                    ))}
                  </select>
                </div>

                {selectedConnectionId && (
                  <div className="field">
                    <label htmlFor="github_ref">Reference (optional)</label>
                    <input
                      id="github_ref"
                      name="github_ref"
                      type="text"
                      autoComplete="off"
                      placeholder={selectedConnection?.default_branch ?? "main"}
                      value={githubRef}
                      aria-describedby="github_ref_help"
                      onChange={(event) => setGithubRef(event.target.value)}
                      disabled={submitting}
                    />
                    <p id="github_ref_help" className="field__help">
                      A branch, tag or commit SHA. Leave blank to use the
                      connection's default branch
                      {selectedConnection ? ` (${selectedConnection.default_branch})` : ""}.
                    </p>
                  </div>
                )}
              </>
            )}

            {githubValidationError && (
              <p className="field__error" role="alert">
                {githubValidationError}
              </p>
            )}
          </>
        )}

        {submitError && (
          <div className="alert alert--error" role="alert">
            {submitError}
          </div>
        )}

        <div className="form__actions">
          <button
            type="submit"
            className="button button--primary"
            disabled={submitting}
          >
            {submitting ? "Starting…" : "Start investigation"}
          </button>
          <button
            type="button"
            className="button button--ghost"
            onClick={() => navigate("/")}
            disabled={submitting}
          >
            Cancel
          </button>
        </div>
      </form>
    </section>
  );
}
