"""Unit tests for knowledge-document normalisation (Mission 29.3.1).

Fully offline and deterministic: pure stdlib, no PostgreSQL, no FastEmbed
model, no network. Covers input validation, every normalisation rule,
resource limits and content hashing.
"""

from __future__ import annotations

import hashlib
import unicodedata

import pytest

from core.knowledge import (
    DEFAULT_LIMITS,
    DEFAULT_MAX_INPUT_BYTES,
    DEFAULT_MAX_NORMALISED_CHARS,
    KnowledgeConfigurationError,
    KnowledgeDocumentTooLargeError,
    KnowledgeEmptyDocumentError,
    KnowledgeEncodingError,
    KnowledgeInputError,
    KnowledgeInvalidCharacterError,
    KnowledgeLimits,
    normalise_document,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _norm(source, limits=DEFAULT_LIMITS):
    return normalise_document(source, limits=limits)


# ---------------------------------------------------------------------------
# Input validation — types and encodings
# ---------------------------------------------------------------------------

def test_accepts_utf8_bytes():
    doc = _norm("héllo wörld".encode("utf-8"))
    assert doc.text == "héllo wörld\n"
    assert doc.input_bytes == len("héllo wörld".encode("utf-8"))
    assert doc.normalised_chars == len(doc.text)


def test_accepts_str():
    doc = _norm("plain text")
    assert doc.text == "plain text\n"
    assert doc.input_bytes == len("plain text".encode("utf-8"))


def test_bytes_and_str_produce_identical_results():
    text = "Same content\nwith lines\n"
    assert _norm(text.encode("utf-8")) == _norm(text)


@pytest.mark.parametrize("bad", [b"\xff\xfe invalid", b"abc\x80def", b"\xc3\x28"])
def test_invalid_utf8_rejected(bad):
    with pytest.raises(KnowledgeEncodingError):
        _norm(bad)


@pytest.mark.parametrize("bad_type", [None, 123, 4.5, [], {}, object()])
def test_unsupported_input_types_rejected(bad_type):
    with pytest.raises(KnowledgeInputError):
        _norm(bad_type)  # type: ignore


def test_unpaired_surrogate_rejected():
    with pytest.raises(KnowledgeEncodingError):
        _norm("bad \ud800 surrogate")


def test_empty_inputs_rejected():
    with pytest.raises(KnowledgeEmptyDocumentError):
        _norm(b"")
    with pytest.raises(KnowledgeEmptyDocumentError):
        _norm("")


@pytest.mark.parametrize("ws", [b"   \n\t  ", " \n \n ", "\u00a0\u00a0"])
def test_whitespace_only_rejected(ws):
    with pytest.raises(KnowledgeEmptyDocumentError):
        _norm(ws)


@pytest.mark.parametrize("nul_input", [b"abc\x00def", "abc\x00def", b"\x00"])
def test_nul_bytes_rejected(nul_input):
    with pytest.raises(KnowledgeInvalidCharacterError):
        _norm(nul_input)


@pytest.mark.parametrize(
    "ctrl",
    ["\x01", "\x07", "\x0b", "\x0c", "\x1f", "\x7f", "", ""],
)
def test_forbidden_control_characters_rejected(ctrl):
    with pytest.raises(KnowledgeInvalidCharacterError):
        _norm(f"before{ctrl}after")


def test_tab_and_lf_preserved():
    doc = _norm("col1\tcol2\nline2\n")
    assert "\t" in doc.text
    assert doc.text.count("\n") >= 2


def test_control_char_error_reports_codepoint_not_content():
    with pytest.raises(KnowledgeInvalidCharacterError) as excinfo:
        _norm("secret-content\x01tail")
    msg = str(excinfo.value)
    assert "U+0001" in msg
    assert "secret-content" not in msg


# ---------------------------------------------------------------------------
# Normalisation rules
# ---------------------------------------------------------------------------

def test_crlf_converted_to_lf():
    assert _norm(b"a\r\nb\r\nc").text == "a\nb\nc\n"


def test_lone_cr_converted_to_lf():
    assert _norm(b"a\rb\rc").text == "a\nb\nc\n"


def test_mixed_line_endings():
    assert _norm(b"a\r\nb\nc\rd").text == "a\nb\nc\nd\n"


def test_leading_bom_removed():
    assert _norm(b"\xef\xbb\xbfhello").text == "hello\n"
    assert _norm("﻿hello").text == "hello\n"


def test_interior_bom_preserved():
    # Only a *leading* BOM is stripped; mid-document U+FEFF is content.
    doc = _norm("ab﻿cd")
    assert "﻿" in doc.text


def test_nfc_normalisation():
    nfd = unicodedata.normalize("NFD", "café")
    nfc = unicodedata.normalize("NFC", "café")
    assert _norm(nfd).text == _norm(nfc).text == "café\n"
    assert _norm(nfd).content_hash == _norm(nfc).content_hash


def test_trailing_whitespace_stripped_per_line():
    assert _norm("line one   \nline two\t\t\n").text == "line one\nline two\n"


def test_excessive_blank_lines_collapsed_to_two():
    doc = _norm("a\n\n\n\n\n\nb")
    assert doc.text == "a\n\n\nb\n"


def test_two_blank_lines_preserved():
    doc = _norm("a\n\n\nb")
    assert doc.text == "a\n\n\nb\n"


def test_exactly_one_trailing_newline():
    for raw in ("text", "text\n", "text\n\n\n", "text\n\n"):
        assert _norm(raw).text == "text\n"
    assert _norm("text\n").text.endswith("\n")
    assert not _norm("text\n").text.endswith("\n\n")


def test_markdown_structure_preserved():
    md = "# Title\n\n- item one\n- item two\n\n[link](https://example.com)\n"
    assert _norm(md).text == md if md.endswith("\n") else _norm(md).text == md + "\n"


def test_markdown_table_preserved():
    table = "| a | b |\n|---|---|\n| 1 | 2 |\n"
    assert _norm(table).text == table


def test_fenced_code_block_preserved_verbatim():
    code = "```python\n\ndef f(x):\n        return x * 2\n\n\n\ny = 1\n```\n"
    doc = _norm(code)
    assert doc.text == code


def test_code_indentation_and_blank_lines_untouched():
    code = "```\n    indented\n\n\n        deeper\n   \n```\n"
    doc = _norm(code)
    # Inside the fence: trailing spaces and blank runs survive untouched.
    assert "    indented\n" in doc.text
    assert "\n\n\n        deeper\n   \n" in doc.text


def test_code_block_trailing_whitespace_inside_fence_kept():
    doc = _norm("```\nline with spaces   \n```\n")
    assert "line with spaces   \n" in doc.text


def test_unclosed_fence_treated_as_code_to_eof():
    doc = _norm("intro\n\n```\ncode   \n\n\nmore")
    assert doc.text.endswith("more\n")
    assert "code   \n" in doc.text  # trailing spaces kept inside fence


def test_tilde_fence_supported():
    doc = _norm("~~~\ncode\n~~~\n")
    assert "code\n" in doc.text


def test_blank_collapse_does_not_apply_inside_fence():
    doc = _norm("```\na\n\n\n\n\nb\n```\n\n\n\n\ntail")
    assert "a\n\n\n\n\nb\n" in doc.text
    # Outside the fence the run still collapses to two blank lines.
    assert doc.text.endswith("```\n\n\ntail\n")


def test_unicode_content_roundtrip():
    text = " — «guillemets» — emoji 🚀\n"
    assert _norm(text).text == text


def test_hash_is_stable_and_deterministic():
    a = _norm("repeat me")
    b = _norm("repeat me")
    assert a.content_hash == b.content_hash
    assert a == b


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

def test_input_exactly_at_byte_limit_accepted():
    payload = b"x" * DEFAULT_MAX_INPUT_BYTES
    doc = _norm(
        payload,
        limits=KnowledgeLimits(
            max_input_bytes=DEFAULT_MAX_INPUT_BYTES,
            max_normalised_chars=2_000_000,
        ),
    )
    assert doc.input_bytes == DEFAULT_MAX_INPUT_BYTES


def test_input_over_byte_limit_rejected():
    payload = b"x" * (DEFAULT_MAX_INPUT_BYTES + 1)
    with pytest.raises(KnowledgeDocumentTooLargeError):
        _norm(payload)


def test_str_input_byte_limit_uses_utf8_length():
    # 'é' is 2 bytes in UTF-8 — a 600k-char string of é is 1.2 MB.
    big = "é" * 600_000
    with pytest.raises(KnowledgeDocumentTooLargeError):
        _norm(big)


def test_normalised_chars_exactly_at_limit_accepted():
    # "a" + "\n" repeated: normalised text is single line + newline.
    # Build text of exactly max_normalised_chars after normalisation.
    n = DEFAULT_MAX_NORMALISED_CHARS
    # n-1 content chars + trailing newline = n chars total.
    source = "x" * (n - 1)
    doc = _norm(source, limits=KnowledgeLimits(max_normalised_chars=n))
    assert doc.normalised_chars == n


def test_normalised_chars_over_limit_rejected():
    n = 100
    source = "x" * n  # normalises to n+1 chars (trailing newline)
    with pytest.raises(KnowledgeDocumentTooLargeError, match="Normalised"):
        _norm(source, limits=KnowledgeLimits(max_normalised_chars=n))


def test_invalid_limit_configuration_rejected():
    for kwargs in (
        {"max_input_bytes": 0},
        {"max_input_bytes": -5},
        {"max_normalised_chars": 0},
        {"max_input_bytes": True},
        {"max_normalised_chars": "100"},
        {"max_input_bytes": 1.5},
    ):
        with pytest.raises(KnowledgeConfigurationError):
            KnowledgeLimits(**kwargs)


def test_limits_are_frozen():
    with pytest.raises(Exception):
        DEFAULT_LIMITS.max_input_bytes = 5  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Hashing
# ---------------------------------------------------------------------------

def test_hash_format_is_lowercase_sha256_hex():
    doc = _norm("hash me")
    assert len(doc.content_hash) == 64
    assert doc.content_hash == doc.content_hash.lower()
    int(doc.content_hash, 16)  # parses as hex


def test_hash_matches_hashlib():
    text = "canonical\ntext\n"
    doc = _norm("canonical\r\ntext\r\n")
    expected = hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert doc.content_hash == expected


def test_equivalent_line_endings_hash_identical():
    assert _norm(b"a\nb\nc").content_hash == _norm(b"a\r\nb\r\nc").content_hash
    assert _norm(b"a\rb\rc").content_hash == _norm(b"a\nb\nc").content_hash


def test_nfd_and_nfc_hash_identical():
    nfd = unicodedata.normalize("NFD", "naïve résumé")
    nfc = unicodedata.normalize("NFC", "naïve résumé")
    assert _norm(nfd).content_hash == _norm(nfc).content_hash


def test_different_content_different_hash():
    assert _norm("version one").content_hash != _norm("version two").content_hash


def test_hash_is_of_normalised_not_raw_bytes():
    # Raw inputs differ (CRLF vs LF) but normalised text — and hash — match.
    assert _norm(b"x\ny").content_hash == _norm(b"x\r\ny").content_hash


def test_result_fields_consistent():
    doc = _norm("hello world")
    assert doc.normalised_chars == len(doc.text)
    assert doc.input_bytes == len("hello world")
