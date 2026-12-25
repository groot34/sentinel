import { useState } from "react";

import { parseGitHubUrl } from "../lib/github";
import { resolveGitHubUrl, type GitHubRepoMetadata } from "../lib/githubProvider";

interface GitHubUrlInputProps {
  onResolved: (metadata: GitHubRepoMetadata) => void;
  disabled?: boolean;
}

export function GitHubUrlInput({ onResolved, disabled }: GitHubUrlInputProps) {
  const [url, setUrl] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleResolve() {
    setError(null);
    setLoading(true);

    try {
      // Validate URL format first
      parseGitHubUrl(url);

      // Resolve via backend (fetches repo metadata)
      const metadata = await resolveGitHubUrl(url);
      onResolved(metadata);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to resolve GitHub URL");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="field">
      <label htmlFor="github_url">GitHub repository URL</label>
      <div className="github-url-input">
        <input
          id="github_url"
          type="text"
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          placeholder="https://github.com/owner/repository"
          disabled={disabled || loading}
        />
        <button
          type="button"
          className="button button--primary"
          onClick={handleResolve}
          disabled={disabled || loading || !url.trim()}
        >
          {loading ? "Resolving…" : "Resolve"}
        </button>
      </div>
      {error && (
        <p className="field__error" role="alert">
          {error}
        </p>
      )}
      <p className="field__help">
        Paste a public GitHub URL. Works without authentication for public repos.
      </p>
    </div>
  );
}
