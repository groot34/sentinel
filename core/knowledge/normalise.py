"""Deterministic text normalisation and content hashing for knowledge docs.

Pure Python, stdlib only — no database, filesystem, network, embedding or API
dependency. The output of :func:`normalise_document` is the canonical text
that will later be chunked and embedded, and its SHA-256 hash is the
``content_hash`` stored on ``knowledge_sources`` (migration 009), so every
rule below is chosen to make the hash stable across harmless input variation
(line endings, BOM, Unicode normalisation form) while never altering
meaningful content.

Normalisation pipeline (order matters):

1. Type check — ``bytes`` or ``str`` only.
2. Byte-limit check — ``len(raw)`` for bytes; UTF-8 encoded length for str
   (encoding doubles as the surrogate/unpaired-surrogate gate).
3. Strict UTF-8 decode (bytes input) — never lossy.
4. Strip one leading BOM (U+FEFF).
5. Unicode NFC normalisation — NFD input hashes identically to NFC.
6. Line-ending conversion — CRLF and lone CR become LF.
7. Control-character rejection — every remaining char in Unicode category
   ``Cc`` other than ``\\t`` and ``\\n`` is rejected (this also rejects NUL).
   Done after CR conversion so legitimate ``\\r\\n`` never trips the rule.
8. Empty / whitespace-only rejection.
9. Line processing, **fence-aware**: inside fenced code blocks (``` or ~~~)
   lines are preserved verbatim — meaningful indentation and interior blank
   lines in code are never touched. Outside fences: trailing whitespace is
   stripped per line and runs of blank lines collapse to at most two.
10. Exactly one trailing newline.
11. Normalised character-limit check.
12. ``sha256(normalised_text.encode("utf-8")).hexdigest()`` — lowercase hex.

Markdown structure (headings, lists, links, tables, fences) is preserved
verbatim; no Markdown rewriting is performed.
"""

from __future__ import annotations

import hashlib
import unicodedata
from dataclasses import dataclass
from typing import List, Union

from core.knowledge.errors import (
    KnowledgeEmptyDocumentError,
    KnowledgeEncodingError,
    KnowledgeInputError,
    KnowledgeInvalidCharacterError,
    KnowledgeDocumentTooLargeError,
)
from core.knowledge.limits import DEFAULT_LIMITS, KnowledgeLimits

#: Allowed C0/C1-adjacent whitespace that survives control-char validation.
_ALLOWED_CONTROL_CHARS = frozenset("\t\n")

_BOM = "\ufeff"  # U+FEFF ZERO WIDTH NO-BREAK SPACE


@dataclass(frozen=True)
class NormalisedDocument:
    """Result of :func:`normalise_document`.

    Attributes:
        text: Canonical normalised text (UTF-8 encodable, single trailing
            newline, no BOM, LF line endings, NFC).
        content_hash: ``sha256(text.encode("utf-8")).hexdigest()`` — 64-char
            lowercase hex, ready for ``knowledge_sources.content_hash``.
        input_bytes: Size of the original input in bytes (``len(raw)`` for
            bytes, UTF-8 encoded length for str).
        normalised_chars: ``len(text)`` after normalisation.
    """

    text: str
    content_hash: str
    input_bytes: int
    normalised_chars: int


def _to_text_and_input_bytes(
    source: Union[bytes, str], limits: KnowledgeLimits
) -> tuple[str, int]:
    """Validate type/size/encoding and return (text, input_bytes).

    Raises the domain errors documented on the module; internal
    ``UnicodeDecodeError``/``UnicodeEncodeError`` details are deliberately
    not propagated into public messages.
    """
    if isinstance(source, bytes):
        input_bytes = len(source)
        if input_bytes > limits.max_input_bytes:
            raise KnowledgeDocumentTooLargeError(
                f"Document exceeds maximum input size "
                f"({input_bytes} bytes > {limits.max_input_bytes} bytes)"
            )
        try:
            return source.decode("utf-8", errors="strict"), input_bytes
        except UnicodeDecodeError:
            raise KnowledgeEncodingError(
                "Document is not valid UTF-8; refusing lossy decode"
            ) from None

    if isinstance(source, str):
        try:
            encoded = source.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise KnowledgeEncodingError(
                "Document string cannot be encoded as UTF-8 "
                "(unpaired surrogate characters are not allowed)"
            ) from None
        input_bytes = len(encoded)
        if input_bytes > limits.max_input_bytes:
            raise KnowledgeDocumentTooLargeError(
                f"Document exceeds maximum input size "
                f"({input_bytes} bytes > {limits.max_input_bytes} bytes)"
            )
        return source, input_bytes

    raise KnowledgeInputError(
        f"Document must be bytes or str, got {type(source).__name__}"
    )


