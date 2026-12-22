"""User identity model for Sentinel 2.0 (Mission 28.1.1).

Defines the minimal persistent identity that owns investigations and GitHub
repository connections. This module is data-only: it performs **no**
authentication, session handling, or authorisation. Later missions map an
authenticated principal onto a :class:`User` row; until then the only seeded
identity is the stable legacy owner.

Design rules
------------
* ``user_id`` is Sentinel's own stable identifier. External identity-provider
  identifiers (OIDC ``iss``/``sub`` pairs, usernames, emails) live in the
  ``issuer``/``subject``/``email`` fields and are never used as ``user_id``.
* ``role`` is restricted to the audited set below. It is assigned server-side
  only; no request model may supply it.
* No passwords, API tokens, session secrets or GitHub credentials are ever
  part of this model.
* The legacy identity (:data:`LEGACY_USER_ID`) owns every record that existed
  before ownership was introduced. It is deliberately *not* an admin and not
  an ordinary interactive user: later authentication grants access to
  legacy-owned data through an explicit, audited mapping (for example a
  configured bootstrap admin or a one-time claim flow), never by treating
  ``legacy`` as a login-capable account.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Optional

from pydantic import Field, field_validator

from core.domain.models import BaseDomainModel

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Stable identifier of the seeded legacy owner. Every investigation and GitHub
#: connection that predates ownership is assigned to this user by migration
#: 007. The value is fixed by the migration and must never change.
LEGACY_USER_ID = "legacy"

#: Audited role set. ``legacy`` is a non-login sentinel role: it marks records
#: owned by pre-authentication data and grants no interactive privileges by
#: itself. ``admin`` is reserved for later authorisation work; ordinary users
#: always receive ``user``.
ROLE_USER = "user"
ROLE_ADMIN = "admin"
ROLE_LEGACY = "legacy"
USER_ROLES = frozenset({ROLE_USER, ROLE_ADMIN, ROLE_LEGACY})

#: ``user_id`` must be safe as an identifier everywhere it is used (database
#: key, API path segment, audit field). Same shape as investigation/connection
#: IDs. External IdP subjects do NOT belong here — they go in ``subject``.
_USER_ID_REGEX = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")

_MAX_FIELD_LEN = 255


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def effective_owner_user_id(owner_user_id: Optional[str]) -> str:
    """Return the effective owner, mapping absent owners onto the legacy identity.

    Records created before ownership existed carry ``None``; treating them as
    ``legacy``-owned keeps one consistent rule across both persistence
    backends and matches the PostgreSQL migration-007 backfill. This is the
    single normalisation helper shared by every ownership comparison so the
    PostgreSQL and filesystem backends cannot diverge.
    """
    if owner_user_id is None:
        return LEGACY_USER_ID
    stripped = str(owner_user_id).strip()
    return stripped or LEGACY_USER_ID


def validate_user_id(user_id: str) -> str:
    """Validate a Sentinel ``user_id`` and return the stripped value.

    Raises:
        ValueError: If the value is not a string, is empty, or fails the
            safe-identifier pattern.
    """
    if not isinstance(user_id, str):
        raise ValueError(f"user_id must be a string, got {type(user_id).__name__}")
    stripped = user_id.strip()
    if not stripped:
        raise ValueError("user_id cannot be empty")
    if not _USER_ID_REGEX.match(stripped):
        raise ValueError(
            f"Invalid user_id format: {user_id!r}. "
            "Must match ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$"
        )
    return stripped


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


class User(BaseDomainModel):
    """Persistent user identity record.

    Attributes:
        user_id: Stable Sentinel identifier (primary key). Never an external
            IdP identifier.
        issuer: Optional OIDC issuer (``iss``) the subject belongs to.
        subject: Optional OIDC subject (``sub``) within ``issuer``. The pair
            ``(issuer, subject)`` is unique when both are present.
        email: Optional contact email. Informational only; never an
            authenticator.
        display_name: Optional human-readable name.
        role: One of :data:`USER_ROLES`; defaults to ``user``. Assigned by
            trusted server-side code only.
        created_at: ISO-8601 creation timestamp.
        disabled_at: ISO-8601 timestamp when the account was disabled, or
            None while active.
    """

    user_id: str
    issuer: Optional[str] = None
    subject: Optional[str] = None
    email: Optional[str] = None
    display_name: Optional[str] = None
    role: str = ROLE_USER
    created_at: str = Field(default_factory=_utcnow_iso)
    disabled_at: Optional[str] = None

    @field_validator("user_id")
    @classmethod
    def _check_user_id(cls, v: str) -> str:
        return validate_user_id(v)

    @field_validator("issuer", "subject", "email", "display_name")
    @classmethod
    def _check_optional_text(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        stripped = str(v).strip()
        if not stripped:
            return None
        if len(stripped) > _MAX_FIELD_LEN:
            raise ValueError("identity text fields must be at most 255 characters")
        return stripped

    @field_validator("role")
    @classmethod
    def _check_role(cls, v: str) -> str:
        if v not in USER_ROLES:
            raise ValueError(
                f"Invalid role {v!r}; expected one of {sorted(USER_ROLES)}"
            )
        return v

    @field_validator("created_at", "disabled_at")
    @classmethod
    def _check_timestamps(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("timestamps must be non-empty ISO-8601 strings")
        from datetime import datetime as _dt

        try:
            _dt.fromisoformat(v)
        except ValueError as e:
            raise ValueError(f"timestamp must be ISO-8601: {v!r}") from e
        return v

    @property
    def is_disabled(self) -> bool:
        """True when the account carries a disabled timestamp."""
        return self.disabled_at is not None


__all__ = [
    "LEGACY_USER_ID",
    "effective_owner_user_id",
    "ROLE_ADMIN",
    "ROLE_LEGACY",
    "ROLE_USER",
    "USER_ROLES",
    "User",
    "validate_user_id",
]
