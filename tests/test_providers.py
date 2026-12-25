"""Phase 44 provider abstraction tests: URL parsing and GitHub provider."""
import pytest

from core.integrations.github_client import (
    GitHubCommit,
    GitHubFileContent,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubRepository,
    GitHubValidationError,
)
from core.providers.base import (
    ProviderAuthError,
    ProviderError,
    ProviderKind,
    ProviderRateLimitError,
)
from core.providers.github import GitHubProvider, parse_github_url


def _repo(**overrides):
    base = dict(
        owner="acme",
        name="widgets",
        full_name="acme/widgets",
        visibility="public",
        default_branch="main",
        private=False,
        description="A widget service",
        html_url="https://github.com/acme/widgets",
    )
    base.update(overrides)
    return GitHubRepository(**base)


class _FakeClient:
    """Minimal stand-in for GitHubClient used by GitHubProvider."""

    def __init__(self, repo=None, error=None):
        self._repo = repo
        self._error = error
        self.requests = []

    def validate_repository(self, owner, repo):
        self.requests.append(("validate", owner, repo))
        if self._error:
            raise self._error
        return self._repo

    def _resolve_token(self):
        return None


# -- parse_github_url -------------------------------------------------------


def test_parse_plain_url():
    assert parse_github_url("https://github.com/acme/widgets") == (
        "acme",
        "widgets",
        None,
    )


def test_parse_tree_url_extracts_ref():
    assert parse_github_url("https://github.com/acme/widgets/tree/develop") == (
        "acme",
        "widgets",
        "develop",
    )


def test_parse_commit_url_extracts_sha():
    assert parse_github_url("https://github.com/acme/widgets/commit/abc123") == (
        "acme",
        "widgets",
        "abc123",
    )


@pytest.mark.parametrize(
    "url",
    [
        "not-a-url",
        "https://example.com/acme/widgets",
        "https://github.com/",
        "https://github.com/acme",
        "https://github.com/acme/widgets/blob/main/app.py",
        "https://github.com/acme/widgets/issues/1",
        "git@github.com:acme/widgets.git",
    ],
)
def test_parse_rejects_invalid(url):
    with pytest.raises(ProviderError):
        parse_github_url(url)


# -- GitHubProvider.resolve_url ----------------------------------------------


def test_resolve_url_returns_resource_metadata():
    provider = GitHubProvider(_FakeClient(repo=_repo()))
    resource = provider.resolve_url("https://github.com/acme/widgets")
    assert resource.provider is ProviderKind.GITHUB
    assert resource.resource_id == "acme/widgets"
    assert resource.metadata["default_branch"] == "main"
    assert resource.metadata["visibility"] == "public"


def test_resolve_url_404_maps_to_provider_error():
    provider = GitHubProvider(_FakeClient(error=GitHubNotFoundError("nf")))
    with pytest.raises(ProviderError) as exc:
        provider.resolve_url("https://github.com/acme/missing")
    assert not isinstance(exc.value, ProviderAuthError)


def test_resolve_url_permission_maps_to_auth_error():
    provider = GitHubProvider(_FakeClient(error=GitHubPermissionError("denied")))
    with pytest.raises(ProviderAuthError):
        provider.resolve_url("https://github.com/acme/private")


def test_resolve_url_rate_limit_maps_to_rate_limit_error():
    provider = GitHubProvider(
        _FakeClient(error=GitHubRateLimitError("slow down", remaining=0))
    )
    with pytest.raises(ProviderRateLimitError):
        provider.resolve_url("https://github.com/acme/widgets")


def test_resolve_url_validation_error_surfaces():
    provider = GitHubProvider(
        _FakeClient(error=GitHubValidationError("bad owner"))
    )
    with pytest.raises(ProviderError):
        provider.resolve_url("https://github.com/acme/widgets")


# -- HTTP route tests ---------------------------------------------------------


class _RouteFakeRepository:
    """Minimal repository stub — provider routes never touch it."""

    def save(self, state):
        pass

    def load(self, investigation_id):
        return None

    def exists(self, investigation_id):
        return False

    def delete(self, investigation_id):
        pass

    def list(self, owner_user_id=None):
        return []


def _provider_app(tmp_path, client):
    from starlette.testclient import TestClient

    from api.app import create_app

    app = create_app(
        repository=_RouteFakeRepository(),
        incidents_root=tmp_path / "incidents",
        github_client=client,
    )
    return TestClient(app)


