"""Identity resolution and ownership authorisation for the Sentinel API.

Mission 28.1.2 introduces the backend authorisation boundary that later
cookie/OIDC authentication (Mission 28.1.3+) will plug into. This module is
the *single* place that decides which Sentinel user a request acts as; route
handlers must never derive an owner from request bodies, headers, query
parameters or path parameters.

Identity resolution order
-------------------------
1. ``request.state.user_id`` / ``request.state.user`` — set by an upstream
   authentication layer (future session middleware). A ``User`` object or a
   plain string is accepted; the value is validated as a safe ``user_id``.
2. API-key mode (``auth_config.enabled``): the static key proves *a* trusted
   caller but not *which* person. Every key-holder maps to the configured
   service identity ``SENTINEL_API_KEY_USER_ID`` (falling back to the default
   user). This preserves the existing single-tenant deployment semantics —
   it does **not** pretend the key identifies an individual user.
3. Development mode (auth disabled): the configured default user
   ``SENTINEL_DEFAULT_USER_ID``, or ``"local"`` when unset.

Legacy identity
---------------
``legacy`` owns every record that predates ownership. It is never assigned
implicitly: a deployment opts in explicitly by configuring
``SENTINEL_DEFAULT_USER_ID=legacy`` or ``SENTINEL_API_KEY_USER_ID=legacy``.
That configuration *is* the trusted legacy/system mapping — there is no
request-level way to become ``legacy``.

Ownership helpers
-----------------
``current_user_id`` resolves (and caches) the caller's ``user_id``;
``owned_investigation`` / ``owned_connection`` load a resource only when the
caller owns it, returning the same 404 used for missing resources so
existence is never leaked. ``provision_user`` guarantees the PostgreSQL
``users`` row exists before an owned record is persisted (the foreign keys
added by migration 007 require it); it is a no-op on backends without a user
registry and always provisions the safe ``user`` role — never ``admin`` or
``legacy``.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional, Tuple

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from api.auth import AUTHENTICATED_SCOPE_KEY, SESSION_INVALID_SCOPE_KEY
from api.errors import error_json_response
from core.domain.state import InvestigationState
from core.domain.user import (
    LEGACY_USER_ID,
    ROLE_USER,
    User,
    effective_owner_user_id,
    validate_user_id,
)
from core.integrations.repository_store import GitHubConnection, IntegrationStoreError
from core.persistence import PersistenceError, PersistenceRepository

logger = logging.getLogger(__name__)

#: Environment/config names for identity resolution.
ENV_DEFAULT_USER_ID = "SENTINEL_DEFAULT_USER_ID"
ENV_API_KEY_USER_ID = "SENTINEL_API_KEY_USER_ID"

#: Fallback development identity when nothing is configured. Deliberately NOT
#: ``legacy``: pre-authentication data stays invisible unless an operator
#: explicitly opts in via SENTINEL_DEFAULT_USER_ID / SENTINEL_API_KEY_USER_ID.
DEFAULT_DEV_USER_ID = "local"

_CACHE_ATTR = "_sentinel_user_id"


def _validated_or_none(value: Any) -> Optional[str]:
    """Return a validated user_id for *value*, or None when unusable."""
    if value is None:
        return None
    if hasattr(value, "user_id"):
        value = getattr(value, "user_id")
    if not isinstance(value, str):
        return None
    try:
        return validate_user_id(value)
    except ValueError:
        return None


def _configured_user_id(request: Request, attr: str, env_var: str) -> Optional[str]:
    """Resolve a configured identity: app.state override, then environment.

    Returns ``None`` only when nothing is configured. An explicitly configured
    but malformed value fails closed with HTTP 503 — silently degrading a
    typo'd identity to a weaker fallback would let a broken deployment
    masquerade as a different (possibly privileged) caller.
    """
    value = getattr(request.app.state, attr, None)
    if value is None:
        value = os.getenv(env_var)
    if value is None:
        return None
    try:
        return validate_user_id(value)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=503,
            detail="Server identity configuration is invalid.",
        )


def resolve_user_id(request: Request) -> str:
    """Resolve the Sentinel ``user_id`` this request acts as.

    Raises:
        HTTPException: 401 when no trustworthy identity can be established;
            503 when an explicitly configured identity is malformed.
    """
    # 1. Upstream principal (future session/OIDC middleware). A principal
    # that is present but not a valid user_id fails closed: silently
    # downgrading a malformed identity to the service account would let a
    # broken auth layer masquerade as a trusted caller.
    principal = getattr(request.state, "user_id", None)
    if principal is None:
        principal = getattr(request.state, "user", None)
    if principal is not None:
        resolved = _validated_or_none(principal)
        if resolved is None:
            raise HTTPException(
                status_code=401, detail="Missing or invalid API credentials."
            )
        return resolved

    # A session cookie was presented but failed validation (Mission 28.1.3.2).
    # Fail closed: an invalid credential must never degrade to the development
    # or API-key service identity.
    if getattr(request.state, SESSION_INVALID_SCOPE_KEY, None) is True:
        raise HTTPException(
            status_code=401, detail="Missing or invalid API credentials."
        )

    # 2/3. Configured deployment identity. The API key authenticates the
    # caller as a trusted client; SENTINEL_API_KEY_USER_ID names the service
    # account it maps to. Development mode uses SENTINEL_DEFAULT_USER_ID.
    auth_config = getattr(request.app.state, "auth_config", None)
    auth_enabled = bool(getattr(auth_config, "enabled", False))

    if auth_enabled:
        # The service identity may only be claimed when the auth middleware
        # actually validated credentials for THIS request. Anonymous
        # safe-method requests permitted by ``protect_reads=False`` carry no
        # signal and must fail closed — they are not key-holders.
        if getattr(request.state, AUTHENTICATED_SCOPE_KEY, None) is not True:
            raise HTTPException(
                status_code=401, detail="Missing or invalid API credentials."
            )
        resolved = _configured_user_id(request, "api_key_user_id", ENV_API_KEY_USER_ID)
        if resolved is None:
            resolved = _configured_user_id(request, "default_user_id", ENV_DEFAULT_USER_ID)
    else:
        resolved = _configured_user_id(request, "default_user_id", ENV_DEFAULT_USER_ID)

    if resolved is None:
        resolved = DEFAULT_DEV_USER_ID
    return resolved


def current_user_id(request: Request) -> Tuple[Optional[str], Optional[JSONResponse]]:
    """Return ``(user_id, None)`` or ``(None, 401 response)`` for the request.

    The resolved identity is cached on ``request.state`` so repeated checks
    within one request are consistent and cheap.
    """
    cached = getattr(request.state, _CACHE_ATTR, None)
    if cached is not None:
        return cached, None
    try:
        user_id = resolve_user_id(request)
    except HTTPException as he:
        if he.status_code == 503:
            logger.error("Invalid server identity configuration; refusing request.")
            return None, error_json_response(
                503, "identity_misconfigured", "Server identity configuration is invalid."
            )
        return None, error_json_response(
            401, "unauthorized", "Missing or invalid API credentials."
        )
    except Exception:
        logger.warning("Identity resolution failed; refusing request.")
        return None, error_json_response(
            401, "unauthorized", "Missing or invalid API credentials."
        )
    setattr(request.state, _CACHE_ATTR, user_id)
    return user_id, None


def owner_matches(record_owner_user_id: Optional[str], user_id: str) -> bool:
    """True when *record_owner_user_id* is effectively owned by *user_id*.

    Absent owners count as ``legacy``-owned, matching the persistence-layer
    rule. The comparison is exact: ``legacy`` data is visible only to the
    ``legacy`` identity, which is reachable solely through explicit server
    configuration.
    """
    return effective_owner_user_id(record_owner_user_id) == user_id


def owned_investigation(
    request: Request,
    repository: Optional[PersistenceRepository],
    safe_id: str,
) -> Tuple[Optional[InvestigationState], Optional[str], Optional[JSONResponse]]:
    """Load an investigation only when the caller owns it.

    Returns ``(state, user_id, None)`` on success. A missing investigation and
    one owned by somebody else produce the *same* 404 response so existence is
    never leaked. ``(None, None, response)`` on identity failure.
    """
    user_id, error = current_user_id(request)
    if error is not None:
        return None, None, error
    if repository is None:
        return None, user_id, error_json_response(
            503, "persistence_unavailable", "Persistence repository is not configured."
        )
    state = repository.load(safe_id)
    if state is None or not owner_matches(state.owner_user_id, user_id):  # type: ignore[arg-type]
        return None, user_id, error_json_response(
            404, "investigation_not_found", f"Investigation '{safe_id}' not found."
        )
    return state, user_id, None


def owned_connection(
    request: Request,
    connection_id: str,
) -> Tuple[Optional[GitHubConnection], Optional[str], Optional[JSONResponse]]:
    """Load a GitHub connection only when the caller owns it.

    ``store.get`` applies the owner filter at the persistence layer; a
    foreign-owned connection is indistinguishable from a missing one (404).
    """
    from api.routes import _integration_store, _integration_unavailable_response

    user_id, error = current_user_id(request)
    if error is not None:
        return None, None, error
    store = _integration_store(request)
    if store is None:
        return None, user_id, _integration_unavailable_response()
    try:
        connection = store.get(connection_id, owner_user_id=user_id)
    except IntegrationStoreError as exc:
        return None, user_id, error_json_response(
            503, "integration_store_unavailable", str(exc)
        )
    if connection is None:
        return None, user_id, error_json_response(
            404,
            "connection_not_found",
            f"GitHub connection '{connection_id}' not found.",
        )
    return connection, user_id, None


def provision_user(request: Request, user_id: str) -> Optional[JSONResponse]:
    """Ensure the PostgreSQL ``users`` row for *user_id* exists.

    Required before persisting owned records on PostgreSQL: migration 007's
    foreign keys reject an ``owner_user_id`` with no matching user. The row is
    always created with the safe ``user`` role — provisioning can never mint
    ``admin`` or ``legacy`` identities. Returns an error response on failure,
    ``None`` on success. No-op for backends without a user registry.
    """
    repository = getattr(request.app.state, "repository", None)
    pool = getattr(repository, "pool", None)
    if pool is None:
        # The integration store may be PostgreSQL-backed even when the
        # investigation repository is not (and vice versa).
        integration_store = getattr(request.app.state, "integration_store", None)
        pool = getattr(integration_store, "pool", None)
    if pool is None:
        return None  # filesystem / in-memory backends have no user registry

    from core.persistence.users import DuplicateUserError, PostgresUserStore, UserStoreError

    try:
        store = PostgresUserStore(pool)
        if store.get_user(user_id) is not None:
            return None
        store.create_user(User(user_id=user_id, role=ROLE_USER))
    except DuplicateUserError:
        return None  # concurrent provision won the race; row now exists
    except (UserStoreError, PersistenceError) as exc:
        logger.error("User provisioning failed for '%s': %s", user_id, exc)
        return error_json_response(
            503, "persistence_unavailable", "Failed to provision user identity."
        )
    except Exception as exc:  # noqa: BLE001 - fail closed on unexpected errors
        logger.error("Unexpected user provisioning failure: %s", exc)
        return error_json_response(
            503, "persistence_unavailable", "Failed to provision user identity."
        )
    return None


__all__ = [
    "DEFAULT_DEV_USER_ID",
    "ENV_API_KEY_USER_ID",
    "ENV_DEFAULT_USER_ID",
    "LEGACY_USER_ID",
    "current_user_id",
    "owner_matches",
    "owned_connection",
    "owned_investigation",
    "provision_user",
    "resolve_user_id",
]
