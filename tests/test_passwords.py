"""Tests for Mission 28.1.3.1 Phase A — password hashing and session tokens.

Offline tests for ``core.security.passwords`` and ``core.security.tokens``.
No database required.
"""

from __future__ import annotations

import hashlib

import pytest

from core.security import passwords, tokens
from core.security.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    PasswordPolicyError,
    hash_password,
    needs_rehash,
    verify_password,
)
from core.security.tokens import (
    SESSION_TOKEN_BYTES,
    generate_session_token,
    hash_session_token,
    is_session_token,
    is_token_hash,
)

VALID_PASSWORD = "correct horse battery staple"


# ============================================================================
# Password hashing
# ============================================================================


class TestPasswordHashing:
    def test_hash_verify_round_trip(self):
        encoded = hash_password(VALID_PASSWORD)
        assert verify_password(encoded, VALID_PASSWORD) is True

    def test_different_passwords_different_hashes(self):
        assert hash_password(VALID_PASSWORD) != hash_password(VALID_PASSWORD)
        assert hash_password(VALID_PASSWORD) != hash_password("another password!")

    def test_incorrect_password_fails(self):
        encoded = hash_password(VALID_PASSWORD)
        assert verify_password(encoded, "wrong password") is False

    def test_hash_is_argon2id_phc_string(self):
        encoded = hash_password(VALID_PASSWORD)
        # PHC format: $argon2id$v=19$m=…,t=…,p=…$salt$hash
        assert encoded.startswith("$argon2id$")

    def test_no_plaintext_in_hash_output(self):
        encoded = hash_password(VALID_PASSWORD)
        assert VALID_PASSWORD not in encoded

    @pytest.mark.parametrize(
        "bad_hash",
        [
            "",
            "not-a-hash",
            "$argon2i$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA",
            "$argon2id$v=19$m=65536,t=3,p=4$!!!$!!!",
            None,
            12345,
            b"bytes-hash",
        ],
    )
    def test_malformed_hash_safe(self, bad_hash):
        assert verify_password(bad_hash, VALID_PASSWORD) is False

    def test_non_string_password_rejected_by_hash(self):
        with pytest.raises(PasswordPolicyError):
            hash_password(12345)  # type: ignore[arg-type]

    def test_non_string_password_fails_verify(self):
        encoded = hash_password(VALID_PASSWORD)
        assert verify_password(encoded, 12345) is False  # type: ignore[arg-type]
        assert verify_password(encoded, None) is False  # type: ignore[arg-type]

    def test_password_too_short_rejected(self):
        with pytest.raises(PasswordPolicyError):
            hash_password("short")
        with pytest.raises(PasswordPolicyError):
            hash_password("x" * (MIN_PASSWORD_LENGTH - 1))

    def test_password_too_long_rejected(self):
        with pytest.raises(PasswordPolicyError):
            hash_password("x" * (MAX_PASSWORD_LENGTH + 1))

    def test_boundary_lengths_accepted(self):
        assert verify_password(
            hash_password("x" * MIN_PASSWORD_LENGTH), "x" * MIN_PASSWORD_LENGTH
        )
        assert verify_password(
            hash_password("y" * MAX_PASSWORD_LENGTH), "y" * MAX_PASSWORD_LENGTH
        )

    def test_whitespace_is_significant_not_stripped(self):
        padded = f"  {VALID_PASSWORD}  "
        encoded = hash_password(padded)
        assert verify_password(encoded, padded) is True
        assert verify_password(encoded, VALID_PASSWORD) is False

    def test_unicode_password_supported(self):
        pw = "pässwörd-🔐-unicode"
        assert verify_password(hash_password(pw), pw) is True

    def test_rehash_detection(self):
        encoded = hash_password(VALID_PASSWORD)
        assert needs_rehash(encoded) is False

    def test_rehash_detects_malformed(self):
        assert needs_rehash("garbage") is True
        assert needs_rehash("") is True
        assert needs_rehash(None) is True

    def test_rehash_detects_param_upgrade(self):
        # Hash with weak parameters; the configured hasher must flag it.
        from argon2 import PasswordHasher
        from argon2.low_level import Type

        weak = PasswordHasher(
            time_cost=1, memory_cost=1024, parallelism=1,
            hash_len=16, salt_len=8, type=Type.ID,
        )
        encoded = weak.hash(VALID_PASSWORD)
        assert verify_password(encoded, VALID_PASSWORD) is True
        assert needs_rehash(encoded) is True

    def test_policy_error_is_value_error(self):
        assert issubclass(PasswordPolicyError, ValueError)


# ============================================================================
# Session tokens
# ============================================================================


class TestSessionTokens:
    def test_token_entropy_and_format(self):
        token = generate_session_token()
        assert is_session_token(token)
        # token_urlsafe(32) → 43 base64url chars ≈ 256 bits
        assert len(token) == 43
        assert SESSION_TOKEN_BYTES == 32

    def test_tokens_are_unique(self):
        tokens_set = {generate_session_token() for _ in range(200)}
        assert len(tokens_set) == 200

    def test_token_hash_is_sha256_hex(self):
        token = generate_session_token()
        digest = hash_session_token(token)
        assert is_token_hash(digest)
        assert digest == hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert len(digest) == 64

    def test_hash_does_not_contain_token(self):
        token = generate_session_token()
        assert token not in hash_session_token(token)

    def test_hash_rejects_empty_and_non_string(self):
        with pytest.raises(ValueError):
            hash_session_token("")
        with pytest.raises(ValueError):
            hash_session_token(None)  # type: ignore[arg-type]

    def test_is_token_hash_validation(self):
        assert is_token_hash(hash_session_token(generate_session_token()))
        assert not is_token_hash("z" * 64)          # non-hex
        assert not is_token_hash("a" * 63)          # short
        assert not is_token_hash("A" * 64)          # uppercase rejected
        assert not is_token_hash(None)

    def test_is_session_token_validation(self):
        assert not is_session_token("")
        assert not is_session_token("short")
        assert not is_session_token(None)
        assert not is_session_token(123)
