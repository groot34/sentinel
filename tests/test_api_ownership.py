"""Tests for Mission 28.1.2 — API-layer ownership enforcement.

These tests exercise the authorisation boundary added in ``api/identity.py``
and enforced across ``api/routes.py``: every user-facing investigation and
GitHub-connection operation resolves an authenticated principal and scopes
all reads and mutations to records that principal owns. Foreign-owned
resources are indistinguishable from missing ones (404), and the recorded
approval reviewer is always the authenticated principal — never a
client-supplied string.

Identity injection
------------------
``create_app(default_user_id=...)`` configures the deployment identity used
when no upstream principal is present (the same mechanism
``SENTINEL_DEFAULT_USER_ID`` provides in production). A small ASGI middleware
(``_PrincipalMiddleware``) simulates the future session/OIDC layer by
setting ``request.state.user_id`` from a test header, proving the
``request.state`` contract works before real authentication exists.

Backends: real ``FilesystemRepository`` / ``FilesystemIntegrationStore`` on
``tmp_path`` so ownership filtering is exercised end-to-end rather than
through mocks.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

import psycopg
import pytest
from starlette.testclient import TestClient

from api.app import create_app
from core.domain.state import (
    IncidentStatus,
    InvestigationState,
    StageResult,
    StageStatus,
)
from core.domain.user import User
from core.integrations.filesystem_store import FilesystemIntegrationStore
from core.integrations.postgres_store import PostgresIntegrationStore
from core.integrations.repository_store import GitHubConnection
from core.persistence.filesystem import FilesystemRepository
from core.persistence.postgres import PostgresRepository
from core.persistence.users import PostgresUserStore

PG_URL = os.getenv(
    "SENTINEL_DATABASE_URL",
    "postgresql://sentinel:sentinel_dev_password@localhost:5432/sentinel_db",
)


def _pg_available() -> bool:
    try:
        with psycopg.connect(PG_URL, connect_timeout=1) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() == (1,)
    except Exception:
        return False


POSTGRES_AVAILABLE = _pg_available()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _PrincipalMiddleware:
    """Test-only middleware simulating a future session/OIDC auth layer.

    Copies the ``X-Test-Principal`` header into ``scope["state"]["user_id"]``
    so ``api.identity.resolve_user_id`` picks it up as the upstream
    principal — the exact contract Mission 28.1.3 authentication will use.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            for name, value in scope.get("headers", []) or []:
                if name == b"x-test-principal":
                    scope.setdefault("state", {})["user_id"] = value.decode("utf-8")
                    break
        await self.app(scope, receive, send)


def _app_with_principals(
    repository: Any,
    store: Any,
    incidents_root: Path,
    **kwargs: Any,
) -> TestClient:
    """App whose identity comes *only* from the test principal header."""
    app = create_app(
        repository=repository,
        integration_store=store,
        incidents_root=incidents_root,
        **kwargs,
    )
    app.add_middleware(_PrincipalMiddleware)
    return TestClient(app)


def _client_for(
    repository: Any,
    store: Any,
    incidents_root: Path,
    user_id: str,
    **kwargs: Any,
) -> TestClient:
    """App acting as ``user_id`` via the configured default identity."""
    return TestClient(
        create_app(
            repository=repository,
            integration_store=store,
            incidents_root=incidents_root,
            default_user_id=user_id,
            **kwargs,
        )
    )


@pytest.fixture
def incidents_dir(tmp_path: Path) -> Path:
    root = tmp_path / "incidents"
    (root / "inc_owned").mkdir(parents=True)
    (root / "inc_owned" / "ground_truth.md").write_text("GT", encoding="utf-8")
    (root / "inc_legacy").mkdir(parents=True)
    (root / "inc_legacy" / "ground_truth.md").write_text("GT", encoding="utf-8")
    return root


@pytest.fixture
def repo(tmp_path: Path) -> FilesystemRepository:
    return FilesystemRepository(tmp_path / "persistence")


@pytest.fixture
def store(tmp_path: Path) -> FilesystemIntegrationStore:
    return FilesystemIntegrationStore(tmp_path / "persistence")


