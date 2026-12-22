"""Tests for Mission 28.1.2.1 — authentication identity hardening.

Covers the two review findings:

* H1 — anonymous requests must never inherit the API-key service identity.
  ``ApiKeyAuthMiddleware`` now marks ``scope["state"]`` only after *successful*
  credential validation, and ``api.identity`` requires that signal before
  mapping a request to ``api_key_user_id``.
* M1 — explicitly configured but malformed identities
  (``SENTINEL_API_KEY_USER_ID`` / ``SENTINEL_DEFAULT_USER_ID`` /
  ``create_app`` arguments) fail closed instead of silently falling back.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
from starlette.testclient import TestClient

from api.app import create_app
from api.auth import AUTHENTICATED_SCOPE_KEY
from core.domain.state import IncidentStatus, InvestigationState
from core.integrations.filesystem_store import FilesystemIntegrationStore
from core.persistence.filesystem import FilesystemRepository


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _PrincipalMiddleware:
    """Simulates a future session/OIDC layer setting request.state.user_id."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            for name, value in scope.get("headers", []) or []:
                if name == b"x-test-principal":
                    scope.setdefault("state", {})["user_id"] = value.decode("utf-8")
                    break
        await self.app(scope, receive, send)


@pytest.fixture
def incidents_dir(tmp_path: Path) -> Path:
    root = tmp_path / "incidents"
    (root / "inc_1").mkdir(parents=True)
    (root / "inc_1" / "ground_truth.md").write_text("GT", encoding="utf-8")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> FilesystemRepository:
    return FilesystemRepository(tmp_path / "persistence")


@pytest.fixture
def store(tmp_path: Path) -> FilesystemIntegrationStore:
    return FilesystemIntegrationStore(tmp_path / "persistence")


@pytest.fixture
def authed_app(repo, store, incidents_dir):
    """Auth-enabled app: valid key ``s3cret`` maps to service user ``svc``."""
    _seed(repo, "inc_svc", "svc")
    _seed(repo, "inc_dev", "dev")
    app = create_app(
        repository=repo,
        integration_store=store,
        incidents_root=incidents_dir,
        auth_enabled=True,
        api_key="s3cret",
        api_key_user_id="svc",
        default_user_id="dev",
    )
    return TestClient(app)


def _seed(repo: FilesystemRepository, incident_id: str, owner: str) -> None:
    repo.save(
        InvestigationState(
            incident_id=incident_id,
            status=IncidentStatus.COMPLETED,
            owner_user_id=owner,
        )
    )


AUTH = {"Authorization": "Bearer s3cret"}
BAD_AUTH = {"Authorization": "Bearer wrong-key"}


# ===========================================================================
# H1 — authenticated signal
# ===========================================================================


