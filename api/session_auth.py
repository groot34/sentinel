"""Cookie-session authentication for the Sentinel 2.0 API (Mission 28.1.3.2).

This module owns the browser-session half of the auth layer:

* :class:`SessionAuthConfig` — resolved configuration (trusted origins, cookie
  attributes, registration flag, stores, login rate limiter);
* :class:`SessionAuthMiddleware` — a **pure ASGI** middleware that validates
  the ``sentinel_session`` cookie against :class:`PostgresSessionStore`,
  establishes the trusted ``request.state.user_id`` principal consumed by
  ``api.identity``, enforces the session/API-key coexistence rules, and
  applies Origin-based CSRF checks to cookie-authenticated mutations;
* cookie helpers used by the ``/auth/*`` endpoints.

Coexistence rules (enforced here, before the API-key middleware runs)
------------------------------------------------------------------------
* session cookie only        → session identity (``state.user_id`` set);
* API key only               → existing service identity, unchanged;
* neither                    → anonymous (protected routes 401 downstream);
* cookie + ``Authorization`` → 401 ``ambiguous_credentials`` on every
  non-public path;
* invalid cookie             → ``state.sentinel_session_invalid`` marker;
  ``api.identity`` fails closed — never a fallback to dev/API-key identity.

CSRF policy (documented, deliberate)
------------------------------------
For **unsafe methods** (anything not GET/HEAD/OPTIONS) the request must carry
an ``Origin`` header exactly matching a configured trusted origin when EITHER

* a valid session cookie authenticates the request, OR
* the path is one of the credential endpoints ``/auth/login``,
  ``/auth/register``, ``/auth/logout`` (login-CSRF protection — these run
  before/without an established session).

A **missing** ``Origin`` is rejected with 403: browsers always send ``Origin``
on cross-site POSTs and on same-origin fetch POSTs, so a missing header means
a non-browser client — which must authenticate with the API key instead.
``Referer`` and forwarded host/protocol headers are never consulted. Safe
methods are exempt (they cannot mutate state). API-key-only requests carry no
cookie and are untouched by this check.

Cookie attributes
-----------------
``sentinel_session`` is host-only (no ``Domain``), ``HttpOnly``,
``SameSite=Lax``, ``Path=/``, ``Max-Age`` = session absolute lifetime.
``Secure`` defaults to **true**; it is disabled only by explicit configuration
(``cookie_secure=False`` / ``SENTINEL_COOKIE_SECURE=false``) for local HTTP
development — there is no silent downgrade.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from typing import FrozenSet, Optional

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from api.auth import (
    SESSION_AUTHENTICATED_SCOPE_KEY,
    SESSION_INVALID_SCOPE_KEY,
    SAFE_METHODS,
)
from api.errors import error_json_response
from api.rate_limit import LoginRateLimiter
from core.security.tokens import hash_session_token

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

ENV_ALLOW_REGISTRATION = "SENTINEL_ALLOW_REGISTRATION"
ENV_TRUSTED_ORIGINS = "SENTINEL_TRUSTED_ORIGINS"
ENV_COOKIE_SECURE = "SENTINEL_COOKIE_SECURE"
ENV_COOKIE_SAMESITE = "SENTINEL_COOKIE_SAMESITE"

#: Cookie name. Host-only (no Domain attribute is ever emitted).
SESSION_COOKIE_NAME = "sentinel_session"

#: Browser origins trusted for cookie-authenticated mutations in local
#: development. Production deployments MUST set SENTINEL_TRUSTED_ORIGINS (or
#: the ``trusted_origins`` argument) to their real origin(s).
DEFAULT_TRUSTED_ORIGINS: FrozenSet[str] = frozenset(
    {"http://localhost:5173", "http://127.0.0.1:5173"}
)

#: Absolute cookie lifetime — mirrors PostgresSessionStore's 24 h ceiling.
SESSION_COOKIE_MAX_AGE_SECONDS = 24 * 60 * 60

#: Credential endpoints that always require a trusted Origin on unsafe methods,
#: regardless of whether a session is already established (login CSRF).
CSRF_ALWAYS_PATHS = frozenset({"/auth/login", "/auth/register", "/auth/logout"})

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})

_ORIGIN_RE = re.compile(r"^https?://[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?(:\d{1,5})?$")

_PUBLIC_SAFE_PATHS = frozenset({"/health", "/ready"})


def _env_flag(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    token = str(raw).strip().lower()
    if token in _TRUE_VALUES:
        return True
    if token in _FALSE_VALUES:
        return False
    logger.warning(
        "Unrecognised boolean value for %s; treating it as %s.",
        name,
        "enabled" if default else "disabled",
    )
    return default


def validate_trusted_origins(origins) -> FrozenSet[str]:
    """Validate and normalise a trusted-origin list.

    Each entry must be a bare ``scheme://host[:port]`` origin — no path, no
    wildcard, no credentials. Raises ``ValueError`` on any invalid entry so a
    misconfiguration fails at startup rather than silently widening CSRF
    trust.
    """
    if origins is None:
        return DEFAULT_TRUSTED_ORIGINS
    if isinstance(origins, str):
        items = [o.strip() for o in origins.split(",") if o.strip()]
    else:
        items = [str(o).strip() for o in origins if str(o).strip()]
    if not items:
        return frozenset()
    normalised = set()
    for origin in items:
        candidate = origin.rstrip("/").lower()
        if "*" in candidate or not _ORIGIN_RE.match(candidate):
            raise ValueError(
                f"Invalid trusted origin {origin!r}: expected "
                "scheme://host[:port] with no path or wildcard."
            )
        normalised.add(candidate)
    return frozenset(normalised)


@dataclass(frozen=True)
class SessionAuthConfig:
    """Resolved session-auth configuration shared by middleware and routes."""

    session_store: object = None          # PostgresSessionStore | None
    user_store: object = None             # PostgresUserStore | None
    registration_enabled: bool = False
    trusted_origins: FrozenSet[str] = DEFAULT_TRUSTED_ORIGINS
    cookie_name: str = SESSION_COOKIE_NAME
    cookie_secure: bool = True
    cookie_samesite: str = "lax"
    cookie_max_age: int = SESSION_COOKIE_MAX_AGE_SECONDS
    login_rate_limiter: Optional[LoginRateLimiter] = None


def load_session_auth_config(
    *,
    session_store=None,
    user_store=None,
    allow_registration: Optional[bool] = None,
    trusted_origins=None,
    cookie_secure: Optional[bool] = None,
    cookie_samesite: Optional[str] = None,
    login_rate_limiter: Optional[LoginRateLimiter] = None,
) -> SessionAuthConfig:
    """Resolve session-auth configuration from args or environment."""
    secure = (
        _env_flag(ENV_COOKIE_SECURE, True)
        if cookie_secure is None
        else bool(cookie_secure)
    )
    samesite = (
        (os.getenv(ENV_COOKIE_SAMESITE) or "lax").strip().lower()
        if cookie_samesite is None
        else cookie_samesite.strip().lower()
    )
    if samesite not in ("lax", "strict", "none"):
        raise ValueError(
            f"{ENV_COOKIE_SAMESITE} must be 'lax', 'strict' or 'none', got {samesite!r}."
        )
    if samesite == "none" and not secure:
        # SameSite=None is only honoured by browsers over HTTPS.
        raise ValueError(
            f"{ENV_COOKIE_SAMESITE}=none requires {ENV_COOKIE_SECURE}=true "
            "(Secure cookies). Refusing an insecure cross-site cookie."
        )
    return SessionAuthConfig(
        session_store=session_store,
        user_store=user_store,
        registration_enabled=(
            _env_flag(ENV_ALLOW_REGISTRATION, False)
            if allow_registration is None
            else bool(allow_registration)
        ),
        trusted_origins=(
            validate_trusted_origins(trusted_origins)
            if trusted_origins is not None
            else validate_trusted_origins(os.getenv(ENV_TRUSTED_ORIGINS))
        ),
        cookie_secure=secure,
        cookie_samesite=samesite,
        login_rate_limiter=login_rate_limiter or LoginRateLimiter(),
    )


# ---------------------------------------------------------------------------
# ASGI helpers
# ---------------------------------------------------------------------------


def _header_values(scope: Scope, name: bytes):
    for hname, value in scope.get("headers", []) or []:
        if hname == name:
            yield value


def _extract_session_cookie(scope: Scope, cookie_name: str):
    """Return ``(present, tokens)`` for the session cookie.

    ``present`` is True whenever a cookie pair named ``cookie_name`` appears —
    even with an empty or malformed value — so a presented-but-invalid cookie
    is always distinguishable from no cookie at all. ``tokens`` is the list of
    *all* stripped values for that name across every Cookie header: more than
    one entry means the client sent duplicate session cookies, which the
    middleware rejects as ambiguous rather than silently picking one.
    """
    tokens = []
    for raw in _header_values(scope, b"cookie"):
        try:
            text = raw.decode("latin-1")
        except (UnicodeDecodeError, AttributeError):
            continue
        for part in text.split(";"):
            name, sep, value = part.partition("=")
            if name.strip() == cookie_name:
                tokens.append(value.strip() if sep else "")
    return bool(tokens), tokens


def _has_authorization_header(scope: Scope) -> bool:
    return any(True for _ in _header_values(scope, b"authorization"))


def _origin_allowed(scope: Scope, trusted: FrozenSet[str]) -> bool:
    """True when the request Origin exactly matches a trusted origin."""
    origins = list(_header_values(scope, b"origin"))
    if len(origins) != 1:
        return False
    try:
        origin = origins[0].decode("latin-1").strip().rstrip("/").lower()
    except (UnicodeDecodeError, AttributeError):
        return False
    return origin in trusted


def _is_public_safe(scope: Scope) -> bool:
    if scope.get("type") != "http":
        return False
    method = str(scope.get("method") or "GET").upper()
    return method in SAFE_METHODS and scope.get("path", "").rstrip("/") in _PUBLIC_SAFE_PATHS


async def _reject(scope: Scope, receive: Receive, send: Send, status: int, code: str, detail: str) -> None:
    response = error_json_response(status, code, detail)
    await response(scope, receive, send)


# ---------------------------------------------------------------------------
# Middleware
# ---------------------------------------------------------------------------


class SessionAuthMiddleware:
    """Pure-ASGI session-cookie authenticator and CSRF enforcer.

    Must be registered BEFORE ``ApiKeyAuthMiddleware`` in the Starlette
    middleware list so it is the outermost layer: it resolves the session
    principal first, marks authenticated requests so the API-key guard steps
    aside, and rejects ambiguous or CSRF-invalid requests before any
    credential logic runs.
    """

    def __init__(self, app: ASGIApp, config: SessionAuthConfig) -> None:
        self.app = app
        self.config = config

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Public probes stay reachable regardless of credentials presented.
        if _is_public_safe(scope):
            await self.app(scope, receive, send)
            return

        state = scope.setdefault("state", {})
        cookie_present, cookie_tokens = _extract_session_cookie(
            scope, self.config.cookie_name
        )
        has_authorization = _has_authorization_header(scope)

        # Ambiguity: a browser cookie and an API credential must never be
        # combined — the request cannot be attributed to a single principal.
        # Presence of the cookie *name* is what counts: an empty or malformed
        # cookie value is an invalid credential, not an absent one.
        if cookie_present and has_authorization:
            await _reject(
                scope, receive, send, 401, "ambiguous_credentials",
                "Session cookie and API credentials cannot be combined.",
            )
            return

        # Duplicate session cookies are ambiguous too: which value is
        # authoritative is client-controlled, so the request is rejected
        # outright rather than silently picking the first match. No identity
        # is established and no value is inspected or echoed.
        if len(cookie_tokens) > 1:
            await _reject(
                scope, receive, send, 401, "ambiguous_credentials",
                "Duplicate session cookies are not allowed.",
            )
            return

        # Credential endpoints require a trusted Origin on unsafe methods even
        # before a session exists (login CSRF). This check must run before the
        # no-cookie early return — login/register requests carry no session
        # cookie by definition.
        method = str(scope.get("method") or "GET").upper()
        path = scope.get("path", "").rstrip("/")
        if method not in SAFE_METHODS and path in CSRF_ALWAYS_PATHS:
            if not _origin_allowed(scope, self.config.trusted_origins):
                await _reject(
                    scope, receive, send, 403, "csrf_rejected",
                    "Origin is missing or not trusted for this request.",
                )
                return

        if not cookie_present:
            await self.app(scope, receive, send)
            return

        result = await self._validate(cookie_tokens[0])
        if result is None:
            state[SESSION_INVALID_SCOPE_KEY] = True
            await self.app(scope, receive, send)
            return
        info, digest = result

        # Valid session: establish the trusted principal consumed by
        # api.identity.resolve_user_id (request.state.user_id). session_id is
        # the token *digest* — the raw token is never stored in state.
        state[SESSION_AUTHENTICATED_SCOPE_KEY] = True
        state["user_id"] = info.user_id
        state["session_expires_at"] = info.expires_at
        state["session_id"] = digest

        # Cookie-authenticated mutations additionally require a trusted Origin.
        if method not in SAFE_METHODS and not _origin_allowed(scope, self.config.trusted_origins):
            await _reject(
                scope, receive, send, 403, "csrf_rejected",
                "Origin is missing or not trusted for this request.",
            )
            return

        await self.app(scope, receive, send)

    async def _validate(self, token: str):
        """Validate the raw cookie token; returns ``(SessionInfo, digest)`` or None."""
        store = self.config.session_store
        if store is None or not token:
            return None
        try:
            digest = hash_session_token(token)
        except (ValueError, TypeError):
            return None
        try:
            info = await asyncio.to_thread(store.validate_session, digest)
        except Exception as exc:  # noqa: BLE001 - fail closed on store errors
            logger.warning("Session validation failed: %s", type(exc).__name__)
            return None
        if info is None:
            return None
        return info, digest


# ---------------------------------------------------------------------------
# Cookie helpers (used by /auth/* endpoints)
# ---------------------------------------------------------------------------


def set_session_cookie(response, token: str, config: SessionAuthConfig) -> None:
    """Attach the session cookie to *response*.

    Host-only (no Domain), HttpOnly, Path=/, Max-Age = absolute
    session lifetime. ``Secure`` follows ``config.cookie_secure`` — true by
    default, disabled only by explicit development configuration.
    ``SameSite`` follows ``config.cookie_samesite`` — ``lax`` for
    same-origin deployments, ``none`` (requires Secure) only for
    credentialed cross-origin frontends.
    """
    response.set_cookie(
        key=config.cookie_name,
        value=token,
        max_age=config.cookie_max_age,
        path="/",
        httponly=True,
        samesite=config.cookie_samesite,
        secure=config.cookie_secure,
    )


def clear_session_cookie(response, config: SessionAuthConfig) -> None:
    """Expire the session cookie on *response* (logout)."""
    response.delete_cookie(
        key=config.cookie_name,
        path="/",
        httponly=True,
        samesite=config.cookie_samesite,
        secure=config.cookie_secure,
    )


__all__ = [
    "clear_session_cookie",
    "CSRF_ALWAYS_PATHS",
    "DEFAULT_TRUSTED_ORIGINS",
    "ENV_ALLOW_REGISTRATION",
    "ENV_COOKIE_SECURE",
    "ENV_TRUSTED_ORIGINS",
    "load_session_auth_config",
    "SESSION_COOKIE_MAX_AGE_SECONDS",
    "SESSION_COOKIE_NAME",
    "SessionAuthConfig",
    "SessionAuthMiddleware",
    "set_session_cookie",
    "validate_trusted_origins",
]