def test_resolve_route_success(tmp_path):
    client = _provider_app(tmp_path, _FakeClient(repo=_repo()))
    resp = client.post(
        "/providers/github/resolve",
        json={"url": "https://github.com/acme/widgets"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["resource_id"] == "acme/widgets"
    assert body["metadata"]["default_branch"] == "main"


def test_resolve_route_rejects_missing_url(tmp_path):
    client = _provider_app(tmp_path, _FakeClient(repo=_repo()))
    resp = client.post("/providers/github/resolve", json={})
    assert resp.status_code == 400


def test_resolve_route_invalid_url(tmp_path):
    client = _provider_app(tmp_path, _FakeClient(repo=_repo()))
    resp = client.post(
        "/providers/github/resolve",
        json={"url": "https://example.com/nope"},
    )
    assert resp.status_code == 400


def test_resolve_route_rate_limit_is_retryable(tmp_path):
    client = _provider_app(
        tmp_path,
        _FakeClient(error=GitHubRateLimitError("slow down", remaining=0)),
    )
    resp = client.post(
        "/providers/github/resolve",
        json={"url": "https://github.com/acme/widgets"},
    )
    # recoverable provider errors surface as 503, not a crash
    assert resp.status_code == 503


# -- collect_evidence (Phase 45) ----------------------------------------------


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def _entry(path, type_="file", **kw):
    e = {"path": path, "type": type_, "sha": "f" * 40}
    e.update(kw)
    return e


class _CollectClient:
    """Fake GitHubClient for collection tests.

    ``tree`` maps directory path ("" = repo root) to a list of content-API
    entries. ``files`` maps repo path to text content (or an Exception to
    raise). ``commit_sha`` is returned by get_commit for any ref.
    """

    _json = staticmethod(lambda response: response.json())

    def __init__(self, tree=None, files=None, commit_sha="a" * 40):
        self.tree = tree or {}
        self.files = files or {}
        self.commit_sha = commit_sha
        self.file_refs = []

    def _resolve_token(self):
        return None

    def get_commit(self, owner, repo, ref):
        return GitHubCommit(
            sha=self.commit_sha,
            message="c",
            author_login=None,
            author_name=None,
            committed_at=None,
            html_url="",
        )

    def _request(self, method, path, params=None):
        # path like /repos/o/r/contents/<dir>
        prefix = "/contents/"
        idx = path.find(prefix)
        rel = path[idx + len(prefix):] if idx >= 0 else ""
        entries = self.tree.get(rel, [])
        return _Resp(entries)

    def get_file_contents(self, owner, repo, path, ref=None):
        self.file_refs.append((path, ref))
        content = self.files.get(path)
        if isinstance(content, Exception):
            raise content
        if content is None:
            raise GitHubNotFoundError("nf")
        return GitHubFileContent(
            path=path, ref=ref, sha="f" * 40, size=len(content),
            is_binary=False, content=content,
        )


def _resource():
    from core.providers.base import ProviderResource

    return ProviderResource(
        provider=ProviderKind.GITHUB,
        resource_id="acme/widgets",
        display_name="acme/widgets",
        metadata={"owner": "acme", "repo": "widgets", "default_branch": "main"},
    )


def test_collect_service_dir_maps_to_bundle_paths():
    client = _CollectClient(
        tree={
            "": [_entry("service", "dir"), _entry("README.md")],
            "service": [_entry("service/app.py"), _entry("service/util.py")],
        },
        files={"service/app.py": "print(1)", "service/util.py": "x = 2"},
    )
    batch = GitHubProvider(client).collect_evidence(_resource(), ref="main")
    paths = {e.source_path for e in batch.evidence}
    assert paths == {"service/app.py", "service/util.py"}
    assert batch.commit_sha == "a" * 40
    # every fetch pinned to the resolved SHA, not the mutable branch
    assert all(ref == "a" * 40 for _p, ref in client.file_refs)
    prov = batch.evidence[0].provenance
    assert prov["commit_sha"] == "a" * 40
    assert prov["repo_path"] == "service/app.py"


def test_collect_src_dir_fallback():
    client = _CollectClient(
        tree={
            "": [_entry("src", "dir")],
            "src": [_entry("src/main.go")],
        },
        files={"src/main.go": "package main"},
    )
    batch = GitHubProvider(client).collect_evidence(_resource())
    assert [e.source_path for e in batch.evidence] == ["service/src/main.go"]


def test_collect_root_level_files_fallback():
    client = _CollectClient(
        tree={
            "": [
                _entry("app.py"),
                _entry("config.yaml"),
                _entry("logo.png"),          # skipped: extension
                _entry("package-lock.json"), # skipped: lockfile
                _entry("node_modules", "dir"),
                _entry("README.md"),
            ],
        },
        files={"app.py": "x=1", "config.yaml": "a: 1", "README.md": "# hi"},
    )
    batch = GitHubProvider(client).collect_evidence(_resource())
    paths = {e.source_path for e in batch.evidence}
    assert paths == {"service/app.py", "service/config.yaml", "service/README.md"}
    assert "service/logo.png" not in paths
    assert "service/package-lock.json" not in paths


def test_collect_skips_node_modules_and_binaries():
    client = _CollectClient(
        tree={
            "": [_entry("service", "dir")],
            "service": [
                _entry("service/app.py"),
                _entry("service/node_modules", "dir"),
                _entry("service/logo.png"),
            ],
            "service/node_modules": [_entry("service/node_modules/evil.js")],
        },
        files={"service/app.py": "x=1", "service/node_modules/evil.js": "bad"},
    )
    batch = GitHubProvider(client).collect_evidence(_resource())
    assert [e.source_path for e in batch.evidence] == ["service/app.py"]


def test_collect_warns_on_fetch_failure_and_continues():
    client = _CollectClient(
        tree={"": [_entry("service", "dir")], "service": [_entry("service/a.py"), _entry("service/b.py")]},
        files={"service/a.py": "x=1", "service/b.py": GitHubNotFoundError("gone")},
    )
    batch = GitHubProvider(client).collect_evidence(_resource())
    assert [e.source_path for e in batch.evidence] == ["service/a.py"]
    assert any("b.py" in w for w in batch.warnings)


def test_collect_empty_repo_returns_zero_files():
    client = _CollectClient(tree={"": []})
    batch = GitHubProvider(client).collect_evidence(_resource())
    assert batch.evidence == []
    assert batch.count if hasattr(batch, "count") else True


def test_collect_bad_ref_surfaces_error():
    class _BadRef(_CollectClient):
        def get_commit(self, owner, repo, ref):
            raise GitHubNotFoundError("no such ref")

    with pytest.raises(ProviderError):
        GitHubProvider(_BadRef()).collect_evidence(_resource(), ref="nope")
