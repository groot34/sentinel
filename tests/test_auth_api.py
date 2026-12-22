"""Tests for Mission 28.1.3.2 — cookie-session auth API, middleware, CSRF,
rate limiting and credential coexistence.

Live PostgreSQL tests run against ``SENTINEL_DATABASE_URL`` (or the default
URL) in throwaway schemas; rate-limiter unit tests run offline. All data is
isolated — the shared database is never mutated.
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
from api.rate_limit import LoginRateLimiter, RateLimiter
from core.persistence.postgres import PostgresRepository
from core.persistence.schema import apply_migrations
from core.persistence.sessions import PostgresSessionStore
from core.persistence.users import PostgresUserStore
from core.security.passwords import hash_password, verify_password
from core.security.tokens import hash_session_token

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


# ---------------------------------------------------------------------------
# Offline: rate limiter units
# ---------------------------------------------------------------------------


class TestRateLimiter:
    def test_allows_up_to_limit_then_blocks(self):
        rl = RateLimiter(max_attempts=3, window_seconds=60)
        assert rl.allow("k") is True
        assert rl.allow("k") is True
        assert rl.allow("k") is True
        assert rl.allow("k") is False

    def test_window_reset(self):
        rl = RateLimiter(max_attempts=1, window_seconds=10)
        t = 1000.0
        assert rl.allow("k", now=t) is True
        assert rl.allow("k", now=t + 5) is False
        assert rl.allow("k", now=t + 11) is True

    def test_keys_are_independent(self):
        rl = RateLimiter(max_attempts=1, window_seconds=60)
        assert rl.allow("a") is True
        assert rl.allow("b") is True
        assert rl.allow("a") is False

    def test_bounded_memory(self):
        rl = RateLimiter(max_attempts=100, window_seconds=60, max_keys=50)
        for i in range(80):
            rl.allow(f"key-{i}")
        assert rl.tracked_keys <= 50

    def test_full_map_fails_closed_for_new_keys(self):
        rl = RateLimiter(max_attempts=100, window_seconds=3600, max_keys=3)
        assert rl.allow("a") and rl.allow("b") and rl.allow("c")
        # All three buckets live (long window): a fourth distinct key is denied.
        assert rl.allow("d") is False

    def test_login_limiter_requires_both_dimensions(self):
        ll = LoginRateLimiter(max_attempts_per_minute=2, window_seconds=60)
        assert ll.allow("1.1.1.1", "a@x.com") is True
        assert ll.allow("1.1.1.1", "a@x.com") is True
        # Same IP, different account: IP bucket exhausted → denied.
        assert ll.allow("1.1.1.1", "b@x.com") is False
        # Different IP, same account: account bucket exhausted → denied.
        assert ll.allow("2.2.2.2", "a@x.com") is False
        assert ll.allow("2.2.2.2", "c@x.com") is True


# ---------------------------------------------------------------------------
# Live PostgreSQL fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def scratch_schema():
    schema = f"authapi_{uuid.uuid4().hex[:12]}"
    admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
    admin.execute(f'CREATE SCHEMA "{schema}"')
    admin.close()
    conn = psycopg.connect(PG_URL, options=f"-c search_path={schema}", connect_timeout=3)
    conninfo = make_conninfo(PG_URL, options=f"-c search_path={schema}")
    try:
        yield conn, conninfo
    finally:
        conn.close()
        admin = psycopg.connect(PG_URL, connect_timeout=3, autocommit=True)
        admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        admin.close()


@pytest.fixture
def pg_repo(scratch_schema):
    conn, conninfo = scratch_schema
    apply_migrations(conn, sql_dir=SQL_DIR)
    conn.commit()
    repo = PostgresRepository(conninfo)
    yield conn, repo
    repo.close()


def _app(repo, *, allow_registration=True, auth_enabled=False, api_key=None,
         api_key_user_id=None, trusted_origins=None, **kwargs):
    return create_app(
        repository=repo,
        allow_registration=allow_registration,
        trusted_origins=trusted_origins if trusted_origins is not None else [TEST_ORIGIN],
        cookie_secure=False,
        auth_enabled=auth_enabled,
        api_key=api_key,
        api_key_user_id=api_key_user_id,
        **kwargs,
    )


def _client(app) -> TestClient:
    return TestClient(app)


def _json_headers():
    return {"Content-Type": "application/json", "Origin": TEST_ORIGIN}


def _register(client: TestClient, email: str, password: str = PASSWORD,
              display_name: str = None, extra_headers=None):
    body = {"email": email, "password": password}
    if display_name is not None:
        body["display_name"] = display_name
    return client.post("/auth/register", json=body,
                       headers=extra_headers or _json_headers())


def _login(client: TestClient, email: str, password: str = PASSWORD,
           extra_headers=None):
    return client.post("/auth/login",
                       json={"email": email, "password": password},
                       headers=extra_headers or _json_headers())


def _session_token(response) -> str:
    cookie = response.headers.get("set-cookie", "")
    for part in cookie.split(";"):
        part = part.strip()
        if part.startswith("sentinel_session="):
            return part.split("=", 1)[1]
    raise AssertionError(f"no session cookie in {cookie!r}")


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestRegistration:
    def test_disabled_by_default(self, pg_repo):
        _, repo = pg_repo
        app = _app(repo, allow_registration=False)
        resp = _client(app).post("/auth/register", json={
            "email": "a@b.com", "password": PASSWORD,
        }, headers=_json_headers())
        assert resp.status_code == 403
        assert resp.json()["error"] == "registration_disabled"

    def test_success_creates_user_role_and_cookie(self, pg_repo):
        conn, repo = pg_repo
        client = _client(_app(repo))
        resp = _register(client, "Alice@Example.com", display_name="Alice")
        assert resp.status_code == 201
        user = resp.json()["user"]
        assert user["role"] == "user"
        assert user["email"] == "alice@example.com"  # normalised
        assert user["display_name"] == "Alice"
        assert "password" not in resp.text and "hash" not in resp.text

        cookie = resp.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=lax" in cookie
        assert "Path=/" in cookie and "Max-Age=86400" in cookie
        assert "Domain=" not in cookie

        # Row exists with Argon2id hash, never plaintext.
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash, role FROM users WHERE user_id = %s",
                        (user["user_id"],))
            row = cur.fetchone()
        assert row[1] == "user"
        assert row[0].startswith("$argon2id$")
        assert PASSWORD not in row[0]
        assert verify_password(row[0], PASSWORD)

    def test_duplicate_and_case_variant_rejected(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        assert _register(client, "dup@x.com").status_code == 201
        assert _register(client, "dup@x.com").status_code == 409
        assert _register(client, "DUP@x.com").status_code == 409

    def test_client_cannot_set_role_or_user_id(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        for extra in ({"role": "admin"}, {"user_id": "legacy"}, {"role": "legacy"}):
            body = {"email": f"e{uuid.uuid4().hex[:6]}@x.com",
                    "password": PASSWORD, **extra}
            resp = client.post("/auth/register", json=body, headers=_json_headers())
            assert resp.status_code == 400, extra

    def test_legacy_cannot_be_registered(self, pg_repo):
        conn, repo = pg_repo
        client = _client(_app(repo))
        resp = _register(client, "legacy@x.com")
        assert resp.status_code == 201
        with conn.cursor() as cur:
            cur.execute("SELECT user_id, role FROM users WHERE user_id = 'legacy'")
            assert cur.fetchone() == ("legacy", "legacy")
        # New account is a distinct opaque id, not 'legacy'.
        assert resp.json()["user"]["user_id"] != "legacy"

    def test_short_password_rejected(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        resp = _register(client, "pw@x.com", password="short")
        assert resp.status_code == 400

    def test_invalid_email_rejected(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        resp = _register(client, "not-an-email")
        assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestLogin:
    def _registered(self, client):
        resp = _register(client, "login@x.com")
        assert resp.status_code == 201
        client.cookies.clear()
        return resp.json()["user"]["user_id"]

    def test_valid_credentials(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        user_id = self._registered(client)
        resp = _login(client, "LOGIN@x.com")  # case-insensitive email
        assert resp.status_code == 200
        assert resp.json()["user"]["user_id"] == user_id
        assert "sentinel_session=" in resp.headers["set-cookie"]

    def test_wrong_password_and_unknown_email_same_error(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        self._registered(client)
        r1 = _login(client, "login@x.com", password="wrong-password-1")
        r2 = _login(client, "ghost@x.com", password="wrong-password-1")
        assert r1.status_code == r2.status_code == 401
        assert r1.json() == r2.json()
        assert r1.json()["error"] == "invalid_credentials"

    def test_disabled_user_cannot_login(self, pg_repo):
        conn, repo = pg_repo
        client = _client(_app(repo))
        uid = self._registered(client)
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET disabled_at = NOW() WHERE user_id = %s", (uid,))
        conn.commit()
        resp = _login(client, "login@x.com")
        assert resp.status_code == 401

    def test_no_session_for_invalid_credentials(self, pg_repo):
        conn, repo = pg_repo
        client = _client(_app(repo))
        self._registered(client)
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM auth_sessions")
            before = cur.fetchone()[0]
        _login(client, "login@x.com", password="bad-password")
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM auth_sessions")
            assert cur.fetchone()[0] == before

    def test_rate_limit_blocks_after_five(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        self._registered(client)
        codes = [
            _login(client, "login@x.com", password=f"bad-{i}").status_code
            for i in range(6)
        ]
        assert codes[:5] == [401] * 5
        assert codes[5] == 429

    def test_rate_limit_is_per_account(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        self._registered(client)
        for i in range(5):
            _login(client, "login@x.com", password="bad")
        # Different account from same IP still allowed (account bucket fresh,
        # IP bucket shared — IP limit is also 5 so use fresh app limiter via
        # second account check on account dimension only).
        resp = _login(client, "other@x.com", password="bad")
        # IP bucket exhausted too → still 429; proves composite limiting.
        assert resp.status_code == 429


# ---------------------------------------------------------------------------
# Sessions, logout, /auth/me
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestSessions:
    def _login_client(self, repo, email="sess@x.com"):
        client = _client(_app(repo))
        assert _register(client, email).status_code == 201
        client.cookies.clear()
        assert _login(client, email).status_code == 200
        return client

    def test_valid_cookie_reaches_me(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo)
        resp = client.get("/auth/me")
        assert resp.status_code == 200
        body = resp.json()
        assert body["user"]["email"] == "sess@x.com"
        assert body["user"]["role"] == "user"
        assert "password" not in resp.text and "hash" not in resp.text
        assert "expires_at" in body["session"]

    def test_me_without_session_401(self, pg_repo):
        _, repo = pg_repo
        resp = _client(_app(repo)).get("/auth/me")
        assert resp.status_code == 401

    def test_unknown_and_malformed_cookie_fail(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        for bad in ("sentinel_session=deadbeef", "sentinel_session=", "other=1"):
            client.cookies.clear()
            resp = client.get("/auth/me", headers={"Cookie": bad})
            assert resp.status_code == 401, bad

    def test_revoked_session_fails(self, pg_repo):
        conn, repo = pg_repo
        client = self._login_client(repo)
        # Revoke every session server-side, then the cookie must fail.
        with conn.cursor() as cur:
            cur.execute("UPDATE auth_sessions SET revoked_at = NOW()")
        conn.commit()
        assert client.get("/auth/me").status_code == 401

    def test_expired_session_fails(self, pg_repo):
        conn, repo = pg_repo
        client = self._login_client(repo)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE auth_sessions SET created_at = NOW() - INTERVAL '25 hours', "
                "expires_at = NOW() - INTERVAL '1 hour'"
            )
        conn.commit()
        assert client.get("/auth/me").status_code == 401

    def test_disabled_user_session_fails(self, pg_repo):
        conn, repo = pg_repo
        client = self._login_client(repo)
        with conn.cursor() as cur:
            cur.execute("UPDATE users SET disabled_at = NOW() WHERE email = 'sess@x.com'")
        conn.commit()
        assert client.get("/auth/me").status_code == 401

    def test_logout_revokes_and_clears(self, pg_repo):
        conn, repo = pg_repo
        client = self._login_client(repo)
        resp = client.post("/auth/logout", headers=_json_headers())
        assert resp.status_code == 204
        assert "Max-Age=0" in resp.headers.get("set-cookie", "") or \
               "expires" in resp.headers.get("set-cookie", "").lower()
        # Session revoked server-side: even replaying the cookie fails.
        assert client.get("/auth/me").status_code == 401
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM auth_sessions WHERE revoked_at IS NOT NULL")
            assert cur.fetchone()[0] == 1

    def test_logout_idempotent_without_session(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        resp = client.post("/auth/logout", headers=_json_headers())
        assert resp.status_code == 204


# ---------------------------------------------------------------------------
# Middleware, identity and coexistence
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestMiddlewareIdentity:
    def _login_client(self, repo, email="mw@x.com"):
        client = _client(_app(repo))
        assert _register(client, email).status_code == 201
        client.cookies.clear()
        assert _login(client, email).status_code == 200
        return client

    def test_session_principal_reaches_owned_routes(self, pg_repo):
        """Session user sees own investigations; foreign/legacy get 404."""
        from core.domain.state import InvestigationState
        from core.domain.user import LEGACY_USER_ID

        conn, repo = pg_repo
        client = self._login_client(repo, "owner@x.com")
        me = client.get("/auth/me").json()
        uid = me["user"]["user_id"]

        repo.save(InvestigationState(incident_id="inc_mine", status="COMPLETED",
                                     owner_user_id=uid))
        repo.save(InvestigationState(incident_id="inc_legacy", status="COMPLETED",
                                     owner_user_id=LEGACY_USER_ID))

        assert client.get("/investigations").json()["investigations"] == ["inc_mine"]
        assert client.get("/investigations/inc_mine").status_code == 200
        assert client.get("/investigations/inc_legacy").status_code == 404

    def test_anonymous_protected_get_401(self, pg_repo):
        """With API-key auth enabled (production posture), no credential → 401."""
        _, repo = pg_repo
        app = _app(repo, auth_enabled=True, api_key="svc-key-123",
                   api_key_user_id="svc_acct")
        client = _client(app)
        assert client.get("/investigations").status_code == 401

    def test_invalid_cookie_no_dev_fallback(self, pg_repo):
        """conftest sets SENTINEL_DEFAULT_USER_ID=legacy — invalid cookie must
        NOT resolve to it."""
        _, repo = pg_repo
        client = _client(_app(repo))
        resp = client.get("/investigations",
                          headers={"Cookie": "sentinel_session=forged-token"})
        assert resp.status_code == 401

    def test_session_works_with_api_key_auth_enabled(self, pg_repo):
        """Cookie session bypasses Bearer requirement; API-key-only still works."""
        _, repo = pg_repo
        app = _app(repo, auth_enabled=True, api_key="svc-key-123",
                   api_key_user_id="svc_acct")
        client = _client(app)
        assert _register(client, "combo@x.com").status_code == 201
        client.cookies.clear()
        assert _login(client, "combo@x.com").status_code == 200
        # Session-authenticated GET works with auth enabled and no Bearer key.
        assert client.get("/investigations").status_code == 200
        # API-key-only service call still works.
        svc = _client(app)
        svc.cookies.clear()
        resp = svc.get("/investigations", headers={"Authorization": "Bearer svc-key-123"})
        assert resp.status_code == 200
        # Anonymous GET under auth → 401 (H1 preserved).
        anon = _client(app)
        assert anon.get("/investigations").status_code == 401

    def test_cookie_plus_api_key_rejected(self, pg_repo):
        _, repo = pg_repo
        app = _app(repo, auth_enabled=True, api_key="svc-key-123",
                   api_key_user_id="svc_acct")
        client = _client(app)
        assert _register(client, "both@x.com").status_code == 201
        client.cookies.clear()
        assert _login(client, "both@x.com").status_code == 200
        resp = client.get("/investigations",
                          headers={"Authorization": "Bearer svc-key-123"})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_invalid_cookie_plus_api_key_rejected(self, pg_repo):
        _, repo = pg_repo
        app = _app(repo, auth_enabled=True, api_key="svc-key-123",
                   api_key_user_id="svc_acct")
        client = _client(app)
        resp = client.get("/investigations",
                          headers={"Authorization": "Bearer svc-key-123",
                                   "Cookie": "sentinel_session=forged"})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_public_health_ready_unchanged(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        assert client.get("/health").status_code == 200
        assert client.get("/ready").status_code == 200
        # Even with garbage credentials present.
        resp = client.get("/health", headers={"Cookie": "sentinel_session=bad",
                                              "Authorization": "Bearer x"})
        assert resp.status_code == 200

    def test_session_mutation_requires_api_key_bypass(self, pg_repo):
        """Session-authenticated POST reaches handler (api-key guard steps aside)."""
        _, repo = pg_repo
        app = _app(repo, auth_enabled=True, api_key="svc-key-123",
                   api_key_user_id="svc_acct")
        client = _client(app)
        assert _register(client, "mut@x.com").status_code == 201
        client.cookies.clear()
        assert _login(client, "mut@x.com").status_code == 200
        # POST without Origin → CSRF 403 before reaching handler.
        resp = client.post("/investigations", json={"incident_id": "x"})
        assert resp.status_code == 403
        # With trusted Origin → passes auth layers (fails later on missing
        # incident dir, proving it reached the handler).
        resp = client.post("/investigations", json={"incident_id": "x"},
                           headers={"Origin": TEST_ORIGIN})
        assert resp.status_code in (400, 404)


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestCSRF:
    def _login_client(self, repo, email="csrf@x.com"):
        client = _client(_app(repo))
        assert _register(client, email).status_code == 201
        client.cookies.clear()
        assert _login(client, email).status_code == 200
        return client

    def test_login_requires_trusted_origin(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        assert _register(client, "o@x.com").status_code == 201
        client.cookies.clear()
        # Missing Origin → 403 (documented strict policy).
        resp = client.post("/auth/login", json={"email": "o@x.com", "password": PASSWORD})
        assert resp.status_code == 403
        # Untrusted Origin → 403.
        resp = client.post("/auth/login", json={"email": "o@x.com", "password": PASSWORD},
                           headers={"Origin": "https://evil.example.com"})
        assert resp.status_code == 403
        # Trusted Origin → 200.
        resp = _login(client, "o@x.com")
        assert resp.status_code == 200

    def test_register_csrf_rejected(self, pg_repo):
        _, repo = pg_repo
        client = _client(_app(repo))
        resp = client.post("/auth/register",
                           json={"email": "r@x.com", "password": PASSWORD},
                           headers={"Origin": "https://evil.example.com",
                                    "Content-Type": "application/json"})
        assert resp.status_code == 403

    def test_session_mutation_origin_enforced(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo)
        # Cookie-authenticated POST to owned route: untrusted Origin → 403.
        resp = client.post("/investigations", json={"incident_id": "x"},
                           headers={"Origin": "https://evil.example.com"})
        assert resp.status_code == 403
        # Missing Origin → 403.
        resp = client.post("/investigations", json={"incident_id": "x"})
        assert resp.status_code == 403
        # GET (safe method) unaffected by Origin policy.
        assert client.get("/investigations").status_code == 200

    def test_logout_csrf_enforced(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo)
        resp = client.post("/auth/logout",
                           headers={"Origin": "https://evil.example.com"})
        assert resp.status_code == 403
        # Session still valid after rejected logout.
        assert client.get("/auth/me").status_code == 200

    def test_api_key_calls_unaffected_by_csrf(self, pg_repo):
        """API-key-only service calls keep existing behaviour (no Origin needed)."""
        _, repo = pg_repo
        app = _app(repo, auth_enabled=True, api_key="svc-key-123",
                   api_key_user_id="svc_acct")
        client = _client(app)
        resp = client.get("/investigations",
                          headers={"Authorization": "Bearer svc-key-123"})
        assert resp.status_code == 200

    def test_trusted_origins_validated_at_startup(self, pg_repo):
        _, repo = pg_repo
        with pytest.raises(ValueError):
            _app(repo, trusted_origins=["https://*.evil.com"])
        with pytest.raises(ValueError):
            _app(repo, trusted_origins=["https://ok.com/path"])


# ---------------------------------------------------------------------------
# User-store credential methods (store level)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestUserStoreCredentials:
    def test_get_user_by_email_case_insensitive(self, pg_repo):
        conn, repo = pg_repo
        store = PostgresUserStore(repo.pool)
        from core.domain.user import User, ROLE_USER
        store.create_user_with_password(
            User(user_id="u_emailtest", email="Mixed@Case.com", role=ROLE_USER),
            hash_password(PASSWORD),
        )
        rec = store.get_user_by_email("mixed@case.COM")
        assert rec is not None and rec.user.user_id == "u_emailtest"
        assert rec.password_hash.startswith("$argon2id$")
        assert store.get_user_by_email("absent@x.com") is None

    def test_duplicate_email_race_safe(self, pg_repo):
        _, repo = pg_repo
        store = PostgresUserStore(repo.pool)
        from core.domain.user import User, ROLE_USER
        from core.persistence.users import DuplicateUserError
        store.create_user_with_password(
            User(user_id="u_dup1", email="dup2@x.com", role=ROLE_USER),
            hash_password(PASSWORD),
        )
        with pytest.raises(DuplicateUserError):
            store.create_user_with_password(
                User(user_id="u_dup2", email="DUP2@x.com", role=ROLE_USER),
                hash_password(PASSWORD),
            )


# ---------------------------------------------------------------------------
# Mission 28.1.3.2.1 — ambiguous session + API-key credential rejection
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POSTGRES_AVAILABLE, reason="PostgreSQL not available")
class TestAmbiguousCredentials:
    """Policy matrix: session cookie x API key must never both authenticate.

    App runs with API-key auth ENABLED so the coexistence rules are exercised
    against the real credential guard, not just the session middleware.
    """

    API_KEY = "svc-key-abc123"
    SVC_USER = "svc_acct"

    def _app(self, repo):
        return _app(repo, auth_enabled=True, api_key=self.API_KEY,
                   api_key_user_id=self.SVC_USER)

    def _login_client(self, repo, email="amb@x.com"):
        client = _client(self._app(repo))
        assert _register(client, email).status_code == 201
        client.cookies.clear()
        assert _login(client, email).status_code == 200
        return client

    def _valid_cookie(self, client: TestClient) -> str:
        return f"sentinel_session={_session_token(_login(client, 'amb@x.com'))}"

    # -- rejection cases -------------------------------------------------

    def test_valid_session_plus_valid_key_rejected(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo)
        cookie = self._valid_cookie(client)
        for path in ("/investigations", "/auth/me"):
            resp = client.get(path, headers={
                "Cookie": cookie, "Authorization": f"Bearer {self.API_KEY}"})
            assert resp.status_code == 401, path
            assert resp.json()["error"] == "ambiguous_credentials"

    def test_valid_session_plus_invalid_key_rejected(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo)
        cookie = self._valid_cookie(client)
        resp = client.get("/investigations", headers={
            "Cookie": cookie, "Authorization": "Bearer not-the-key"})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_invalid_session_plus_valid_key_rejected(self, pg_repo):
        _, repo = pg_repo
        client = _client(self._app(repo))
        resp = client.get("/investigations", headers={
            "Cookie": "sentinel_session=forged-token",
            "Authorization": f"Bearer {self.API_KEY}"})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    @pytest.mark.parametrize("cookie", [
        "sentinel_session=",      # empty value
        "sentinel_session",       # bare name, no '='
        "sentinel_session=   ",   # whitespace value
        "sentinel_session=;",     # empty among other cookies
    ])
    def test_malformed_cookie_plus_valid_key_rejected(self, pg_repo, cookie):
        """A presented-but-empty cookie is an invalid credential, not absent."""
        _, repo = pg_repo
        client = _client(self._app(repo))
        resp = client.get("/investigations", headers={
            "Cookie": cookie, "Authorization": f"Bearer {self.API_KEY}"})
        assert resp.status_code == 401, cookie
        assert resp.json()["error"] == "ambiguous_credentials"

    def test_ambiguous_mutation_rejected(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo)
        cookie = self._valid_cookie(client)
        resp = client.post("/investigations", json={"incident_id": "x"}, headers={
            "Cookie": cookie,
            "Authorization": f"Bearer {self.API_KEY}",
            "Origin": TEST_ORIGIN})
        assert resp.status_code == 401
        assert resp.json()["error"] == "ambiguous_credentials"

    # -- single-credential cases ------------------------------------------

    def test_session_only_uses_session_identity(self, pg_repo):
        _, repo = pg_repo
        client = self._login_client(repo, "sessonly@x.com")
        resp = client.get("/auth/me")
        assert resp.status_code == 200
        assert resp.json()["user"]["email"] == "sessonly@x.com"

    def test_api_key_only_uses_service_identity(self, pg_repo):
        """Bearer-only request resolves the configured api_key_user_id."""
        from core.domain.state import InvestigationState
        from core.domain.user import User, ROLE_USER

        _, repo = pg_repo
        PostgresUserStore(repo.pool).create_user_with_password(
            User(user_id=self.SVC_USER, email="svc@x.internal", role=ROLE_USER),
            hash_password(PASSWORD),
        )
        repo.save(InvestigationState(
            incident_id="inc_svc", status="COMPLETED",
            owner_user_id=self.SVC_USER))
        client = _client(self._app(repo))
        resp = client.get("/investigations/inc_svc",
                          headers={"Authorization": f"Bearer {self.API_KEY}"})
        assert resp.status_code == 200
        # The session user must NOT see the service-owned record.
        sess = self._login_client(repo, "sessonly2@x.com")
        assert sess.get("/investigations/inc_svc").status_code == 404

    def test_no_credentials_anonymous_401(self, pg_repo):
        _, repo = pg_repo
        client = _client(self._app(repo))
        assert client.get("/investigations").status_code == 401

    # -- malformed cookie fail-closed (no API key present) -----------------

    @pytest.mark.parametrize("cookie", [
        "sentinel_session=", "sentinel_session", "sentinel_session=   ",
    ])
    def test_malformed_cookie_alone_fails_closed(self, pg_repo, cookie):
        """Empty/whitespace cookie must not fall back to dev/API-key identity."""
        _, repo = pg_repo
        client = _client(_app(repo))  # dev identity = legacy via conftest
        resp = client.get("/investigations", headers={"Cookie": cookie})
        assert resp.status_code == 401

    # -- public paths ------------------------------------------------------

    def test_public_probes_ignore_ambiguous_credentials(self, pg_repo):
        _, repo = pg_repo
        client = _client(self._app(repo))
        headers = {
            "Cookie": "sentinel_session=forged",
            "Authorization": f"Bearer {self.API_KEY}",
        }
        assert client.get("/health", headers=headers).status_code == 200
        assert client.get("/ready", headers=headers).status_code == 200
