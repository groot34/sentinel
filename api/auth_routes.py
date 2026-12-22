"""Authentication endpoints for Sentinel 2.0 (Mission 28.1.3.2).

Implements ``POST /auth/register``, ``POST /auth/login``, ``POST /auth/logout``
and ``GET /auth/me`` on top of the Phase-A primitives:

* ``core.security.passwords`` — Argon2id hashing/verification;
* ``core.persistence.users.PostgresUserStore`` — credential persistence;
* ``core.persistence.sessions.PostgresSessionStore`` — opaque sessions;
* ``api.session_auth`` — cookie attributes, CSRF and coexistence rules.

Security posture
----------------
* Registration is disabled unless explicitly configured
  (``SENTINEL_ALLOW_REGISTRATION`` / ``allow_registration=True``).
* New accounts always get role ``user`` and a server-generated opaque
  ``user_id``; clients can never supply either (``extra="forbid"`` models).
* Login returns an identical 401 for unknown email, wrong password and
  disabled accounts, and runs a dummy Argon2 verification for unknown
  accounts to reduce timing signal.
* Only safe user fields are ever serialised — ``password_hash``, token
  material and session internals never leave this layer.
* Login attempts are rate-limited per client IP and per normalised account.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime, timezone
from typing import Optional

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from api.auth import SESSION_AUTHENTICATED_SCOPE_KEY
from api.errors import error_json_response, sanitize_validation_error
from api.models import (
    AuthMeResponse,
    AuthUserResponse,
    LoginRequest,
    RegisterRequest,
)
from api.session_auth import (
    SessionAuthConfig,
    _extract_session_cookie,
    clear_session_cookie,
    set_session_cookie,
)
from core.domain.user import ROLE_USER, User
from core.security.passwords import (
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    verify_password,
)
from core.security.tokens import hash_session_token

logger = logging.getLogger(__name__)

#: Dummy credential used to equalise login timing for unknown accounts.
_DUMMY_PASSWORD = "sentinel-dummy-password-for-timing-equalisation"
_dummy_hash: Optional[str] = None


def _dummy_password_hash() -> str:
    """Lazily compute (once) an Argon2id hash for the timing-equalisation path."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(_DUMMY_PASSWORD)
    return _dummy_hash


def _new_user_id() -> str:
    """Generate an opaque random Sentinel user_id (never derived from email)."""
    return f"u_{secrets.token_hex(16)}"


def _session_config(request: Request) -> SessionAuthConfig:
    return getattr(request.app.state, "session_auth", None) or SessionAuthConfig()


def _auth_unavailable() -> JSONResponse:
    return error_json_response(
        503, "auth_unavailable", "Authentication is not configured on this deployment."
    )


async def _parse_body(request: Request, model):
    """Parse + validate a JSON body; returns (model_instance, error_response)."""
    try:
        body = await request.json()
    except Exception:
        return None, error_json_response(400, "invalid_json", "Malformed JSON request body.")
    if not isinstance(body, dict):
        return None, error_json_response(400, "invalid_json", "Request body must be a JSON object.")
    try:
        return model.model_validate(body), None
    except Exception as exc:
        return None, error_json_response(400, "invalid_request", sanitize_validation_error(exc))


def _safe_user_payload(user) -> dict:
    """Project a User onto safe public fields only."""
    return AuthUserResponse(
        user_id=user.user_id,
        email=user.email,
        display_name=user.display_name,
        role=user.role,
    ).model_dump(mode="json")


def _client_ip(request: Request) -> str:
    """Client IP for rate limiting — never trusts forwarded headers."""
    if request.client is not None and request.client.host:
        return request.client.host
    return "unknown"


