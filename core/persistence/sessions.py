"""PostgreSQL-backed opaque session store for Sentinel 2.0 (Mission 28.1.3.1).

Persists cookie-session records in the ``auth_sessions`` table created by
migration ``008_auth_sessions.sql``. This store is data access only: it does
**not** create cookies, run authentication middleware, or make authorisation
decisions. The future authentication layer hashes the raw cookie token and
calls :meth:`PostgresSessionStore.validate_session`; only SHA-256 digests
cross this boundary — raw tokens are accepted solely by
:meth:`PostgresSessionStore.create_session`, which generates them internally
and returns the raw value exactly once to its caller.

Session semantics
-----------------
* **Absolute lifetime** — :data:`SESSION_ABSOLUTE_LIFETIME` (24 h) from
  ``created_at``; enforced by ``expires_at``.
* **Idle lifetime** — :data:`SESSION_IDLE_LIFETIME` (8 h) since
  ``last_seen_at``; a session that has been inactive longer is invalid even
  when its absolute expiry has not passed.
* **Revocation** — ``revoked_at`` is set server-side; revoked sessions never
  validate again.
* **Disabled users** — validation joins ``users`` and rejects sessions whose
  ``disabled_at`` is set, so disabling an account kills its sessions without
  touching the rows.
* **Throttled touch** — ``last_seen_at`` is only rewritten when it is older
  than :data:`LAST_SEEN_UPDATE_INTERVAL` (60 s), avoiding a write on every
  request while keeping the idle window accurate to within one interval.
* **Cleanup** — :meth:`delete_inactive_sessions` removes expired sessions and
  revoked sessions older than :data:`REVOKED_SESSION_RETENTION` (7 days).

All timestamps are timezone-aware UTC (``TIMESTAMPTZ``).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Tuple, Union

import psycopg
from psycopg_pool import ConnectionPool

from core.domain.user import validate_user_id
from core.persistence.postgres import (
    DEFAULT_POOL_MAX_SIZE,
    DEFAULT_POOL_MIN_SIZE,
    DEFAULT_POOL_TIMEOUT_SECONDS,
    pool_config_from_env,
)
from core.persistence.repository import PersistenceError
from core.security.tokens import (
    generate_session_token,
    hash_session_token,
    is_token_hash,
)

#: Absolute session lifetime measured from creation.
SESSION_ABSOLUTE_LIFETIME = timedelta(hours=24)

#: Maximum inactivity window; ``last_seen_at`` older than this invalidates
#: the session even when ``expires_at`` is still in the future.
SESSION_IDLE_LIFETIME = timedelta(hours=8)

#: Minimum age of ``last_seen_at`` before validation rewrites it, bounding
#: write amplification on hot sessions.
LAST_SEEN_UPDATE_INTERVAL = timedelta(seconds=60)

#: How long a revoked session row is retained for audit before cleanup.
REVOKED_SESSION_RETENTION = timedelta(days=7)

#: Bounds for optional request metadata. Over-long values are truncated —
#: they are audit hints, never authentication inputs.
_MAX_IP_ADDRESS_LEN = 64
_MAX_USER_AGENT_LEN = 512


class SessionStoreError(PersistenceError):
    """Raised when a session cannot be persisted or loaded."""


class SessionUserDisabledError(SessionStoreError):
    """Raised when creating a session for a disabled or missing user."""


@dataclass(frozen=True)
class SessionInfo:
    """Non-secret view of a session row.

    Deliberately contains no token material — not even the token hash — so it
    is safe to log, serialize or return across an API boundary.
    """

    user_id: str
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalise a datetime to aware UTC (psycopg already returns aware values)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _bounded_metadata(value: Optional[str], limit: int) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit]


class PostgresSessionStore:
    """PostgreSQL implementation of the opaque session store."""

    def __init__(
        self,
        pool_or_conninfo: Union[ConnectionPool, str],
        min_size: int = DEFAULT_POOL_MIN_SIZE,
        max_size: int = DEFAULT_POOL_MAX_SIZE,
        timeout: float = DEFAULT_POOL_TIMEOUT_SECONDS,
    ) -> None:
        """Initialize with a ConnectionPool or a PostgreSQL conninfo string."""
        if isinstance(pool_or_conninfo, str):
            if not pool_or_conninfo.strip():
                raise SessionStoreError("PostgreSQL connection string cannot be empty")
            self._pool = ConnectionPool(
                conninfo=pool_or_conninfo,
                min_size=min_size,
                max_size=max_size,
                timeout=timeout,
                open=True,
            )
            self._owns_pool = True
        elif hasattr(pool_or_conninfo, "connection") or isinstance(pool_or_conninfo, ConnectionPool):
            self._pool = pool_or_conninfo
            self._owns_pool = False
        else:
            raise SessionStoreError(
                f"Expected ConnectionPool or conninfo string, got {type(pool_or_conninfo).__name__}"
            )

    @property
    def pool(self) -> ConnectionPool:
        return self._pool

    @classmethod
    def from_env(cls, env_var: str = "SENTINEL_DATABASE_URL") -> "PostgresSessionStore":
        """Construct the store from environment configuration."""
        conn_str = os.getenv(env_var)
        if not conn_str or not conn_str.strip():
            raise SessionStoreError(
                f"Environment variable '{env_var}' is not set or empty."
            )
        config = pool_config_from_env()
        return cls(
            conn_str.strip(),
            min_size=config.min_size,
            max_size=config.max_size,
            timeout=config.timeout,
        )

    def close(self) -> None:
        """Close the connection pool if owned by this store."""
        if self._owns_pool and self._pool is not None:
            self._pool.close()

    def __enter__(self) -> "PostgresSessionStore":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_info(row: tuple) -> SessionInfo:
        return SessionInfo(
            user_id=row[0],
            created_at=_as_utc(row[1]),
            last_seen_at=_as_utc(row[2]),
            expires_at=_as_utc(row[3]),
            ip_address=row[4],
            user_agent=row[5],
        )

    @staticmethod
    def _check_token_hash(token_hash: object) -> Optional[str]:
        """Return the normalised hash, or None for malformed input."""
        if is_token_hash(token_hash):
            return token_hash.lower()
        return None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def create_session(
        self,
        user_id: str,
        *,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        now: Optional[datetime] = None,
    ) -> Tuple[str, SessionInfo]:
        """Create a session for ``user_id`` and return ``(raw_token, info)``.

        The raw token is generated internally with
        :func:`core.security.tokens.generate_session_token` and returned to
        the caller exactly once; only its SHA-256 digest is persisted.

        Raises:
            SessionUserDisabledError: If the user does not exist or is disabled.
            SessionStoreError: On validation or database failure.
        """
        try:
            user_id = validate_user_id(user_id)
        except ValueError as e:
            raise SessionStoreError(str(e)) from e

        created = _as_utc(now) if now is not None else _utcnow()
        expires = created + SESSION_ABSOLUTE_LIFETIME
        token = generate_session_token()
        token_hash = hash_session_token(token)
        ip = _bounded_metadata(ip_address, _MAX_IP_ADDRESS_LEN)
        ua = _bounded_metadata(user_agent, _MAX_USER_AGENT_LEN)

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT disabled_at FROM users WHERE user_id = %s;",
                            (user_id,),
                        )
                        row = cur.fetchone()
                        if row is None or row[0] is not None:
                            raise SessionUserDisabledError(
                                f"Cannot create a session for user '{user_id}': "
                                "the account does not exist or is disabled."
                            )
                        cur.execute(
                            """
                            INSERT INTO auth_sessions
                                (token_hash, user_id, created_at, last_seen_at,
                                 expires_at, ip_address, user_agent)
                            VALUES (%s, %s, %s, %s, %s, %s, %s);
                            """,
                            (token_hash, user_id, created, created, expires, ip, ua),
                        )
        except SessionUserDisabledError:
            raise
        except psycopg.errors.ForeignKeyViolation as e:
            raise SessionUserDisabledError(
                f"Cannot create a session for user '{user_id}': account not found."
            ) from e
        except psycopg.Error as e:
            raise SessionStoreError(
                f"Database error creating session for user '{user_id}': {e}"
            ) from e

        return token, SessionInfo(
            user_id=user_id,
            created_at=created,
            last_seen_at=created,
            expires_at=expires,
            ip_address=ip,
            user_agent=ua,
        )

    def validate_session(
        self,
        token_hash: str,
        *,
        now: Optional[datetime] = None,
    ) -> Optional[SessionInfo]:
        """Return session info when ``token_hash`` identifies a live session.

        ``token_hash`` must be the lowercase SHA-256 hex digest of the raw
        cookie token (see :func:`core.security.tokens.hash_session_token`).
        A session validates only when it is unrevoked, within its absolute
        expiry, within its idle window, and its user is not disabled.

        Returns ``None`` for unknown, malformed, expired, revoked, idle or
        disabled-user sessions — callers cannot distinguish the causes.
        """
        digest = self._check_token_hash(token_hash)
        if digest is None:
            return None

        current = _as_utc(now) if now is not None else _utcnow()
        idle_cutoff = current - SESSION_IDLE_LIFETIME
        touch_cutoff = current - LAST_SEEN_UPDATE_INTERVAL

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT s.user_id, s.created_at, s.last_seen_at,
                                   s.expires_at, s.ip_address, s.user_agent
                            FROM auth_sessions s
                            JOIN users u ON u.user_id = s.user_id
                            WHERE s.token_hash = %s
                              AND s.revoked_at IS NULL
                              AND s.expires_at > %s
                              AND s.last_seen_at > %s
                              AND u.disabled_at IS NULL;
                            """,
                            (digest, current, idle_cutoff),
                        )
                        row = cur.fetchone()
                        if row is None:
                            return None

                        info = self._row_to_info(row)

                        # Throttled sliding touch: refresh last_seen_at only
                        # when it is older than the update interval, keeping
                        # the idle window accurate without a write per request.
                        if info.last_seen_at < touch_cutoff:
                            cur.execute(
                                """
                                UPDATE auth_sessions
                                SET last_seen_at = %s
                                WHERE token_hash = %s
                                  AND last_seen_at < %s;
                                """,
                                (current, digest, touch_cutoff),
                            )
                            info = SessionInfo(
                                user_id=info.user_id,
                                created_at=info.created_at,
                                last_seen_at=current,
                                expires_at=info.expires_at,
                                ip_address=info.ip_address,
                                user_agent=info.user_agent,
                            )
                        return info
        except psycopg.Error as e:
            raise SessionStoreError(f"Database error validating session: {e}") from e

    def revoke_session(self, token_hash: str) -> bool:
        """Revoke a single session by token hash. Returns True when a row changed."""
        digest = self._check_token_hash(token_hash)
        if digest is None:
            return False
        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            UPDATE auth_sessions
                            SET revoked_at = NOW()
                            WHERE token_hash = %s AND revoked_at IS NULL;
                            """,
                            (digest,),
                        )
                        return cur.rowcount > 0
        except psycopg.Error as e:
            raise SessionStoreError(f"Database error revoking session: {e}") from e

    def revoke_all_sessions(self, user_id: str) -> int:
        """Revoke every active session for ``user_id``. Returns rows affected."""
        try:
            user_id = validate_user_id(user_id)
        except ValueError as e:
            raise SessionStoreError(str(e)) from e
        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            UPDATE auth_sessions
                            SET revoked_at = NOW()
                            WHERE user_id = %s AND revoked_at IS NULL;
                            """,
                            (user_id,),
                        )
                        return cur.rowcount
        except psycopg.Error as e:
            raise SessionStoreError(
                f"Database error revoking sessions for user '{user_id}': {e}"
            ) from e

    def delete_inactive_sessions(
        self,
        *,
        now: Optional[datetime] = None,
        revoked_retention: Optional[timedelta] = None,
    ) -> int:
        """Delete expired sessions and revoked sessions past retention.

        A session row is removed when ``expires_at`` has passed (absolute
        expiry reached — idle-expired sessions still carry a future
        ``expires_at`` and are removed once that passes or when revoked) or
        when it was revoked more than ``revoked_retention`` ago (default
        :data:`REVOKED_SESSION_RETENTION`). Returns the number of rows
        deleted.
        """
        current = _as_utc(now) if now is not None else _utcnow()
        retention = revoked_retention if revoked_retention is not None else REVOKED_SESSION_RETENTION
        revoked_cutoff = current - retention
        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            DELETE FROM auth_sessions
                            WHERE expires_at <= %s
                               OR (revoked_at IS NOT NULL AND revoked_at <= %s);
                            """,
                            (current, revoked_cutoff),
                        )
                        return cur.rowcount
        except psycopg.Error as e:
            raise SessionStoreError(f"Database error cleaning up sessions: {e}") from e


__all__ = [
    "delete_inactive_sessions",
    "LAST_SEEN_UPDATE_INTERVAL",
    "PostgresSessionStore",
    "REVOKED_SESSION_RETENTION",
    "SESSION_ABSOLUTE_LIFETIME",
    "SESSION_IDLE_LIFETIME",
    "SessionInfo",
    "SessionStoreError",
    "SessionUserDisabledError",
]
