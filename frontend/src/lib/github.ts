/**
 * Pure presentation helpers for the GitHub integration.
 *
 * Everything here derives from fields the backend already returns — no
 * relationship is inferred and no provenance is fabricated. A helper returns
 * `null`/a neutral fallback when the backing field is absent, so a bundle-only
 * investigation is never rendered as if it had GitHub context.
 */

/** Parsed GitHub repository reference extracted from a pasted URL. */
export interface ParsedGitHubUrl {
  owner: string;
  repo: string;
  ref?: string;
}

/**
 * Parse a GitHub repository URL into owner/repo[/ref].
 *
 * Accepts `https://github.com/owner/repo`, `.../tree/<ref>` and
 * `.../commit/<ref>` forms. Throws on non-GitHub hosts and on sub-paths that
 * do not identify a repository revision (blob, issues, pulls, ...).
 */
export function parseGitHubUrl(url: string): ParsedGitHubUrl {
  const trimmed = url.trim();
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error("Enter a valid GitHub URL, e.g. https://github.com/owner/repo");
  }
  const host = parsed.hostname.toLowerCase();
  if (host !== "github.com" && host !== "www.github.com") {
    throw new Error("Only github.com repository URLs are supported");
  }
  const segments = parsed.pathname.split("/").filter(Boolean);
  if (segments.length < 2) {
    throw new Error("GitHub URL must include an owner and repository name");
  }
  const [owner, repo, kind, ref] = segments;
  if (!owner || !repo) {
    throw new Error("GitHub URL must include an owner and repository name");
  }
  if (segments.length === 2) {
    return { owner, repo };
  }
  if ((kind === "tree" || kind === "commit") && ref && segments.length === 4) {
    return { owner, repo, ref };
  }
  throw new Error("Unsupported GitHub URL — use the repository, /tree/<branch> or /commit/<sha> form");
}

/** Shorten a full commit SHA for display, or null when absent. */
export function shortCommitSha(sha?: string | null): string | null {
  if (!sha) return null;
  const trimmed = sha.trim();
  if (!trimmed) return null;
  return trimmed.length > 7 ? trimmed.slice(0, 7) : trimmed;
}

/** `owner/repo` label, or null when neither part is present. */
export function githubRepoLabel(
  owner?: string | null,
  repo?: string | null,
): string | null {
  if (owner && repo) return `${owner}/${repo}`;
  return owner ?? repo ?? null;
}

/** Human-readable label for a connection `status` value. */
export function connectionStatusLabel(status: string): string {
  switch (status) {
    case "connected":
      return "Connected";
    case "error":
      return "Error";
    case "disabled":
      return "Disabled";
    default:
      return status;
  }
}

/**
 * Badge tone for a connection `status`.
 *
 * `connected` is healthy, `error` is unusable, `disabled` is deliberately
 * inactive — the three are visually distinct so a broken connection is never
 * mistaken for a usable one.
 */
export function connectionStatusTone(status: string): string {
  switch (status) {
    case "connected":
      return "ok";
    case "error":
      return "danger";
    case "disabled":
      return "muted";
    default:
      return "muted";
  }
}

/** Human-readable label for a retrieval `status` value. */
export function githubContextStatusLabel(status?: string | null): string {
  switch (status) {
    case "success":
      return "Retrieved";
    case "partial":
      return "Partial";
    case "failure":
      return "Failed";
    default:
      return status ?? "Unknown";
  }
}

/** Badge tone for a retrieval `status` value. */
export function githubContextStatusTone(status?: string | null): string {
  switch (status) {
    case "success":
      return "ok";
    case "partial":
      return "warn";
    case "failure":
      return "danger";
    default:
      return "muted";
  }
}
