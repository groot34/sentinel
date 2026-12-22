"""PostgreSQL-backed user identity store for Sentinel 2.0 (Mission 28.1.1).

Persists :class:`core.domain.user.User` records in the ``users`` table created
by migration ``007_user_ownership.sql``. This store is data access only: it
performs no authentication, session handling, or authorisation. Later missions
map authenticated principals onto these rows.

Security posture
----------------
* ``role`` is accepted only from the audited :data:`USER_ROLES` set enforced by
  the :class:`User` model; nothing here accepts roles from request input.
* No passwords, tokens, API keys or GitHub credentials are ever stored.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Union

import psycopg
from psycopg_pool import ConnectionPool

from core.domain.user import User
from core.persistence.postgres import (
    DEFAULT_POOL_MAX_SIZE,
    DEFAULT_POOL_MIN_SIZE,
    DEFAULT_POOL_TIMEOUT_SECONDS,
    pool_config_from_env,
)
from core.persistence.repository import PersistenceError

_COLUMNS = (
    "user_id",
    "issuer",
    "subject",
    "email",
    "display_name",
    "role",
    "created_at",
    "disabled_at",
)
_SELECT_COLUMNS = ", ".join(_COLUMNS)


class UserStoreError(PersistenceError):
    """Raised when a user identity cannot be persisted or loaded."""


class DuplicateUserError(UserStoreError):
    """Raised when a user_id, issuer/subject pair or email already exists."""


@dataclass(frozen=True)
class UserWithPassword:
    """Internal credential view of a user row.

    Carries the Argon2id ``password_hash`` for authentication only. This type
    must never be serialized into an API response or log record — use
    :class:`core.domain.user.User` for every public representation.
    """

    user: User
    password_hash: Optional[str]


class PostgresUserStore:
    """PostgreSQL implementation of the user identity store."""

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
                raise UserStoreError("PostgreSQL connection string cannot be empty")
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
            raise UserStoreError(
                f"Expected ConnectionPool or conninfo string, got {type(pool_or_conninfo).__name__}"
            )

    @property
    def pool(self) -> ConnectionPool:
        return self._pool

    @classmethod
    def from_env(cls, env_var: str = "SENTINEL_DATABASE_URL") -> "PostgresUserStore":
        """Construct the store from environment configuration."""
        import os

        conn_str = os.getenv(env_var)
        if not conn_str or not conn_str.strip():
            raise UserStoreError(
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

    def __enter__(self) -> "PostgresUserStore":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    @staticmethod
    def _row_to_user(row: tuple) -> User:
        """Build a User from a row in ``_COLUMNS`` order."""
        return User(
            user_id=row[0],
            issuer=row[1],
            subject=row[2],
            email=row[3],
            display_name=row[4],
            role=row[5],
            created_at=row[6].isoformat() if row[6] else None,
            disabled_at=row[7].isoformat() if row[7] else None,
        )

    def create_user(self, user: User) -> None:
        """Persist a new user identity.

        Raises:
            DuplicateUserError: If ``user_id`` or the (issuer, subject) pair
                already exists.
            UserStoreError: On validation or database failure.
        """
        if not isinstance(user, User):
            raise UserStoreError(f"create_user() accepts only User, got {type(user).__name__}")

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO users ({_SELECT_COLUMNS})
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                user.user_id,
                                user.issuer,
                                user.subject,
                                user.email,
                                user.display_name,
                                user.role,
                                user.created_at,
                                user.disabled_at,
                            ),
                        )
        except psycopg.errors.UniqueViolation as e:
            raise DuplicateUserError(
                f"A user with id '{user.user_id}' or the same issuer/subject "
                "already exists."
            ) from e
        except psycopg.Error as e:
            raise UserStoreError(f"Database error creating user '{user.user_id}': {e}") from e

    def create_user_with_password(self, user: User, password_hash: str) -> None:
        """Persist a new password-backed user identity.

        ``password_hash`` must be an encoded Argon2id PHC string produced by
        :func:`core.security.passwords.hash_password` — never plaintext.
        ``user.role`` is whatever the trusted caller set on the validated
        ``User`` model (registration always passes ``user``).

        Raises:
            DuplicateUserError: If ``user_id``, the (issuer, subject) pair or
                the case-insensitive email already exists.
            UserStoreError: On validation or database failure.
        """
        if not isinstance(user, User):
            raise UserStoreError(f"create_user_with_password() accepts only User, got {type(user).__name__}")
        if not isinstance(password_hash, str) or not password_hash.strip():
            raise UserStoreError("password_hash must be a non-empty encoded hash string")
        if len(password_hash) > 255:
            raise UserStoreError("password_hash exceeds the column limit")

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO users ({_SELECT_COLUMNS}, password_hash)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                user.user_id,
                                user.issuer,
                                user.subject,
                                user.email,
                                user.display_name,
                                user.role,
                                user.created_at,
                                user.disabled_at,
                                password_hash,
                            ),
                        )
        except psycopg.errors.UniqueViolation as e:
            raise DuplicateUserError(
                f"A user with id '{user.user_id}', the same issuer/subject "
                "or the same email already exists."
            ) from e
        except psycopg.Error as e:
            raise UserStoreError(
                f"Database error creating password user '{user.user_id}': {e}"
            ) from e

    def update_password_hash(self, user_id: str, password_hash: str) -> bool:
        """Replace a user's password hash (e.g. Argon2id parameter upgrade).

        Internal credential maintenance only — callers must have already
        verified the account. Returns True when a row was updated.
        """
        if not isinstance(password_hash, str) or not password_hash.strip():
            raise UserStoreError("password_hash must be a non-empty encoded hash string")
        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            "UPDATE users SET password_hash = %s WHERE user_id = %s;",
                            (password_hash, user_id),
                        )
                        return cur.rowcount > 0
        except psycopg.Error as e:
            raise UserStoreError(
                f"Database error updating password hash for '{user_id}': {e}"
            ) from e

    def get_user_by_email(self, email: str) -> Optional[UserWithPassword]:
        """Retrieve a user and its password hash by normalised email.

        The lookup is case-insensitive (``lower(email)``), matching the
        unique index added by migration 008. Returns ``None`` when absent.
        Internal use only — the returned hash must never leave the auth layer.
        """
        if not isinstance(email, str) or not email.strip():
            return None
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SELECT_COLUMNS}, password_hash
                        FROM users
                        WHERE lower(email) = lower(%s)
                        LIMIT 1;
                        """,
                        (email.strip(),),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    return UserWithPassword(
                        user=self._row_to_user(row[:8]),
                        password_hash=row[8],
                    )
        except psycopg.Error as e:
            raise UserStoreError(f"Database error loading user by email: {e}") from e

    def get_user(self, user_id: str) -> Optional[User]:
        """Retrieve a user by stable ID, or None when absent."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_SELECT_COLUMNS} FROM users WHERE user_id = %s;",
                        (user_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    return self._row_to_user(row)
        except psycopg.Error as e:
            raise UserStoreError(f"Database error loading user '{user_id}': {e}") from e

    def get_user_by_identity(self, issuer: str, subject: str) -> Optional[User]:
        """Retrieve a user by its (issuer, subject) pair, or None when absent."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_SELECT_COLUMNS} FROM users "
                        "WHERE issuer = %s AND subject = %s;",
                        (issuer, subject),
                    )
                    row = cur.fetchone()
                    if row is None:
                        return None
                    return self._row_to_user(row)
        except psycopg.Error as e:
            raise UserStoreError(
                f"Database error loading user for issuer/subject: {e}"
            ) from e

    def list_users(self) -> List[User]:
        """Return all users ordered deterministically by user_id."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT {_SELECT_COLUMNS} FROM users ORDER BY user_id ASC;"
                    )
                    return [self._row_to_user(row) for row in cur.fetchall()]
        except psycopg.Error as e:
            raise UserStoreError(f"Database error listing users: {e}") from e


__all__ = [
    "DuplicateUserError",
    "PostgresUserStore",
    "UserStoreError",
    "UserWithPassword",
]
