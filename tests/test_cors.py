"""Tests for opt-in credentialed CORS (SENTINEL_CORS_ORIGINS / cors_origins).

Split-origin deployments (e.g. Vercel frontend -> Render API) need exact-origin
CORS with credentials. The middleware must stay fully disabled by default and
must never emit a wildcard origin.
"""

from pathlib import Path

from starlette.testclient import TestClient

from api.app import create_app
from core.persistence.filesystem import FilesystemRepository

ALLOWED = "https://sentinel-frontend.vercel.app"
DISALLOWED = "https://evil.example.com"


def _repo(tmp_path: Path):
    return FilesystemRepository(tmp_path / "persistence")


def _client(tmp_path: Path, cors_origins=None):
    return TestClient(
        create_app(repository=_repo(tmp_path), cors_origins=cors_origins)
    )


def test_cors_disabled_by_default(tmp_path):
    client = _client(tmp_path)
    r = client.get("/health", headers={"Origin": ALLOWED})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_preflight_allowed_origin(tmp_path):
    client = _client(tmp_path, cors_origins=[ALLOWED])
    r = client.options(
        "/auth/login",
        headers={
            "Origin": ALLOWED,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type, prefer",
        },
    )
    assert r.status_code == 204
    assert r.headers["access-control-allow-origin"] == ALLOWED
    assert r.headers["access-control-allow-credentials"] == "true"
    allowed = r.headers["access-control-allow-headers"]
    assert "content-type" in allowed
    # `Prefer: respond-async` is sent by the frontend on POST /investigations;
    # omitting it makes browsers block the request at preflight.
    assert "prefer" in allowed


def test_preflight_disallowed_origin_gets_no_cors(tmp_path):
    client = _client(tmp_path, cors_origins=[ALLOWED])
    r = client.options(
        "/auth/login",
        headers={
            "Origin": DISALLOWED,
            "Access-Control-Request-Method": "POST",
        },
    )
    # Passes through to routing — no CORS headers are added.
    assert "access-control-allow-origin" not in r.headers


def test_response_carries_cors_headers_for_allowed_origin(tmp_path):
    client = _client(tmp_path, cors_origins=[ALLOWED])
    r = client.get("/health", headers={"Origin": ALLOWED})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == ALLOWED
    assert r.headers["access-control-allow-credentials"] == "true"
    assert "origin" in r.headers.get("vary", "").lower()


def test_no_cors_headers_for_disallowed_origin(tmp_path):
    client = _client(tmp_path, cors_origins=[ALLOWED])
    r = client.get("/health", headers={"Origin": DISALLOWED})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


def test_never_emits_wildcard(tmp_path):
    client = _client(tmp_path, cors_origins=[ALLOWED, "https://other.example.com"])
    for origin in (ALLOWED, "https://other.example.com"):
        r = client.get("/health", headers={"Origin": origin})
        assert r.headers["access-control-allow-origin"] == origin
        assert r.headers["access-control-allow-origin"] != "*"


def test_cors_origins_accepts_comma_separated_string(tmp_path):
    client = _client(tmp_path, cors_origins=f" {ALLOWED} , https://b.example.com ")
    r = client.get("/health", headers={"Origin": "https://b.example.com"})
    assert r.headers["access-control-allow-origin"] == "https://b.example.com"
    r = client.get("/health", headers={"Origin": "https://b.example.com/"})
    # Trailing-slash origin does not match the normalised allowlist entry.
    assert "access-control-allow-origin" not in r.headers