async def _issue_session(request: Request, config: SessionAuthConfig, user_id: str):
    """Create a session and return (raw_token, SessionInfo); None on failure."""
    store = config.session_store
    if store is None:
        return None, None
    try:
        return await asyncio.to_thread(
            store.create_session,
            user_id,
            ip_address=_client_ip(request),
            user_agent=(request.headers.get("user-agent") or "")[:512] or None,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Session creation failed: %s", type(exc).__name__)
        return None, None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


async def register(request: Request) -> Response:
    """POST /auth/register — create a password-backed account + session."""
    config = _session_config(request)
    if not config.registration_enabled:
        return error_json_response(
            403, "registration_disabled", "Public registration is not enabled."
        )
    if config.user_store is None or config.session_store is None:
        return _auth_unavailable()

    req, err = await _parse_body(request, RegisterRequest)
    if err is not None:
        return err

    try:
        password_hash = hash_password(req.password)
    except PasswordPolicyError as exc:
        return error_json_response(400, "invalid_password", str(exc))

    user = User(
        user_id=_new_user_id(),
        email=req.email,
        display_name=req.display_name,
        role=ROLE_USER,
    )
    try:
        await asyncio.to_thread(
            config.user_store.create_user_with_password, user, password_hash
        )
    except Exception as exc:  # noqa: BLE001
        from core.persistence.users import DuplicateUserError

        if isinstance(exc, DuplicateUserError):
            return error_json_response(
                409, "email_taken", "An account with this email already exists."
            )
        logger.error("Registration failed: %s", type(exc).__name__)
        return error_json_response(
            503, "auth_unavailable", "Failed to create the account."
        )

    token, _info = await _issue_session(request, config, user.user_id)
    if token is None:
        return error_json_response(
            503, "auth_unavailable", "Failed to create the session."
        )

    response = JSONResponse(
        status_code=201,
        content={"user": _safe_user_payload(user)},
    )
    set_session_cookie(response, token, config)
    return response


async def login(request: Request) -> Response:
    """POST /auth/login — verify credentials and issue a session cookie."""
    config = _session_config(request)
    if config.user_store is None or config.session_store is None:
        return _auth_unavailable()

    req, err = await _parse_body(request, LoginRequest)
    if err is not None:
        return err

    limiter = config.login_rate_limiter
    if limiter is not None and not limiter.allow(_client_ip(request), req.email):
        return error_json_response(
            429, "rate_limited", "Too many login attempts. Try again later."
        )

    invalid = error_json_response(
        401, "invalid_credentials", "Invalid email or password."
    )

    try:
        record = await asyncio.to_thread(config.user_store.get_user_by_email, req.email)
    except Exception as exc:  # noqa: BLE001
        logger.error("Login lookup failed: %s", type(exc).__name__)
        return error_json_response(
            503, "auth_unavailable", "Authentication is temporarily unavailable."
        )

    password_hash = record.password_hash if record is not None else None
    if password_hash:
        password_ok = verify_password(password_hash, req.password)
        # Opportunistic rehash on successful login when parameters have moved.
        if password_ok and needs_rehash(password_hash):
            try:
                new_hash = hash_password(req.password)
                await asyncio.to_thread(
                    config.user_store.update_password_hash,
                    record.user.user_id,
                    new_hash,
                )
            except Exception:  # noqa: BLE001 - rehash is best-effort
                pass
    else:
        # Unknown account or password-less user: run the same Argon2 path so
        # response timing does not reveal whether the email exists.
        verify_password(_dummy_password_hash(), req.password)
        password_ok = False

    user = record.user if record is not None else None
    if (
        user is None
        or user.is_disabled
        or password_hash is None
        or not password_ok
    ):
        return invalid

    token, _info = await _issue_session(request, config, user.user_id)
    if token is None:
        return error_json_response(
            503, "auth_unavailable", "Failed to create the session."
        )

    response = JSONResponse(
        status_code=200,
        content={"user": _safe_user_payload(user)},
    )
    set_session_cookie(response, token, config)
    return response


async def logout(request: Request) -> Response:
    """POST /auth/logout — revoke the current session and clear the cookie.

    Idempotent: an absent, expired or already-revoked session still yields
    204 with the cookie cleared. CSRF policy is enforced upstream by
    ``SessionAuthMiddleware`` for this path.
    """
    config = _session_config(request)
    cookie_present, cookie_tokens = _extract_session_cookie(
        request.scope, config.cookie_name
    )
    if (
        cookie_present
        and len(cookie_tokens) == 1
        and cookie_tokens[0]
        and config.session_store is not None
    ):
        try:
            digest = hash_session_token(cookie_tokens[0])
            await asyncio.to_thread(config.session_store.revoke_session, digest)
        except Exception:  # noqa: BLE001 - logout must never fail on store errors
            pass
    response = Response(status_code=204)
    clear_session_cookie(response, config)
    return response


async def me(request: Request) -> Response:
    """GET /auth/me — current session's safe profile + session expiry."""
    config = _session_config(request)
    if getattr(request.state, SESSION_AUTHENTICATED_SCOPE_KEY, None) is not True:
        return error_json_response(
            401, "unauthorized", "Missing or invalid API credentials."
        )
    if config.user_store is None:
        return _auth_unavailable()

    user_id = getattr(request.state, "user_id", None)
    try:
        user = await asyncio.to_thread(config.user_store.get_user, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("Profile lookup failed: %s", type(exc).__name__)
        return _auth_unavailable()
    if user is None or user.is_disabled:
        return error_json_response(
            401, "unauthorized", "Missing or invalid API credentials."
        )

    expires_at = getattr(request.state, "session_expires_at", None)
    expires_iso = (
        expires_at.isoformat()
        if isinstance(expires_at, datetime)
        else datetime.now(timezone.utc).isoformat()
    )
    payload = AuthMeResponse(
        user=AuthUserResponse(
            user_id=user.user_id,
            email=user.email,
            display_name=user.display_name,
            role=user.role,
        ),
        session={"expires_at": expires_iso},
    )
    return JSONResponse(status_code=200, content=payload.model_dump(mode="json"))
