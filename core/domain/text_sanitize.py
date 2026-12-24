"""Deterministic text sanitisation for verification execution detail.

Verification checks can carry free-form diagnostics — code snippets, SQL,
log fragments, tool output — that may incidentally contain credentials,
connection strings or environment secrets. This module redacts recognised
secret shapes and bounds length before such text reaches the API.

This is defence-in-depth, NOT an exhaustive secret scanner: novel credential
formats, encoded secrets and secrets split across lines can still pass
through. Fields that cannot be made safe are omitted at the projection
layer rather than exposed raw.
"""

from __future__ import annotations

import re
from typing import Optional

_REDACTED = "[redacted]"

# Credential shapes recognised by prefix/structure.
_TOKEN_RES = (
    # OpenAI / Groq style keys
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgsk_[A-Za-z0-9]{8,}\b"),
    # GitHub tokens
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{8,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{8,}\b"),
    # Slack tokens
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b"),
    # AWS access key id
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Google API key
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
)

# Bearer / Basic auth headers — handled separately so the scheme word
# ("Bearer") is preserved while the credential is redacted.
_BEARER_RE = re.compile(
    r"\b(Bearer|Basic)(\s+)[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE
)

# scheme://user:password@host — keep scheme and host, drop credentials.
_URL_CREDENTIAL_RE = re.compile(
    r"\b([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@"
)

# KEY=value / KEY: value where the key names a secret. The value may be
# quoted or bare; trailing punctuation is preserved outside the match.
_ENV_SECRET_RE = re.compile(
    r"(?i)(\b[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|"
    r"access[_-]?key|secret[_-]?key|private[_-]?key|client[_-]?secret|"
    r"credentials?)[\w.-]*\b)(\s*[:=]\s*)"
    r"(\"[^\"\n]*\"|'[^'\n]*'|[^\s,;\"']+)"
)

# Absolute filesystem paths (Windows drive or multi-segment POSIX path).
# Single-segment "/x" and URLs are deliberately not matched.
_ABS_PATH_RE = re.compile(
    r"[A-Za-z]:[\\/][^\s:\"']+|/(?:[^\s:\"'/]+/)+[^\s:\"']*"
)


def redact_secrets(text: str) -> str:
    """Replace recognised credential material with ``[redacted]``."""
    if not isinstance(text, str) or not text:
        return ""
    out = text
    out = _URL_CREDENTIAL_RE.sub(r"\1[redacted]@", out)
    # Bearer/Basic first: an env-style "token: Bearer xxx" must not leave
    # the credential behind after the key is redacted.
    out = _BEARER_RE.sub(r"\1\2[redacted]", out)
    out = _ENV_SECRET_RE.sub(r"\1\2[redacted]", out)
    for pattern in _TOKEN_RES:
        out = pattern.sub(_REDACTED, out)
    return out


def sanitize_verification_text(
    text: Optional[str],
    *,
    max_chars: int = 4000,
) -> Optional[str]:
    """Sanitise one verification free-text field for API projection.

    Redacts secrets/credentials/absolute paths, preserves line breaks
    (execution output is legitimately multi-line), and bounds length.
    Returns ``None`` for absent/empty input so callers can keep the field
    optional.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    out = redact_secrets(text)
    out = _ABS_PATH_RE.sub("[path_redacted]", out)
    if len(out) > max_chars:
        out = out[: max_chars - len("\n…[truncated]")] + "\n…[truncated]"
    return out
