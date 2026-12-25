"""Tests for optional SPA static serving (SENTINEL_WEB_ROOT / web_root)."""

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from api.app import create_app
from core.persistence.filesystem import FilesystemRepository


def _repo(tmp_path: Path):
    return FilesystemRepository(tmp_path / "persistence")


def _web_dir(tmp_path: Path) -> Path:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<!doctype html><title>Sentinel</title>", encoding="utf-8")
    assets = web / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log('spa');", encoding="utf-8")
    return web


def test_web_root_serves_index_and_assets(tmp_path):
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    r = client.get("/")
    assert r.status_code == 200
    assert "Sentinel" in r.text
    r = client.get("/assets/app.js")
    assert r.status_code == 200
    assert "spa" in r.text


def test_web_root_spa_fallback_for_client_routes(tmp_path):
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    # Unknown non-API path -> index.html (client-side router takes over).
    r = client.get("/investigations/abc-123")
    # Wait: /investigations IS an API prefix -> 404 JSON, not SPA shell.
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    # A genuine SPA route (not an API namespace) gets the shell.
    r = client.get("/dashboard")
    assert r.status_code == 200
    assert "Sentinel" in r.text


def test_web_root_browser_navigation_gets_spa_not_api_json(tmp_path):
    """Browser refresh/deep-link on SPA routes that collide with API GET
    routes must return the SPA shell, not raw JSON."""
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    html = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    for path in (
        "/",
        "/login",
        "/register",
        "/investigations",
        "/new",
        "/connections",
        "/investigations/some-id-123",
        "/knowledge",
    ):
        r = client.get(path, headers=html)
        assert r.status_code == 200, path
        assert "text/html" in r.headers["content-type"], path
        assert "Sentinel" in r.text, path
        # Same URL serves JSON for API Accept — caches must not confuse them.
        assert "accept" in r.headers.get("vary", "").lower(), path
        assert r.headers.get("cache-control") == "no-cache", path


def test_web_root_api_clients_still_get_json(tmp_path):
    """Non-browser Accept headers must reach the API unchanged."""
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    # API-style accept -> JSON response (401 unauthenticated is fine; the
    # point is it is NOT the SPA shell).
    r = client.get("/investigations", headers={"Accept": "application/json"})
    assert "text/html" not in r.headers.get("content-type", "")
    # SSE endpoint must never be rewritten to HTML.
    r = client.get(
        "/investigations/x/events",
        headers={"Accept": "text/event-stream"},
    )
    assert "text/html" not in r.headers.get("content-type", "")
    # Deep API paths under SPA prefixes stay API even for browsers.
    r = client.get("/investigations/x/result", headers={"Accept": "text/html"})
    assert "text/html" not in r.headers.get("content-type", "")


def test_web_root_missing_asset_returns_404_not_spa_shell(tmp_path):
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    # A miss on a path with a file extension must not return index.html —
    # browsers would parse HTML as JS/CSS and real 404s would be masked.
    r = client.get("/assets/missing.js")
    assert r.status_code == 404
    assert "text/html" not in r.headers.get("content-type", "")
    # Extensionless unknown paths still get the SPA shell for client routing.
    r = client.get("/some/client/route")
    assert r.status_code == 200
    assert "Sentinel" in r.text


def test_web_root_never_shadows_api_routes(tmp_path):
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    # /health is a real API route and must keep working.
    r = client.get("/health")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")


def test_web_root_api_prefix_get_returns_json_404(tmp_path):
    web = _web_dir(tmp_path)
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    for path in ("/auth/login", "/investigations", "/knowledge/sources"):
        r = client.get(path)
        # /investigations GET is a real route; the others are unknown API
        # paths or degrade to 503 without a knowledge store — never HTML.
        assert r.status_code in (200, 404, 503)
        assert "text/html" not in r.headers.get("content-type", "")


def test_web_root_rejects_traversal(tmp_path):
    web = _web_dir(tmp_path)
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    client = TestClient(create_app(repository=_repo(tmp_path), web_root=web))
    r = client.get("/../secret.txt")
    # httpx normalises; the SPA fallback serves index.html, never the file.
    assert "top-secret" not in r.text


def test_web_root_missing_index_fails_startup(tmp_path):
    web = tmp_path / "empty"
    web.mkdir()
    with pytest.raises(ValueError, match="index.html"):
        create_app(repository=_repo(tmp_path), web_root=web)


def test_web_root_missing_dir_fails_startup(tmp_path):
    with pytest.raises(ValueError, match="SENTINEL_WEB_ROOT"):
        create_app(repository=_repo(tmp_path), web_root=tmp_path / "does-not-exist")


def test_no_web_root_preserves_api_only_behaviour(tmp_path):
    client = TestClient(create_app(repository=_repo(tmp_path)))
    r = client.get("/dashboard")
    assert r.status_code == 404


def test_web_root_via_environment(tmp_path, monkeypatch):
    web = _web_dir(tmp_path)
    monkeypatch.setenv("SENTINEL_WEB_ROOT", str(web))
    client = TestClient(create_app(repository=_repo(tmp_path)))
    r = client.get("/")
    assert r.status_code == 200
    assert "Sentinel" in r.text