class TestAuthenticatedSignal:
    def test_valid_bearer_resolves_service_identity(self, authed_app) -> None:
        resp = authed_app.get("/investigations", headers=AUTH)
        assert resp.status_code == 200
        # Only the service identity's investigations are visible.
        assert resp.json()["investigations"] == ["inc_svc"]

    def test_valid_bearer_reads_owned_investigation(self, authed_app) -> None:
        resp = authed_app.get("/investigations/inc_svc", headers=AUTH)
        assert resp.status_code == 200

    def test_anonymous_get_cannot_resolve_service_identity(
        self, authed_app
    ) -> None:
        # protect_reads defaults to False, so the middleware lets this GET
        # through — but identity resolution must still fail closed.
        resp = authed_app.get("/investigations")
        assert resp.status_code == 401
        resp = authed_app.get("/investigations/inc_svc")
        assert resp.status_code == 401

    def test_invalid_bearer_get_returns_401_on_owned_routes(
        self, authed_app
    ) -> None:
        resp = authed_app.get("/investigations", headers=BAD_AUTH)
        assert resp.status_code == 401
        resp = authed_app.get("/investigations/inc_svc", headers=BAD_AUTH)
        assert resp.status_code == 401

    def test_anonymous_mutation_still_blocked_by_middleware(
        self, authed_app
    ) -> None:
        resp = authed_app.post("/investigations", json={"incident_id": "inc_1"})
        assert resp.status_code == 401

    def test_protect_reads_still_guards_anonymous_gets(self, repo, store, incidents_dir) -> None:
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            auth_enabled=True,
            api_key="s3cret",
            api_key_user_id="svc",
            auth_protect_reads=True,
        )
        client = TestClient(app)
        # Middleware rejects before the handler even runs.
        assert client.get("/investigations").status_code == 401
        # A valid key still works and resolves the service identity.
        assert client.get("/investigations", headers=AUTH).status_code == 200

    def test_public_probes_remain_public(self, authed_app) -> None:
        assert authed_app.get("/health").status_code == 200
        assert authed_app.get("/ready").status_code == 200
        # Even with an invalid key, public safe-method probes stay public.
        assert authed_app.get("/health", headers=BAD_AUTH).status_code == 200

    def test_client_cannot_spoof_authenticated_flag(self, repo, store, incidents_dir) -> None:
        _seed(repo, "inc_svc", "svc")
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            auth_enabled=True,
            api_key="s3cret",
            api_key_user_id="svc",
        )
        client = TestClient(app)
        for spoof in (
            {AUTHENTICATED_SCOPE_KEY: "true"},
            {"X-Sentinel-Authenticated": "true"},
            {"X-Api-Key-Authenticated": "1"},
        ):
            resp = client.get("/investigations", headers=spoof)
            assert resp.status_code == 401, spoof

    def test_session_principal_still_wins_over_api_key(
        self, repo, store, incidents_dir
    ) -> None:
        _seed(repo, "inc_dev", "dev")
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            auth_enabled=True,
            api_key="s3cret",
            api_key_user_id="svc",
            default_user_id="dev",
        )
        app.add_middleware(_PrincipalMiddleware)
        client = TestClient(app)
        # Upstream session principal takes precedence over the API-key
        # service identity, with or without a Bearer token.
        resp = client.get(
            "/investigations",
            headers={"X-Test-Principal": "dev"},
        )
        assert resp.status_code == 200
        assert resp.json()["investigations"] == ["inc_dev"]
        resp = client.get(
            "/investigations",
            headers={"X-Test-Principal": "dev", **AUTH},
        )
        assert resp.json()["investigations"] == ["inc_dev"]


# ===========================================================================
# M1 — malformed configured identities fail closed
# ===========================================================================


class TestMalformedConfiguredIdentity:
    def test_invalid_api_key_user_id_env_fails_closed(
        self, repo, store, incidents_dir, monkeypatch
    ) -> None:
        monkeypatch.setenv("SENTINEL_API_KEY_USER_ID", "bad owner!")
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            auth_enabled=True,
            api_key="s3cret",
        )
        client = TestClient(app)
        resp = client.get("/investigations", headers=AUTH)
        assert resp.status_code == 503
        assert resp.json()["error"] == "identity_misconfigured"

    def test_invalid_default_user_id_env_fails_closed(
        self, repo, store, incidents_dir, monkeypatch
    ) -> None:
        monkeypatch.setenv("SENTINEL_DEFAULT_USER_ID", "  ")
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
        )
        client = TestClient(app)
        resp = client.get("/investigations")
        assert resp.status_code == 503
        assert resp.json()["error"] == "identity_misconfigured"

    def test_invalid_api_key_user_id_param_rejected_at_startup(
        self, repo, store, incidents_dir
    ) -> None:
        with pytest.raises(ValueError):
            create_app(
                repository=repo,
                integration_store=store,
                incidents_root=incidents_dir,
                api_key_user_id="not a valid id!",
            )

    def test_invalid_default_user_id_param_rejected_at_startup(
        self, repo, store, incidents_dir
    ) -> None:
        with pytest.raises(ValueError):
            create_app(
                repository=repo,
                integration_store=store,
                incidents_root=incidents_dir,
                default_user_id="",
            )

    def test_malformed_identity_never_becomes_legacy(
        self, repo, store, incidents_dir, monkeypatch
    ) -> None:
        # Even though "legacy" data exists, a malformed configured identity
        # must not degrade into it (or anything else).
        _seed(repo, "inc_legacy", None)
        monkeypatch.setenv("SENTINEL_DEFAULT_USER_ID", "bad@id")
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
        )
        client = TestClient(app)
        resp = client.get("/investigations/inc_legacy")
        assert resp.status_code == 503

    def test_valid_dev_identity_still_works(
        self, repo, store, incidents_dir
    ) -> None:
        _seed(repo, "inc_dev", "dev")
        app = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            default_user_id="dev",
        )
        client = TestClient(app)
        resp = client.get("/investigations")
        assert resp.status_code == 200
        assert resp.json()["investigations"] == ["inc_dev"]
