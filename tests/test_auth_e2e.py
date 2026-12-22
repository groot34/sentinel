"""Mission 28.1.3.4 — live integration tests for cookie authentication.

Runs against isolated throwaway PostgreSQL schemas (``auth_e2e_*``) on
``SENTINEL_DATABASE_URL``. Covers gaps not already exercised by
``test_auth_api.py``: legacy-account login rejection, session-cookie
ownership isolation across two real users (investigations *and* GitHub
connections), non-disclosing 404s, mutating-route ownership, SSE cookie
authentication and CSRF Origin edge cases.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from starlette.testclient import TestClient

from api.app import create_app
from core.domain.state import InvestigationState
from core.integrations.postgres_store import PostgresIntegrationStore
from core.integrations.repository_store import GitHubConnection
from core.persistence.postgres import PostgresRepository
from core.persistence.schema import apply_migrations
from core.persistence.users import PostgresUserStore
from core.security.passwords import hash_password

PG_URL = os.getenv(
    "SENTINEL_DATABASE_URL",
    "postgresql://sentinel:sentinel_dev_password@localhost:5432/sentinel_db",
)
SQL_DIR = Path(__file__).resolve().parent.parent / "core" / "persistence" / "sql"
TEST_ORIGIN = "http://testserver"
PASSWORD = "sup3r-secret-passphrase"


def _pg_available() -> bool:
    try:
        with psycopg.connect(PG_URL, connect_timeout=1) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() == (1,)
    except Exception:
        return False


POSTGRES_AVAILABLE = _pg_available()
pytestmark = pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")


@pytest.fixture(scope="module")
def e2e_schema():
    """One isolated ``auth_e2e_*`` schema for the whole module."""
    schema = f"auth_e2e_{uuid.uuid4().hex[:10]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conn = psycopg.connect(PG_URL, options=f"-c search_path={schema}", connect_timeout=3)
    conninfo = make_conninfo(PG_URL, options=f"-c search_path={schema}")
    try:
        apply_migrations(conn, sql_dir=SQL_DIR)
        conn.commit()
        yield conn, conninfo
    finally:
        conn.close()
        admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


@pytest.fixture
def env(e2e_schema):
    """App + repo + integration store on the shared isolated schema."""
    conn, conninfo = e2e_schema
    repo = PostgresRepository(conninfo)
    store = PostgresIntegrationStore(repo.pool)
    app = create_app(
        repository=repo,
        integration_store=store,
        allow_registration=True,
        trusted_origins=[TEST_ORIGIN],
        cookie_secure=False,
    )
    client = TestClient(app)
    yield client, repo, store, conn
    repo.close()


def _headers():
    return {"Content-Type": "application/json", "Origin": TEST_ORIGIN}


def _register(client: TestClient, email: str, name: str = "T"):
    resp = client.post(
        "/auth/register",
        json={"email": email, "password": PASSWORD, "display_name": name},
        headers=_headers(),
    )
    assert resp.status_code == 201, resp.text
    client.cookies.clear()
    return resp.json()["user"]


def _login(client: TestClient, email: str):
    resp = client.post(
        "/auth/login",
        json={"email": email, "password": PASSWORD},
        headers=_headers(),
    )
    assert resp.status_code == 200, resp.text


def _user_id(client: TestClient) -> str:
    return client.get("/auth/me").json()["user"]["user_id"]


def _seed_investigation(repo: PostgresRepository, incident_id: str, owner: str):
    repo.save(
        InvestigationState(
            incident_id=incident_id, status="COMPLETED", owner_user_id=owner
        )
    )


# ---------------------------------------------------------------------------
# Legacy account
# ---------------------------------------------------------------------------


class TestLegacyAccount:
    def test_legacy_user_cannot_log_in(self, env):
        client, repo, store, conn = env
        # Legacy row exists (role 'legacy', no password hash) — it must never
        # authenticate through the password flow.
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO users (user_id, issuer, subject, email, role) "
                "VALUES ('legacy', 'sentinel', 'legacy', 'legacy@sentinel.local', 'legacy') "
                "ON CONFLICT (user_id) DO NOTHING"
            )
        conn.commit()

        resp = client.post(
            "/auth/login",
            json={"email": "legacy@sentinel.local", "password": PASSWORD},
            headers=_headers(),
        )
        assert resp.status_code == 401
        assert resp.json()["error"] == "invalid_credentials"

    def test_new_registration_never_gets_legacy_identity(self, env):
        client, *_ = env
        user = _register(client, f"reg_{uuid.uuid4().hex[:8]}@x.com")
        assert user["user_id"] != "legacy"
        assert user["role"] == "user"


# ---------------------------------------------------------------------------
# Ownership isolation between two session users
# ---------------------------------------------------------------------------


class TestSessionOwnership:
    def _two_users(self, env):
        client, repo, store, conn = env
        suffix = uuid.uuid4().hex[:8]
        a = _register(client, f"a_{suffix}@x.com", "User A")
        _login(client, f"a_{suffix}@x.com")
        client_a = client
        # Second user on a separate client (separate cookie jar).
        client_b = TestClient(client_a.app)
        b = _register(client_b, f"b_{suffix}@x.com", "User B")
        _login(client_b, f"b_{suffix}@x.com")
        return client_a, client_b, a["user_id"], b["user_id"], repo, store

    def test_cross_owner_investigation_access_denied(self, env):
        client_a, client_b, uid_a, uid_b, repo, _ = self._two_users(env)
        _seed_investigation(repo, "inc_e2e_a", uid_a)
        _seed_investigation(repo, "inc_e2e_b", uid_b)

        # A sees only A's investigation.
        ids_a = client_a.get("/investigations").json()["investigations"]
        assert "inc_e2e_a" in ids_a and "inc_e2e_b" not in ids_a
        assert client_a.get("/investigations/inc_e2e_a").status_code == 200

        # B cannot read, resume or approve A's investigation — same 404 as a
        # missing id (existence is not disclosed).
        for resp in (
            client_b.get("/investigations/inc_e2e_a"),
            client_b.get("/investigations/does_not_exist"),
        ):
            assert resp.status_code == 404
            assert resp.json()["error"] == "investigation_not_found"

        resp = client_b.post(
            "/investigations/inc_e2e_a/resume",
            json={},
            headers=_headers(),
        )
        assert resp.status_code == 404

        resp = client_b.post(
            "/investigations/inc_e2e_a/approval",
            json={
                "proposal_id": "FIX-001",
                "decision": "approved",
                "reviewer": "mallory",
            },
            headers=_headers(),
        )
        assert resp.status_code == 404

        # And A cannot see B's either.
        assert client_a.get("/investigations/inc_e2e_b").status_code == 404

    def test_github_connections_scoped_to_owner(self, env):
        client_a, client_b, uid_a, uid_b, repo, store = self._two_users(env)
        store.create(
            GitHubConnection(
                connection_id="conn_e2e_a",
                label="A repo",
                owner="acme",
                repo="repo-a",
                owner_user_id=uid_a,
            )
        )
        store.create(
            GitHubConnection(
                connection_id="conn_e2e_b",
                label="B repo",
                owner="acme",
                repo="repo-b",
                owner_user_id=uid_b,
            )
        )

        conns_a = {
            c["connection_id"]
            for c in client_a.get("/integrations/github/connections").json()[
                "connections"
            ]
        }
        conns_b = {
            c["connection_id"]
            for c in client_b.get("/integrations/github/connections").json()[
                "connections"
            ]
        }
        assert conns_a == {"conn_e2e_a"}
        assert conns_b == {"conn_e2e_b"}

        assert (
            client_b.get("/integrations/github/connections/conn_e2e_a").status_code
            == 404
        )
        # DELETE is idempotent: a foreign-owned connection is indistinguishable
        # from a missing one — 200 with deleted:false, existence not leaked.
        resp = client_b.delete(
            "/integrations/github/connections/conn_e2e_a",
            headers=_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["deleted"] is False
        # A's connection survives B's delete attempt.
        assert (
            client_a.get("/integrations/github/connections/conn_e2e_a").status_code
            == 200
        )


# ---------------------------------------------------------------------------
# SSE over the session cookie
# ---------------------------------------------------------------------------


class TestSseCookieAuth:
    def test_sse_stream_requires_valid_session(self, env):
        client, repo, store, conn = env
        suffix = uuid.uuid4().hex[:8]
        _register(client, f"sse_{suffix}@x.com")
        _login(client, f"sse_{suffix}@x.com")
        uid = _user_id(client)
        _seed_investigation(repo, "inc_e2e_sse", uid)

        # Valid cookie → stream endpoint authorises (200 + event-stream type).
        # The stream itself is long-lived; assert headers then close.
        with client.stream(
            "GET",
            "/investigations/inc_e2e_sse/events",
            headers={"Accept": "text/event-stream"},
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers["content-type"]

        # JSON history path works with the same cookie.
        resp = client.get(
            "/investigations/inc_e2e_sse/events",
            headers={"Accept": "application/json"},
        )
        assert resp.status_code == 200
        assert "events" in resp.json()

        # No cookie → 401 (auth-enabled semantics: dev identity absent here
        # because a cookie was presented? No — anonymous falls to dev identity
        # only when NO credential is presented; use invalid cookie for the
        # fail-closed proof and a fresh client for anonymous behaviour).")
        anon = TestClient(client.app)
        resp = anon.get(
            "/investigations/inc_e2e_sse/events",
            headers={"Accept": "application/json", "Cookie": "sentinel_session=bad"},
        )
        assert resp.status_code == 401

        # Revoked session → 401 on the SSE endpoint too.
        with conn.cursor() as cur:
            cur.execute("UPDATE auth_sessions SET revoked_at = NOW()")
        conn.commit()
        resp = client.get(
            "/investigations/inc_e2e_sse/events",
            headers={"Accept": "application/json"},
        )
        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# CSRF Origin edge cases
# ---------------------------------------------------------------------------


class TestCsrfEdgeCases:
    def test_malformed_and_duplicate_origins_rejected(self, env):
        client, *_ = env
        suffix = uuid.uuid4().hex[:8]
        _register(client, f"csrf_{suffix}@x.com")
        _login(client, f"csrf_{suffix}@x.com")

        for origin in (
            "null",
            "http://evil.example.com",
            "http://testserver.evil.com",
            "testserver",
            "",
        ):
            resp = client.post(
                "/investigations",
                json={"incident_id": "x"},
                headers={"Origin": origin},
            )
            assert resp.status_code == 403, origin

        # Two Origin headers → ambiguous → rejected (never trusted).
        resp = client.post(
            "/investigations",
            json={"incident_id": "x"},
            headers=[
                ("Origin", TEST_ORIGIN),
                ("Origin", "http://evil.example.com"),
            ],
        )
        assert resp.status_code == 403

        # Trusted Origin still works (request reaches handler → 4xx domain error).
        resp = client.post(
            "/investigations",
            json={"incident_id": "x"},
            headers={"Origin": TEST_ORIGIN},
        )
        assert resp.status_code in (400, 404)

    def test_referer_and_forwarded_headers_not_accepted(self, env):
        client, *_ = env
        suffix = uuid.uuid4().hex[:8]
        _register(client, f"csrf2_{suffix}@x.com")
        _login(client, f"csrf2_{suffix}@x.com")

        # Referer / X-Forwarded-Host must NOT substitute for Origin.
        resp = client.post(
            "/investigations",
            json={"incident_id": "x"},
            headers={
                "Referer": f"{TEST_ORIGIN}/investigations",
                "X-Forwarded-Host": "testserver",
                "X-Forwarded-Proto": "http",
            },
        )
        assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Mission 28.1.3.4.1 — duplicate session cookie rejection
# ---------------------------------------------------------------------------


def _cookie_token(response) -> str:
    for part in response.headers.get("set-cookie", "").split(";"):
        part = part.strip()
        if part.startswith("sentinel_session="):
            return part.split("=", 1)[1]
    raise AssertionError("no session cookie in response")


class TestDuplicateSessionCookies:
    """More than one ``sentinel_session`` cookie is ambiguous → 401."""

    def _fresh_session(self, client: TestClient, email: str) -> str:
        _register(client, email)
        resp = client.post(
            "/auth/login",
            json={"email": email, "password": PASSWORD},
            headers=_headers(),
        )
        assert resp.status_code == 200, resp.text
        return _cookie_token(resp)

    def test_two_identical_valid_cookies_rejected(self, env):
        client, *_ = env
        token = self._fresh_session(client, f"dup_{uuid.uuid4().hex[:8]}@x.com")
        cookie = f"sentinel_session={token}; sentinel_session={token}"
        resp = client.get("/auth/me", headers={"Cookie": cookie})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_two_different_values_rejected(self, env):
        client, *_ = env
        token = self._fresh_session(client, f"dup2_{uuid.uuid4().hex[:8]}@x.com")
        cookie = f"sentinel_session={token}; sentinel_session=forged-other"
        resp = client.get("/auth/me", headers={"Cookie": cookie})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    @pytest.mark.parametrize("cookie", [
        "sentinel_session=valid; sentinel_session=",       # valid + empty
        "sentinel_session=; sentinel_session",             # empty + bare
        "sentinel_session=forged; sentinel_session==bad",  # malformed + value
        "sentinel_session; sentinel_session=   ",          # bare + whitespace
    ])
    def test_duplicate_malformed_combinations_rejected(self, env, cookie):
        client, *_ = env
        resp = client.get("/auth/me", headers={"Cookie": cookie})
        assert resp.status_code == 401, cookie
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_duplicates_across_separate_cookie_headers(self, env):
        """Duplicates split across two Cookie headers are still duplicates."""
        client, *_ = env
        token = self._fresh_session(client, f"dup3_{uuid.uuid4().hex[:8]}@x.com")
        resp = client.get(
            "/auth/me",
            headers=[
                ("Cookie", f"sentinel_session={token}"),
                ("Cookie", "sentinel_session=other"),
            ],
        )
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_duplicates_with_api_key_rejected(self, env, e2e_schema):
        """Duplicate cookies + any Authorization header → ambiguous 401,
        whether or not the key itself is valid (rejection precedes key checks)."""
        client, repo, store, conn, *_ = env
        conninfo = e2e_schema[1]
        api_app = create_app(
            repository=PostgresRepository(conninfo),
            integration_store=PostgresIntegrationStore(conninfo),
            allow_registration=True,
            trusted_origins=[TEST_ORIGIN],
            cookie_secure=False,
            auth_enabled=True,
            api_key="svc-key-e2e",
            api_key_user_id="svc_e2e",
        )
        token = self._fresh_session(client, f"dupk_{uuid.uuid4().hex[:8]}@x.com")
        dup = f"sentinel_session={token}; sentinel_session={token}"

        for key in ("svc-key-e2e", "wrong-key"):
            resp = client.get(
                "/investigations",
                headers={"Cookie": dup, "Authorization": f"Bearer {key}"},
            )
            assert resp.status_code == 401, key
            assert resp.json()["error"] == "ambiguous_credentials"

        # Sanity: API-key-only on the auth-enabled app still works.
        svc = TestClient(api_app)
        resp = svc.get("/investigations",
                       headers={"Authorization": "Bearer svc-key-e2e"})
        assert resp.status_code == 200

    def test_no_identity_established_for_duplicates(self, env):
        """Duplicate cookies must not yield session OR dev/API identity."""
        client, *_ = env
        token = self._fresh_session(client, f"dupi_{uuid.uuid4().hex[:8]}@x.com")
        # /auth/me would return the profile for a valid single cookie.
        assert client.get("/auth/me").status_code == 200
        dup = f"sentinel_session={token}; sentinel_session={token}"
        resp = client.get("/auth/me", headers={"Cookie": dup})
        assert resp.status_code == 401
        assert "user" not in resp.json()
        # Protected route equally rejected — no fallback to dev identity
        # (conftest sets SENTINEL_DEFAULT_USER_ID=legacy).
        resp = client.get("/investigations", headers={"Cookie": dup})
        assert resp.status_code == 401

    def test_single_valid_cookie_still_works(self, env):
        client, *_ = env
        self._fresh_session(client, f"single_{uuid.uuid4().hex[:8]}@x.com")
        # The login cookie in the jar is a single valid cookie.
        assert client.get("/auth/me").status_code == 200

    def test_unrelated_duplicate_cookies_unaffected(self, env):
        client, *_ = env
        token = self._fresh_session(client, f"unrel_{uuid.uuid4().hex[:8]}@x.com")
        # Clear the cookie jar so only the explicit Cookie header is sent —
        # unrelated duplicate names must not affect session auth.
        client.cookies.clear()
        cookie = (
            f"sentinel_session={token}; theme=dark; theme=light; "
            "sentinel_extra=1; sentinel_extra=2"
        )
        resp = client.get("/auth/me", headers={"Cookie": cookie})
        assert resp.status_code == 200