def _seed_state(
    repo: FilesystemRepository,
    incident_id: str,
    owner_user_id: Optional[str],
    status: IncidentStatus = IncidentStatus.COMPLETED,
    with_proposal: bool = False,
) -> InvestigationState:
    state = InvestigationState(
        incident_id=incident_id,
        status=status,
        owner_user_id=owner_user_id,
    )
    if with_proposal:
        state.stages["fix_proposals"] = StageResult(
            stage_name="fix_proposals",
            status=StageStatus.SUCCEEDED,
            llm_calls=1,
            prompt_tokens=1,
            completion_tokens=1,
            total_tokens=2,
            output={
                "proposals": [
                    {
                        "proposal_id": "FIX-001",
                        "summary": "Add a guard.",
                        "patch": "--- a\n+++ b\n",
                    }
                ]
            },
        )
    repo.save(state)
    return state


def _seed_connection(
    store: FilesystemIntegrationStore,
    connection_id: str,
    owner_user_id: Optional[str],
) -> GitHubConnection:
    conn = GitHubConnection(
        connection_id=connection_id,
        label="seeded",
        owner="acme",
        repo=f"repo-{connection_id}",
        owner_user_id=owner_user_id,
    )
    store.create(conn)
    return conn


# ===========================================================================
# Identity resolution
# ===========================================================================


