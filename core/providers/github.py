"""GitHub provider adapter using existing GitHubClient (Phase 44)."""
import re
from typing import List, Optional

from core.integrations.github_client import (
    GitHubAuthenticationError,
    GitHubClient,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubUnavailableError,
    GitHubValidationError,
)
from core.providers.base import (
    CollectedBatch,
    CollectedEvidence,
    ProviderAuthError,
    ProviderConnection,
    ProviderError,
    ProviderKind,
    ProviderResource,
    ProviderRateLimitError,
    ProviderUnavailableError,
)


# Match https://github.com/owner/repo with optional /tree/<ref> or
# /commit/<ref> suffix. Other sub-paths (blob, issues, pulls, ...) do not
# identify a repository revision and are rejected.
_GITHUB_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([^/]+)/([^/?#]+)(?:/(tree|commit)/([^/?#]+))?/?$"
)


def parse_github_url(url: str) -> tuple[str, str, Optional[str]]:
    """Extract owner, repo, and optional ref from a GitHub URL.

    Returns (owner, repo, ref) where ref is None if not in URL.
    Raises ProviderError for invalid URLs.
    """
    url = url.strip()
    m = _GITHUB_URL_RE.match(url)
    if not m:
        raise ProviderError(
            "Invalid GitHub repository URL.", ProviderKind.GITHUB, recoverable=False
        )
    owner, repo, _kind, ref = m.groups()
    if not owner or not repo:
        raise ProviderError(
            "Invalid GitHub repository URL.", ProviderKind.GITHUB, recoverable=False
        )
    return owner, repo, ref


class GitHubProvider:
    """Adapter for GitHubClient fitting the provider contract."""

    def __init__(self, client: Optional[GitHubClient] = None):
        self._client = client or GitHubClient()

    def connection_state(self) -> ProviderConnection:
        """Report whether a token is configured."""
        has_token = self._client._resolve_token() is not None
        return ProviderConnection(
            provider=ProviderKind.GITHUB,
            connected=has_token,
            requires_auth=False,  # public repos work without auth
            auth_method="token" if has_token else "none",
            user_scoped=False,  # token is deployment-level in current design
            last_error=None,
        )

    def resolve_url(self, url: str) -> ProviderResource:
        """Parse a GitHub URL and fetch repository metadata."""
        owner, repo, _ = parse_github_url(url)
        try:
            repo_meta = self._client.validate_repository(owner, repo)
        except GitHubValidationError as e:
            raise ProviderError(
                str(e), ProviderKind.GITHUB, recoverable=False
            ) from e
        except GitHubRateLimitError as e:
            raise ProviderRateLimitError(str(e), ProviderKind.GITHUB) from e
        except GitHubAuthenticationError as e:
            raise ProviderAuthError(str(e), ProviderKind.GITHUB) from e
        except GitHubPermissionError as e:
            raise ProviderAuthError(str(e), ProviderKind.GITHUB) from e
        except GitHubNotFoundError as e:
            raise ProviderError(
                str(e), ProviderKind.GITHUB, recoverable=False
            ) from e
        except GitHubUnavailableError as e:
            raise ProviderUnavailableError(str(e), ProviderKind.GITHUB) from e
        except Exception as e:
            raise ProviderError("GitHub request failed.", ProviderKind.GITHUB) from e

        return ProviderResource(
            provider=ProviderKind.GITHUB,
            resource_id=f"{repo_meta.owner}/{repo_meta.name}",
            display_name=repo_meta.full_name or f"{owner}/{repo}",
            metadata={
                "owner": repo_meta.owner,
                "repo": repo_meta.name,
                "default_branch": repo_meta.default_branch,
                "description": repo_meta.description,
                "visibility": repo_meta.visibility,
            },
        )

    # -- evidence collection -------------------------------------------------

    # Deterministic discovery (Phase 45): an ordered list of well-known source
    # roots is searched recursively; when none yields files, root-level source
    # files are collected. There is no repository-wide crawl.
    _SOURCE_DIR_CANDIDATES = ("service", "src")
    _MAX_LIST_DEPTH = 5
    _MAX_COLLECT_FILES = 60
    _MAX_TOTAL_BYTES = 2_000_000

    #: Directories never descended into — dependencies, VCS metadata, build
    #: output and caches cannot contribute incident evidence.
    _SKIP_DIRS = frozenset({
        ".git", ".hg", ".svn", "node_modules", "__pycache__", ".pytest_cache",
        ".mypy_cache", ".venv", "venv", "env", ".env", "dist", "build", "out",
        "target", ".next", ".nuxt", ".svelte-kit", "coverage", ".nyc_output",
        "vendor", "third_party", "tmp", "temp", ".idea", ".vscode", "bin",
        "obj", "Pods", "DerivedData",
    })

    #: Lockfiles and generated/minified assets are never evidence.
    _SKIP_FILENAMES = frozenset({
        "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
        "cargo.lock", "gemfile.lock", "composer.lock", "poetry.lock",
        "pipfile.lock", "packages.lock.json", "go.sum",
    })

    #: Text/source extensions eligible for collection. Anything else
    #: (images, fonts, archives, binaries) is skipped by extension.
    _ALLOWED_EXTENSIONS = frozenset({
        ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs",
        ".go", ".rs", ".java", ".kt", ".kts", ".groovy", ".rb", ".php",
        ".cs", ".cpp", ".cc", ".cxx", ".c", ".h", ".hh", ".hpp", ".scala",
        ".swift", ".vue", ".svelte", ".html", ".htm", ".css", ".scss",
        ".sass", ".less", ".sql", ".sh", ".bash", ".zsh", ".ps1",
        ".yaml", ".yml", ".json", ".toml", ".ini", ".cfg", ".conf",
        ".md", ".markdown", ".txt", ".rst", ".tex", ".csv", ".xml",
        ".gradle", ".cmake", ".mk", ".proto", ".graphql", ".gql",
    })

    #: Extension-less convention files worth keeping as context.
    _ALLOWED_BASENAMES = frozenset({
        "dockerfile", "makefile", "procfile", "justfile", "taskfile",
        "brewfile", "gemfile", "rakefile", "vagrantfile", "jenkinsfile",
        "license", "notice", "authors", "contributors", "changelog",
        ".gitignore", ".dockerignore", ".editorconfig", ".gitattributes",
        ".gitmodules", ".env.example",
    })

    @classmethod
    def _is_collectable(cls, repo_path: str) -> bool:
        """Return True when a repo-relative path may be imported as evidence."""
        name = repo_path.rsplit("/", 1)[-1].lower()
        if name in cls._SKIP_FILENAMES:
            return False
        if ".min." in name:
            return False
        if name in cls._ALLOWED_BASENAMES:
            return True
        dot = name.rfind(".")
        if dot < 0:
            return False
        return name[dot:] in cls._ALLOWED_EXTENSIONS

    def _list_dir(self, owner: str, repo: str, path: str, sha: str):
        """List one contents-API directory; returns the entry list or None."""
        api_path = f"/repos/{owner}/{repo}/contents/{path}" if path else f"/repos/{owner}/{repo}/contents"
        response = self._client._request("GET", api_path, params={"ref": sha})
        data = self._client._json(response)
        return data if isinstance(data, list) else None

    def _discover_files(self, owner: str, repo: str, sha: str):
        """Return ``(repo_paths, warnings)`` using deterministic layout rules."""
        warnings: List[str] = []
        # 1) Ordered source-directory candidates, searched recursively.
        for top in self._SOURCE_DIR_CANDIDATES:
            found: List[str] = []
            stack: List[tuple] = [(top, 0)]
            while stack and len(found) < self._MAX_COLLECT_FILES:
                rel_dir, depth = stack.pop()
                try:
                    entries = self._list_dir(owner, repo, rel_dir, sha)
                except Exception:
                    entries = None
                if not entries:
                    continue
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    epath = entry.get("path")
                    if not isinstance(epath, str):
                        continue
                    etype = entry.get("type")
                    ename = epath.rsplit("/", 1)[-1]
                    if etype == "dir":
                        if depth + 1 <= self._MAX_LIST_DEPTH and ename.lower() not in self._SKIP_DIRS:
                            stack.append((epath, depth + 1))
                    elif etype == "file" and self._is_collectable(epath):
                        found.append(epath)
            if found:
                return found[: self._MAX_COLLECT_FILES], warnings
        # 2) Fallback: source files directly at the repository root.
        try:
            entries = self._list_dir(owner, repo, "", sha)
        except Exception:
            entries = None
        root_files: List[str] = []
        if entries:
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("type") != "file":
                    continue
                epath = entry.get("path")
                if isinstance(epath, str) and self._is_collectable(epath):
                    root_files.append(epath)
        return root_files[: self._MAX_COLLECT_FILES], warnings

    @staticmethod
    def _bundle_path(repo_path: str) -> str:
        """Map a repo-relative path onto the bundle's ``service/`` subtree.

        ``service/app.py`` stays ``service/app.py`` (the repo's own service
        root *is* the service); anything else nests under ``service/``.
        """
        if repo_path.startswith("service/"):
            return "service/" + repo_path[len("service/"):]
        return f"service/{repo_path}"

    def collect_evidence(
        self,
        resource: ProviderResource,
        ref: Optional[str] = None,
        paths: Optional[List[str]] = None,
    ) -> CollectedBatch:
        """Collect repository source context pinned to an immutable commit SHA.

        The requested branch/tag/SHA is resolved through the commits API so
        mutable references can never drift between resolution and fetch.
        Collection is bounded: deterministic layout discovery, per-file and
        total byte caps, and dependency/generated-file exclusions.
        """
        owner = resource.metadata["owner"]
        repo = resource.metadata["repo"]
        requested_ref = ref or resource.metadata.get("default_branch")
        if not requested_ref:
            # No ref supplied and the resource lacks a default branch —
            # resolve repository metadata rather than guessing "main".
            try:
                meta = self._client.validate_repository(owner, repo)
                requested_ref = meta.default_branch or "HEAD"
            except Exception:
                requested_ref = "HEAD"

        try:
            commit = self._client.get_commit(owner, repo, requested_ref)
        except GitHubValidationError as e:
            raise ProviderError(str(e), ProviderKind.GITHUB, recoverable=False) from e
        except GitHubRateLimitError as e:
            raise ProviderRateLimitError(str(e), ProviderKind.GITHUB) from e
        except GitHubAuthenticationError as e:
            raise ProviderAuthError(str(e), ProviderKind.GITHUB) from e
        except GitHubPermissionError as e:
            raise ProviderAuthError(str(e), ProviderKind.GITHUB) from e
        except GitHubNotFoundError as e:
            raise ProviderError(str(e), ProviderKind.GITHUB, recoverable=False) from e
        except GitHubUnavailableError as e:
            raise ProviderUnavailableError(str(e), ProviderKind.GITHUB) from e
        sha = commit.sha

        try:
            repo_paths, warnings = self._discover_files(owner, repo, sha)
        except Exception as e:
            raise ProviderError(f"Failed to list repository contents: {e}", ProviderKind.GITHUB) from e

        evidence: List[CollectedEvidence] = []
        seen_bundle_paths = set()
        total_bytes = 0
        truncated = False

        for repo_path in repo_paths:
            if len(evidence) >= self._MAX_COLLECT_FILES or truncated:
                truncated = True
                break
            bundle_path = self._bundle_path(repo_path)
            if bundle_path in seen_bundle_paths:
                warnings.append(f"Skipped {repo_path}: bundle path collision.")
                continue
            try:
                f = self._client.get_file_contents(owner, repo, repo_path, ref=sha)
            except Exception:
                warnings.append(f"Skipped {repo_path}: could not be fetched.")
                continue
            if f.is_binary or f.content is None:
                warnings.append(f"Skipped {repo_path}: binary or undecodable content.")
                continue
            size = len(f.content.encode("utf-8"))
            if total_bytes + size > self._MAX_TOTAL_BYTES:
                truncated = True
                warnings.append("Collection stopped: total size limit reached.")
                break
            seen_bundle_paths.add(bundle_path)
            total_bytes += size
            evidence.append(
                CollectedEvidence(
                    evidence_type="code",
                    source_path=bundle_path,
                    content=f.content,
                    provenance={
                        "provider": "github",
                        "owner": owner,
                        "repo": repo,
                        "requested_ref": requested_ref,
                        "commit_sha": sha,
                        "repo_path": repo_path,
                        "source_url": f"https://github.com/{owner}/{repo}/blob/{sha}/{repo_path}",
                    },
                )
            )

        return CollectedBatch(
            evidence=evidence,
            commit_sha=sha,
            resolved_ref=requested_ref,
            warnings=tuple(warnings),
        )
