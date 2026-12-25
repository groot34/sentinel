"""Tests for SENTINEL_COOKIE_SAMESITE configuration (cross-origin cookies)."""

import pytest

from api.session_auth import (
    ENV_COOKIE_SAMESITE,
    ENV_COOKIE_SECURE,
    load_session_auth_config,
)


def test_samesite_defaults_to_lax(monkeypatch):
    monkeypatch.delenv(ENV_COOKIE_SAMESITE, raising=False)
    cfg = load_session_auth_config()
    assert cfg.cookie_samesite == "lax"


def test_samesite_none_accepted_with_secure(monkeypatch):
    monkeypatch.setenv(ENV_COOKIE_SAMESITE, "none")
    monkeypatch.setenv(ENV_COOKIE_SECURE, "true")
    cfg = load_session_auth_config()
    assert cfg.cookie_samesite == "none"
    assert cfg.cookie_secure is True


def test_samesite_none_rejected_without_secure(monkeypatch):
    monkeypatch.setenv(ENV_COOKIE_SAMESITE, "none")
    monkeypatch.setenv(ENV_COOKIE_SECURE, "false")
    with pytest.raises(ValueError, match="SENTINEL_COOKIE_SECURE"):
        load_session_auth_config()


def test_samesite_invalid_value_rejected(monkeypatch):
    monkeypatch.setenv(ENV_COOKIE_SAMESITE, "bogus")
    with pytest.raises(ValueError, match=ENV_COOKIE_SAMESITE):
        load_session_auth_config()


def test_explicit_arg_overrides_env(monkeypatch):
    monkeypatch.setenv(ENV_COOKIE_SAMESITE, "strict")
    cfg = load_session_auth_config(cookie_samesite="lax")
    assert cfg.cookie_samesite == "lax"