def _reject_control_characters(text: str) -> None:
    """Reject Unicode category-Cc chars other than tab and line feed.

    Runs after CRLF/CR → LF conversion so ``\\r`` never reaches this check.
    Reports the first offending code point without echoing document content.
    """
    for index, ch in enumerate(text):
        if unicodedata.category(ch) == "Cc" and ch not in _ALLOWED_CONTROL_CHARS:
            raise KnowledgeInvalidCharacterError(
                f"Document contains forbidden control character "
                f"U+{ord(ch):04X} at position {index}"
            )


def _is_fence_marker(line: str) -> bool:
    """Return the fence char ('`' or '~') if *line* opens/closes a code fence.

    CommonMark-style: up to 3 leading spaces, then a run of >=3 backticks or
    tildes. Returns ``""`` for non-fence lines.
    """
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return ""
    if stripped.startswith("```"):
        return "`"
    if stripped.startswith("~~~"):
        return "~"
    return ""


def _process_lines(text: str) -> str:
    """Apply per-line normalisation outside fenced code blocks.

    Inside fences every line is preserved byte-for-byte (indentation and
    interior blank lines are semantically meaningful in code samples).
    Outside fences: trailing whitespace is stripped and runs of blank lines
    collapse to at most two.
    """
    lines = text.split("\n")
    out: List[str] = []
    in_fence = False
    fence_char = ""
    blank_run = 0

    for line in lines:
        marker = _is_fence_marker(line)
        if marker:
            # Fence lines themselves are content; toggle state and keep the
            # line verbatim (a closing fence may carry trailing spaces that
            # are insignificant, but keeping it verbatim is simplest and safe).
            if not in_fence:
                in_fence = True
                fence_char = marker
            elif marker == fence_char:
                in_fence = False
                fence_char = ""
            out.append(line)
            blank_run = 0
            continue

        if in_fence:
            out.append(line)
            continue

        stripped_line = line.rstrip()
        if stripped_line == "":
            blank_run += 1
            if blank_run <= 2:
                out.append("")
            # blank_run > 2: drop the line entirely
        else:
            blank_run = 0
            out.append(stripped_line)

    # Exactly one trailing newline: drop trailing blank lines, then rejoin.
    while out and out[-1] == "":
        out.pop()
    if not out:
        # Unreachable in practice — whitespace-only input is rejected earlier —
        # but keep the invariant explicit rather than emitting "".
        return ""
    return "\n".join(out) + "\n"


def normalise_document(
    source: Union[bytes, str],
    limits: KnowledgeLimits = DEFAULT_LIMITS,
) -> NormalisedDocument:
    """Normalise a knowledge document and compute its content hash.

    Args:
        source: UTF-8 ``bytes`` or ``str`` document content.
        limits: :class:`KnowledgeLimits` bounds; defaults apply when omitted.

    Returns:
        :class:`NormalisedDocument` with canonical text and SHA-256 hash.

    Raises:
        KnowledgeInputError: Unsupported input type.
        KnowledgeEncodingError: Invalid UTF-8 bytes or unencodable string.
        KnowledgeEmptyDocumentError: Empty or whitespace-only document.
        KnowledgeInvalidCharacterError: Forbidden control character present.
        KnowledgeDocumentTooLargeError: Byte or character limit exceeded.
        KnowledgeConfigurationError: Invalid ``limits`` (raised at
            ``KnowledgeLimits`` construction, surfaced here for clarity).
    """
    text, input_bytes = _to_text_and_input_bytes(source, limits)

    # One leading BOM only; a BOM elsewhere is ordinary (if unusual) content.
    if text.startswith(_BOM):
        text = text[len(_BOM):]

    # NFC must precede hashing so canonically-equivalent input hashes equal.
    text = unicodedata.normalize("NFC", text)

    # CRLF / lone CR -> LF before control-char validation.
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    _reject_control_characters(text)

    if not text.strip():
        raise KnowledgeEmptyDocumentError(
            "Document is empty or contains only whitespace"
        )

    text = _process_lines(text)

    if len(text) > limits.max_normalised_chars:
        raise KnowledgeDocumentTooLargeError(
            f"Normalised document exceeds maximum size "
            f"({len(text)} chars > {limits.max_normalised_chars} chars)"
        )

    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return NormalisedDocument(
        text=text,
        content_hash=digest,
        input_bytes=input_bytes,
        normalised_chars=len(text),
    )


__all__ = ["NormalisedDocument", "normalise_document"]
