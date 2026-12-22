"""Opaque session-token primitives for Sentinel 2.0 (Mission 28.1.3.1).

Session tokens are 256 bits of cryptographic randomness from
:mod:`secrets`. The raw token is returned to the caller exactly once (the
future authentication layer places it in an HttpOnly cookie); only its
SHA-256 digest is ever persisted. Neither the raw token nor its hash is
logged.
"""

from __future__ import annotations

import hashlib
import re
import secrets

#: Number of random bytes per session token (256 bits of entropy).
SESSION_TOKEN_BYTES = 32

#: ``secrets.token_urlsafe`` emits ~4/3 chars per byte plus padding-free
#: base64url; 32 bytes → 43 characters.
_SESSION_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")

#: SHA-256 hex digest length — the persisted ``token_hash`` representation.
TOKEN_HASH_LENGTH = 64
_TOKEN_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


def generate_session_token() -> str:
    """Generate a new opaque session token (256 bits, URL-safe base64)."""
    return secrets.token_urlsafe(SESSION_TOKEN_BYTES)


def is_session_token(token: object) -> bool:
    """Return True when ``token`` has the exact shape of a generated token."""
    return isinstance(token, str) and bool(_SESSION_TOKEN_RE.match(token))


def hash_session_token(token: str) -> str:
    """Return the lowercase SHA-256 hex digest of a raw session token.

    Raises:
        ValueError: If ``token`` is not a string or is empty. The digest is
            still computed for arbitrary non-empty strings so callers may hash
            attacker-supplied cookie values safely (they simply will not match
            any stored session).
    """
    if not isinstance(token, str) or not token:
        raise ValueError("session token must be a non-empty string")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_token_hash(value: object) -> bool:
    """Return True when ``value`` is a well-formed SHA-256 hex digest."""
    return isinstance(value, str) and bool(_TOKEN_HASH_RE.match(value))


__all__ = [
    "generate_session_token",
    "hash_session_token",
    "is_session_token",
    "is_token_hash",
    "SESSION_TOKEN_BYTES",
    "TOKEN_HASH_LENGTH",
]
