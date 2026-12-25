/**
 * Phase 44/45: GitHub URL paste → owner/repo → fetch repo metadata and
 * collect bounded source evidence. Public repos work without a token;
 * private require a configured server-side credential.
 */

export interface GitHubRepoMetadata {
  owner: string;
  repo: string;
  ref?: string;
  default_branch?: string;
  description?: string;
  visibility?: string;
  html_url?: string;
}

export interface CollectedGitHubFile {
  evidence_type: string;
  /** Bundle-relative destination path (always under service/). */
  source_path: string;
  /** Original repository-relative path. */
  repo_path?: string;
  content: string;
  provenance: Record<string, unknown>;
}

export interface GitHubCollectionResult {
  provider: string;
  resource_id: string;
  requested_ref?: string;
  commit_sha?: string;
  evidence: CollectedGitHubFile[];
  count: number;
  warnings: string[];
}

interface ResolveResponse {
  provider: string;
  resource_id: string;
  display_name: string;
  metadata: {
    owner?: string;
    repo?: string;
    default_branch?: string;
    description?: string | null;
    visibility?: string;
  };
}

async function readError(response: Response, fallback: string): Promise<Error> {
  const error = (await response.json().catch(() => ({}))) as { detail?: string };
  return new Error(error.detail || fallback);
}

export async function resolveGitHubUrl(url: string): Promise<GitHubRepoMetadata> {
  const response = await fetch("/providers/github/resolve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });

  if (!response.ok) {
    throw await readError(response, "Failed to resolve GitHub URL");
  }

  const data = (await response.json()) as ResolveResponse;
  return {
    owner: data.metadata.owner ?? "",
    repo: data.metadata.repo ?? "",
    default_branch: data.metadata.default_branch,
    description: data.metadata.description ?? undefined,
    visibility: data.metadata.visibility,
  };
}

export async function collectGitHubEvidence(
  resourceId: string,
  ref?: string,
): Promise<GitHubCollectionResult> {
  const response = await fetch("/providers/github/collect", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ resource_id: resourceId, ref }),
  });

  if (!response.ok) {
    throw await readError(response, "Failed to collect GitHub evidence");
  }

  return (await response.json()) as GitHubCollectionResult;
}