class TestIdentityResolution:
    def test_default_user_id_is_used_when_no_principal(
        self, repo, store, incidents_dir
    ) -> None:
        client = _client_for(repo, store, incidents_dir, "alice")
        resp = client.get("/investigations")
        assert resp.status_code == 200

    def test_request_state_principal_overrides_configured_identity(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_owned", "alice")
        _seed_state(repo, "inc_bob", "bob")

        client = _app_with_principals(repo, store, incidents_dir)
        alice = client.get(
            "/investigations", headers={"X-Test-Principal": "alice"}
        )
        bob = client.get("/investigations", headers={"X-Test-Principal": "bob"})

        assert alice.json()["investigations"] == ["inc_owned"]
        assert bob.json()["investigations"] == ["inc_bob"]

    def test_invalid_request_state_principal_fails_closed(
        self, repo, store, incidents_dir
    ) -> None:
        client = _app_with_principals(repo, store, incidents_dir)
        resp = client.get(
            "/investigations", headers={"X-Test-Principal": "bad owner!"}
        )
        assert resp.status_code == 401

    def test_health_and_ready_stay_public(self, repo, store, incidents_dir) -> None:
        client = _app_with_principals(repo, store, incidents_dir)
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200


# ===========================================================================
# Investigation ownership
# ===========================================================================


class TestInvestigationOwnership:
    def test_owner_lists_only_own_investigations(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_a", "alice")
        _seed_state(repo, "inc_b", "bob")
        _seed_state(repo, "inc_legacy", None)  # legacy-owned

        alice = _client_for(repo, store, incidents_dir, "alice")
        bob = _client_for(repo, store, incidents_dir, "bob")
        legacy = _client_for(repo, store, incidents_dir, "legacy")

        assert alice.get("/investigations").json()["investigations"] == ["inc_a"]
        assert bob.get("/investigations").json()["investigations"] == ["inc_b"]
        assert legacy.get("/investigations").json()["investigations"] == [
            "inc_legacy"
        ]

    def test_foreign_investigation_reads_return_404(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_owned", "alice", with_proposal=True)
        bob = _client_for(repo, store, incidents_dir, "bob")

        for path in (
            "/investigations/inc_owned",
            "/investigations/inc_owned/result",
            "/investigations/inc_owned/events",
            "/investigations/inc_owned/approval/FIX-001/snapshot",
        ):
            resp = bob.get(path)
            assert resp.status_code == 404, path
            assert resp.json()["error"] == "investigation_not_found"

    def test_owner_can_read_own_investigation(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_owned", "alice", with_proposal=True)
        alice = _client_for(repo, store, incidents_dir, "alice")

        assert alice.get("/investigations/inc_owned").status_code == 200
        assert alice.get("/investigations/inc_owned/result").status_code == 200
        assert alice.get("/investigations/inc_owned/events").status_code == 200
        # No approval has been recorded yet, so the owner gets the
        # proposal-level 404 — distinct from the foreign-owned
        # ``investigation_not_found`` above, proving ownership passed.
        snap = alice.get("/investigations/inc_owned/approval/FIX-001/snapshot")
        assert snap.status_code == 404
        assert snap.json()["error"] == "approval_not_found"

    def test_legacy_records_invisible_to_normal_users(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_legacy", None)
        alice = _client_for(repo, store, incidents_dir, "alice")

        assert alice.get("/investigations/inc_legacy").status_code == 404
        assert alice.get("/investigations").json()["investigations"] == []

    def test_legacy_identity_accesses_legacy_records_explicitly(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_legacy", None)
        legacy = _client_for(repo, store, incidents_dir, "legacy")
        assert legacy.get("/investigations/inc_legacy").status_code == 200

    def test_foreign_resume_returns_404(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(
            repo, "inc_owned", "alice", status=IncidentStatus.FAILED
        )
        bob = _client_for(repo, store, incidents_dir, "bob")
        resp = bob.post("/investigations/inc_owned/resume")
        assert resp.status_code == 404
        assert resp.json()["error"] == "investigation_not_found"

    def test_foreign_approval_and_rejection_return_404(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_owned", "alice", with_proposal=True)
        bob = _client_for(repo, store, incidents_dir, "bob")

        for decision in ("approved", "rejected"):
            resp = bob.post(
                "/investigations/inc_owned/approval",
                json={
                    "proposal_id": "FIX-001",
                    "decision": decision,
                    "reviewer": "bob",
                },
            )
            assert resp.status_code == 404, decision

    def test_approval_reviewer_is_authenticated_principal(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_owned", "alice", with_proposal=True)
        alice = _client_for(repo, store, incidents_dir, "alice")

        resp = alice.post(
            "/investigations/inc_owned/approval",
            json={
                "proposal_id": "FIX-001",
                "decision": "approved",
                # A client-supplied reviewer must never be trusted.
                "reviewer": "mallory",
            },
        )
        assert resp.status_code == 200, resp.text
        approval = resp.json()["approval"]
        assert approval["approved_by"] == "alice"

        # The decision is attributed to alice on subsequent reads.
        detail = alice.get("/investigations/inc_owned").json()
        assert detail["approvals"][0]["approved_by"] == "alice"

    def test_create_assigns_authenticated_owner_and_ignores_body(
        self, repo, store, incidents_dir
    ) -> None:
        alice = _client_for(repo, store, incidents_dir, "alice")

        fake_state = InvestigationState(
            incident_id="inc_owned", status=IncidentStatus.COMPLETED
        )
        fake_result = {"incident_id": "inc_owned", "pipeline_status": "COMPLETED"}

        with patch("api.routes.IncidentOrchestrator") as mock_orch:
            mock_orch.return_value.state = fake_state
            mock_orch.return_value.investigate.return_value = fake_result
            resp = alice.post("/investigations", json={"incident_id": "inc_owned"})

        assert resp.status_code == 200, resp.text
        # The orchestrator is constructed with the authenticated principal as
        # the investigation owner.
        _args, kwargs = mock_orch.call_args
        assert kwargs.get("owner_user_id") == "alice"

    def test_client_supplied_owner_field_rejected(
        self, repo, store, incidents_dir
    ) -> None:
        alice = _client_for(repo, store, incidents_dir, "alice")
        resp = alice.post(
            "/investigations",
            json={"incident_id": "inc_owned", "owner_user_id": "bob"},
        )
        # extra="forbid" rejects the unexpected field outright.
        assert resp.status_code == 400

    def test_create_collision_with_foreign_investigation_returns_404(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_state(repo, "inc_owned", "alice")
        bob = _client_for(repo, store, incidents_dir, "bob")
        resp = bob.post("/investigations", json={"incident_id": "inc_owned"})
        assert resp.status_code == 404
        assert resp.json()["error"] == "investigation_not_found"


# ===========================================================================
# GitHub connection ownership
# ===========================================================================


class _FakeRepoInfo:
    owner = "acme"
    name = "widget"
    default_branch = "main"
    visibility = "private"


class _FakeGitHubClient:
    """Minimal stand-in for GitHubClient used by connection routes."""

    def validate_repository(self, owner: str, repo: str) -> Any:
        return _FakeRepoInfo()

    def list_branches(self, *a: Any, **k: Any) -> list:
        return []

    def get_commit(self, *a: Any, **k: Any) -> Any:
        raise AssertionError("not used")

    def list_pull_requests(self, *a: Any, **k: Any) -> list:
        return []


class TestGitHubConnectionOwnership:
    def _connect(self, client: TestClient) -> Dict[str, Any]:
        resp = client.post(
            "/integrations/github/connections",
            json={"owner": "acme", "repo": "widget"},
        )
        assert resp.status_code == 201, resp.text
        return resp.json()

    def test_new_connection_inherits_authenticated_owner(
        self, repo, store, incidents_dir
    ) -> None:
        alice = _client_for(
            repo, store, incidents_dir, "alice", github_client=_FakeGitHubClient()
        )
        body = self._connect(alice)
        conn_id = body["connection_id"]

        loaded = store.get(conn_id, owner_user_id="alice")
        assert loaded is not None
        assert loaded.owner_user_id == "alice"
        # The response never exposes ownership internals or credentials.
        assert "credential" not in json.dumps(body).lower()

    def test_same_github_repo_connectable_by_two_users(
        self, repo, store, incidents_dir
    ) -> None:
        alice = _client_for(
            repo, store, incidents_dir, "alice", github_client=_FakeGitHubClient()
        )
        bob = _client_for(
            repo, store, incidents_dir, "bob", github_client=_FakeGitHubClient()
        )
        a = self._connect(alice)
        b = self._connect(bob)
        # Per-owner uniqueness: distinct connection IDs, both retrievable
        # only by their owner.
        assert a["connection_id"] != b["connection_id"]
        assert (
            bob.get(f"/integrations/github/connections/{a['connection_id']}")
            .status_code
            == 404
        )

    def test_list_and_get_scoped_to_owner(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_connection(store, "conn_a", "alice")
        _seed_connection(store, "conn_b", "bob")
        _seed_connection(store, "conn_l", None)  # legacy-owned

        alice = _client_for(repo, store, incidents_dir, "alice")
        bob = _client_for(repo, store, incidents_dir, "bob")
        legacy = _client_for(repo, store, incidents_dir, "legacy")

        assert [
            c["connection_id"]
            for c in alice.get("/integrations/github/connections").json()[
                "connections"
            ]
        ] == ["conn_a"]
        assert [
            c["connection_id"]
            for c in bob.get("/integrations/github/connections").json()[
                "connections"
            ]
        ] == ["conn_b"]
        assert [
            c["connection_id"]
            for c in legacy.get("/integrations/github/connections").json()[
                "connections"
            ]
        ] == ["conn_l"]

        assert alice.get("/integrations/github/connections/conn_a").status_code == 200
        assert bob.get("/integrations/github/connections/conn_a").status_code == 404
        assert bob.get("/integrations/github/connections/conn_l").status_code == 404

    def test_foreign_disconnect_cannot_delete(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_connection(store, "conn_a", "alice")
        bob = _client_for(repo, store, incidents_dir, "bob")

        resp = bob.delete("/integrations/github/connections/conn_a")
        # Idempotent contract: indistinguishable from "nothing to delete".
        assert resp.status_code == 200
        assert resp.json()["deleted"] is False
        # Alice's connection is untouched.
        assert store.get("conn_a", owner_user_id="alice") is not None

    def test_owner_disconnect_deletes(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_connection(store, "conn_a", "alice")
        alice = _client_for(repo, store, incidents_dir, "alice")
        resp = alice.delete("/integrations/github/connections/conn_a")
        assert resp.status_code == 200
        assert resp.json()["deleted"] is True
        assert store.get("conn_a") is None

    def test_investigation_create_rejects_foreign_connection(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_connection(store, "conn_a", "alice")
        bob = _client_for(
            repo, store, incidents_dir, "bob", github_client=_FakeGitHubClient()
        )

        resp = bob.post(
            "/investigations",
            json={
                "incident_id": "inc_owned",
                "github_connection_id": "conn_a",
                "github_ref": "main",
            },
        )
        assert resp.status_code == 404
        assert resp.json()["error"] == "connection_not_found"

    def test_investigation_create_accepts_own_connection(
        self, repo, store, incidents_dir
    ) -> None:
        _seed_connection(store, "conn_a", "alice")  # default status: connected

        alice = _client_for(
            repo, store, incidents_dir, "alice", github_client=_FakeGitHubClient()
        )
        fake_state = InvestigationState(
            incident_id="inc_owned", status=IncidentStatus.COMPLETED
        )
        fake_result = {"incident_id": "inc_owned", "pipeline_status": "COMPLETED"}

        with patch("api.routes.IncidentOrchestrator") as mock_orch:
            mock_orch.return_value.state = fake_state
            mock_orch.return_value.investigate.return_value = fake_result
            resp = alice.post(
                "/investigations",
                json={
                    "incident_id": "inc_owned",
                    "github_connection_id": "conn_a",
                    "github_ref": "main",
                },
            )
        # The connection resolves for the owner; downstream stages are mocked
        # so any non-4xx outcome proves the ownership gate passed. A GitHub
        # context may still fail on client specifics — assert only that the
        # failure is NOT connection_not_found.
        assert resp.status_code != 404 or resp.json().get("error") != "connection_not_found"


# ===========================================================================
# Live PostgreSQL ownership boundary
# ===========================================================================


@pytest.mark.skipif(
    not POSTGRES_AVAILABLE, reason="PostgreSQL is not available at " + PG_URL
)
class TestPostgresApiOwnershipLive:
    """API ownership enforcement against the real PostgreSQL backend.

    Uses throwaway ``apiown_*`` user ids and ``apilive_*`` investigation ids,
    removed in teardown, so the shared development database is untouched.
    """

    @pytest.fixture(scope="class", autouse=True)
    def _schema(self) -> None:
        with PostgresRepository(PG_URL) as r:
            r.initialize_schema()

    @pytest.fixture
    def pg(self, incidents_dir: Path):
        repo = PostgresRepository(PG_URL)
        store = PostgresIntegrationStore(repo.pool)
        suffix = uuid.uuid4().hex[:8]
        user_a = f"apiown_a_{suffix}"
        user_b = f"apiown_b_{suffix}"
        inv_a = f"apilive_a_{suffix}"
        with PostgresUserStore(repo.pool) as user_store:
            user_store.create_user(User(user_id=user_a))
            user_store.create_user(User(user_id=user_b))
        yield repo, store, user_a, user_b, inv_a
        try:
            with repo.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM investigations WHERE investigation_id = %s;",
                            (inv_a,),
                        )
                        cur.execute(
                            "DELETE FROM users WHERE user_id IN (%s, %s);",
                            (user_a, user_b),
                        )
        except Exception:
            pass
        repo.close()

    def test_live_pg_list_get_and_approval_are_owner_scoped(
        self, pg, incidents_dir: Path
    ) -> None:
        repo, store, user_a, user_b, inv_a = pg
        _seed_state(repo, inv_a, user_a, with_proposal=True)

        app_a = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            default_user_id=user_a,
        )
        app_b = create_app(
            repository=repo,
            integration_store=store,
            incidents_root=incidents_dir,
            default_user_id=user_b,
        )
        client_a = TestClient(app_a)
        client_b = TestClient(app_b)

        # List isolation on the real backend.
        assert inv_a in client_a.get("/investigations").json()["investigations"]
        assert inv_a not in client_b.get("/investigations").json()["investigations"]

        # Read isolation: foreign-owned is a plain 404.
        assert client_b.get(f"/investigations/{inv_a}").status_code == 404
        assert client_a.get(f"/investigations/{inv_a}").status_code == 200

        # Approval attribution uses the authenticated principal, and user B
        # cannot decide on user A's proposal.
        denied = client_b.post(
            f"/investigations/{inv_a}/approval",
            json={
                "proposal_id": "FIX-001",
                "decision": "approved",
                "reviewer": "mallory",
            },
        )
        assert denied.status_code == 404

        approved = client_a.post(
            f"/investigations/{inv_a}/approval",
            json={
                "proposal_id": "FIX-001",
                "decision": "approved",
                "reviewer": "someone-else",
            },
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["approval"]["approved_by"] == user_a
