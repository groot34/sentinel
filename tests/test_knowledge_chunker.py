"""Unit tests for the heading-aware chunking engine (Mission 29.3.2).

Fully offline and deterministic: chunks operate on ``NormalisedDocument``
output, so every test goes through ``normalise_document`` first. No
PostgreSQL, no FastEmbed model, no network.
"""

from __future__ import annotations

import json

import pytest

from core.knowledge import (
    CHUNKER_VERSION,
    ChunkLimits,
    KnowledgeChunkLimitExceededError,
    KnowledgeConfigurationError,
    KnowledgeEmptyDocumentError,
    KnowledgeInputError,
    NormalisedDocument,
    chunk_document,
    normalise_document,
)


def _chunk(text: str, limits: ChunkLimits | None = None):
    return chunk_document(normalise_document(text), limits=limits or ChunkLimits())


def _chunk_small(text: str, max_chars: int):
    return _chunk(text, ChunkLimits(max_chunk_chars=max_chars))


# ---------------------------------------------------------------------------
# Basic behaviour
# ---------------------------------------------------------------------------

def test_small_document_produces_one_chunk():
    res = _chunk("Just a small document.\n")
    assert res.chunk_count == 1
    assert res.chunks[0].seq == 0
    # Chunks tile the whole normalised text, including the trailing newline.
    assert res.chunks[0].content == "Just a small document.\n"
    assert res.total_chars == len("Just a small document.\n")


def test_rejects_non_normalised_document():
    with pytest.raises(KnowledgeInputError):
        chunk_document("raw string")  # type: ignore
    with pytest.raises(KnowledgeInputError):
        chunk_document(b"bytes")  # type: ignore
    with pytest.raises(KnowledgeInputError):
        chunk_document(None)  # type: ignore


def test_rejects_empty_document_text():
    doc = NormalisedDocument(text="", content_hash="0" * 64,
                             input_bytes=0, normalised_chars=0)
    with pytest.raises(KnowledgeEmptyDocumentError):
        chunk_document(doc)


def test_seq_numbers_are_zero_based_and_sequential():
    text = "\n\n".join(f"## Section {i}\n\nContent {i}." for i in range(6))
    res = _chunk_small(text, 60)
    assert res.chunk_count > 1
    assert [c.seq for c in res.chunks] == list(range(res.chunk_count))


def test_no_empty_chunks():
    res = _chunk("a\n\nb\n\nc\n")
    assert all(c.content.strip() for c in res.chunks)


def test_chunk_contents_are_exact_document_slices():
    text = "# Title\n\nPara one.\n\n## Next\n\nPara two.\n"
    doc = normalise_document(text)
    res = chunk_document(doc)
    for c in res.chunks:
        assert c.content in doc.text


def test_no_chunk_exceeds_limit():
    text = "\n\n".join(f"## S{i}\n\n" + "word " * 30 for i in range(8))
    res = _chunk_small(text, 200)
    assert all(len(c.content) <= 200 for c in res.chunks)


# ---------------------------------------------------------------------------
# Markdown structure
# ---------------------------------------------------------------------------

def test_atx_heading_levels_all_recognised():
    text = "# H1\n\n## H2\n\n### H3\n\n#### H4\n\n##### H5\n\n###### H6\n\nbody\n"
    res = _chunk(text)
    paths = [tuple(c.metadata["heading_path"]) for c in res.chunks]
    # Each heading starts a new path; body under H6.
    assert ("H1",) in paths
    assert ("H1", "H2") in paths
    assert ("H1", "H2", "H3") in paths
    assert ("H1", "H2", "H3", "H4") in paths
    assert ("H1", "H2", "H3", "H4", "H5") in paths
    assert ("H1", "H2", "H3", "H4", "H5", "H6") in paths


def test_heading_not_a_heading_without_space():
    res = _chunk("#notatag\n\nbody text\n")
    # '#notatag' is a paragraph line, same (empty) heading path as body.
    assert all(c.metadata["heading_path"] == [] for c in res.chunks)


def test_nested_heading_hierarchy():
    res = _chunk("# A\n\n## B\n\ncontent b\n\n# C\n\ncontent c\n")
    by_content = {c.content.split("\n")[0]: c for c in res.chunks}
    assert by_content["# A"].metadata["heading_path"] == ["A"]
    assert by_content["## B"].metadata["heading_path"] == ["A", "B"]
    assert by_content["# C"].metadata["heading_path"] == ["C"]


def test_heading_packed_with_following_content():
    res = _chunk("# Title\n\nIntro text.\n")
    assert res.chunk_count == 1
    assert res.chunks[0].content.startswith("# Title")
    assert res.chunks[0].metadata["heading_path"] == ["Title"]


def test_lists_and_tables_are_prose_blocks():
    text = "- one\n- two\n- three\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
    res = _chunk(text)
    assert res.chunk_count == 1
    assert "- one" in res.chunks[0].content
    assert "| a | b |" in res.chunks[0].content


def test_multiple_sections_multiple_chunks():
    text = "# One\n\nfirst\n\n# Two\n\nsecond\n"
    res = _chunk(text)
    assert res.chunk_count == 2
    assert res.chunks[0].metadata["heading_path"] == ["One"]
    assert res.chunks[1].metadata["heading_path"] == ["Two"]


# ---------------------------------------------------------------------------
# Code blocks
# ---------------------------------------------------------------------------

def test_small_code_block_single_chunk():
    text = "# Doc\n\n```python\nx = 1\n    y = 2\n```\n"
    res = _chunk(text)
    assert res.chunk_count == 1
    assert "```python" in res.chunks[0].content
    assert "    y = 2" in res.chunks[0].content


def test_tilde_fence_supported():
    res = _chunk("~~~\ncode line\n~~~\n")
    assert res.chunk_count == 1
    assert "code line" in res.chunks[0].content


def test_unclosed_fence_chunks_to_eof():
    # Same heading path -> prose and trailing code pack into one chunk;
    # the unclosed fence simply runs to end of document.
    res = _chunk("intro\n\n```\ncode\nmore code\n")
    assert res.chunk_count == 1
    assert "```" in res.chunks[0].content
    assert "more code" in res.chunks[0].content


def test_code_indentation_preserved_in_chunk():
    text = "```\nif x:\n        deep\n    shallow\n```\n"
    res = _chunk(text)
    assert "        deep\n    shallow" in res.chunks[0].content


def test_oversized_code_block_splits_at_line_boundaries():
    code_lines = "\n".join(f"line_{i:03d} = {i}" for i in range(60))
    text = f"```\n{code_lines}\n```\n"
    res = _chunk_small(text, 200)
    assert res.chunk_count > 1
    for c in res.chunks:
        assert len(c.content) <= 200
        assert c.metadata.get("partial_code_block") is True
    # No invented fences: only the first fragment carries the original
    # opening fence and only the last carries the original closing fence.
    fenced = [c for c in res.chunks if "```" in c.content]
    assert len(fenced) == 2
    assert fenced[0] is res.chunks[0]
    assert fenced[1] is res.chunks[-1]


def test_code_fragments_have_part_metadata():
    code_lines = "\n".join(f"v{i} = {i}" for i in range(80))
    text = f"```python\n{code_lines}\n```\n"
    res = _chunk_small(text, 150)
    partial = [c for c in res.chunks if c.metadata.get("partial_code_block")]
    assert len(partial) == res.chunk_count
    indices = [c.metadata["part_index"] for c in partial]
    counts = {c.metadata["part_count"] for c in partial}
    assert len(counts) == 1
    assert indices == sorted(indices)
    assert min(indices) == 0


def test_code_content_not_dropped_or_duplicated():
    code_lines = "\n".join(f"line_{i:03d} = {i}" for i in range(60))
    text = f"```\n{code_lines}\n```\n"
    res = _chunk_small(text, 200)
    joined = "".join(c.content for c in res.chunks)
    for i in range(60):
        assert f"line_{i:03d} = {i}" in joined


# ---------------------------------------------------------------------------
# Oversized prose
# ---------------------------------------------------------------------------

def test_oversized_paragraph_splits():
    para = "Sentence one ends here. " * 60  # ~1500 chars
    res = _chunk_small(para, 400)
    assert res.chunk_count > 1
    assert all(len(c.content) <= 400 for c in res.chunks)
    # Sentence boundary preferred: pieces end at sentence ends.
    assert all(c.content.rstrip().endswith((".", "!", "?")) for c in res.chunks[:-1])


def test_oversized_prose_prefers_line_boundaries():
    lines = "\n".join(f"list item number {i} with some text" for i in range(40))
    res = _chunk_small(lines, 120)
    assert res.chunk_count > 1
    for c in res.chunks[:-1]:
        assert c.content.endswith("\n")


def test_unbroken_long_text_hard_splits():
    text = "x" * 1000
    res = _chunk_small(text, 300)
    assert res.chunk_count >= 4
    assert all(len(c.content) <= 300 for c in res.chunks)
    assert "".join(c.content for c in res.chunks) == "x" * 1000 + "\n"


def test_no_text_dropped_across_prose_split():
    words = " ".join(f"w{i}" for i in range(500))
    res = _chunk_small(words, 200)
    joined = " ".join(c.content.strip() for c in res.chunks)
    # Whitespace at split boundaries may collapse; words must all survive.
    for i in range(500):
        assert f"w{i}" in joined


def test_unicode_prose_splits_safely():
    text = "héllo wörld — naïve résumé. " * 80
    res = _chunk_small(text, 200)
    assert res.chunk_count > 1
    assert all(len(c.content) <= 200 for c in res.chunks)
    # NFC content survives round-trip.
    assert "héllo" in "".join(c.content for c in res.chunks)


def test_split_pieces_have_part_metadata():
    para = "Word. " * 200
    res = _chunk_small(para, 150)
    multi = [c for c in res.chunks if "part_index" in c.metadata]
    assert len(multi) >= 1
    c = multi[0]
    assert c.metadata["part_index"] == 0
    assert c.metadata["part_count"] > 1
    assert "partial_code_block" not in c.metadata


# ---------------------------------------------------------------------------
# Limits and configuration
# ---------------------------------------------------------------------------

def test_exactly_at_chunk_limit_single_chunk():
    # Build prose that normalises to exactly max_chunk_chars.
    body = "a" * 1199  # + nothing; no trailing newline inside chunk slice
    res = _chunk_small(body, 1200)
    assert res.chunk_count == 1
    assert len(res.chunks[0].content) == 1199 or len(res.chunks[0].content) <= 1200


def test_chunk_count_limit_exceeded_raises():
    text = "\n\n".join(f"## S{i}\n\nshort {i}" for i in range(10))
    with pytest.raises(KnowledgeChunkLimitExceededError):
        _chunk(text, ChunkLimits(max_chunk_chars=1200, max_chunks_per_document=3))


def test_chunk_count_at_limit_ok():
    text = "# A\n\nx\n\n# B\n\ny\n"
    res = _chunk(text, ChunkLimits(max_chunks_per_document=2))
    assert res.chunk_count == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_chunk_chars": 0},
        {"max_chunk_chars": -1},
        {"max_chunk_chars": True},
        {"max_chunk_chars": "100"},
        {"max_chunk_chars": 1.5},
        {"max_chunks_per_document": 0},
        {"max_chunks_per_document": False},
        {"max_chunks_per_document": "x"},
    ],
)
def test_invalid_chunk_limits_rejected(kwargs):
    with pytest.raises(KnowledgeConfigurationError):
        ChunkLimits(**kwargs)


def test_very_small_chunk_size_still_works():
    res = _chunk_small("# T\n\nabc def ghi\n", 20)
    assert res.chunk_count >= 1
    assert all(len(c.content) <= 20 or len(c.content.split("\n")[0]) <= 20
               for c in res.chunks)


def test_large_document_many_sections():
    sections = []
    for i in range(30):
        sections.append(f"## Section {i}\n\n" + "content line. " * 20)
    res = _chunk("\n\n".join(sections))
    assert res.chunk_count > 10
    assert res.chunk_count <= 200
    assert all(len(c.content) <= 1200 for c in res.chunks)


# ---------------------------------------------------------------------------
# Provenance metadata
# ---------------------------------------------------------------------------

def test_metadata_required_fields():
    res = _chunk("# Doc\n\nbody\n")
    m = res.chunks[0].metadata
    assert m["heading_path"] == ["Doc"]
    assert m["start_line"] == 1
    assert m["end_line"] == 3
    assert m["chunker_version"] == CHUNKER_VERSION == 1


def test_line_numbers_are_one_based_source_lines():
    text = "# T\n\nline two\nline three\n\n# U\n\nlast\n"
    res = _chunk(text)
    lines = normalise_document(text).text.split("\n")
    for c in res.chunks:
        seg = "\n".join(lines[c.metadata["start_line"] - 1:c.metadata["end_line"]])
        # Chunk content is a contiguous slice; it must start within the
        # reported line range.
        assert c.content.split("\n")[0] in seg or seg.startswith(c.content.split("\n")[0])


def test_metadata_is_json_compatible():
    res = _chunk("# T\n\n```\ncode\n```\n\npara\n")
    for c in res.chunks:
        json.dumps(c.metadata)  # must not raise
        json.dumps(c.metadata, allow_nan=False)


def test_metadata_deterministic():
    text = "# A\n\ntext\n\n## B\n\n```\ncode\n```\n"
    r1 = _chunk(text)
    r2 = _chunk(text)
    assert [c.metadata for c in r1.chunks] == [c.metadata for c in r2.chunks]


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------

def test_repeated_calls_identical():
    text = "# A\n\npara " * 30 + "\n\n## B\n\n```\nx=1\n```\n"
    r1 = _chunk(text)
    r2 = _chunk(text)
    assert r1 == r2
    assert [c.content for c in r1.chunks] == [c.content for c in r2.chunks]
    assert [c.seq for c in r1.chunks] == [c.seq for c in r2.chunks]


def test_chunk_content_covers_all_nonblank_text():
    text = "# T\n\npara one.\n\n- a\n- b\n\n```\ncode\n```\n\n## U\n\npara two.\n"
    doc = normalise_document(text)
    res = chunk_document(doc)
    joined = "".join(c.content for c in res.chunks)
    # Every non-whitespace character of the document survives exactly once.
    assert "".join(joined.split()) == "".join(doc.text.split())


# ---------------------------------------------------------------------------
# Complete source reconstruction (29.3.2.1)
# ---------------------------------------------------------------------------

def _assert_reconstruction(text: str, limits: ChunkLimits | None = None):
    doc = normalise_document(text)
    res = chunk_document(doc, limits=limits or ChunkLimits())
    assert "".join(c.content for c in res.chunks) == doc.text
    assert res.total_chars == len(doc.text)
    return res


def test_reconstruction_multiple_paragraphs():
    _assert_reconstruction("para one.\n\npara two.\n\npara three.\n")


def test_reconstruction_multiple_headings():
    _assert_reconstruction(
        "# A\n\ntext a\n\n## B\n\ntext b\n\n### C\n\ntext c\n"
    )


def test_reconstruction_fenced_code():
    _assert_reconstruction(
        "intro\n\n```python\nx = 1\n\ty = 2\n```\n\noutro\n"
    )


def test_reconstruction_indented_code():
    _assert_reconstruction(
        "intro\n\n    x = 1\n    y = 2\n\n    z = 3\n\noutro\n"
    )


def test_reconstruction_mixed_document():
    text = (
        "# Runbook\n\n"
        "Intro paragraph.\n\n"
        "## Steps\n\n"
        "1. first\n2. second\n\n"
        "| col | val |\n| --- | --- |\n| a | 1 |\n\n"
        "```bash\necho hi\n```\n\n"
        "    indented = True\n\n"
        "Final notes.\n"
    )
    res = _assert_reconstruction(text)
    assert res.chunk_count >= 1


def test_reconstruction_oversized_prose():
    words = " ".join(f"word{i}" for i in range(400))
    _assert_reconstruction(words, ChunkLimits(max_chunk_chars=200))


def test_reconstruction_oversized_code():
    code = "\n".join(f"line_{i} = {i}" for i in range(200))
    _assert_reconstruction(
        f"# C\n\n```\n{code}\n```\n", ChunkLimits(max_chunk_chars=300)
    )


def test_reconstruction_small_limit():
    text = "# A\n\nshort para.\n\n## B\n\n```\nx=1\n```\n"
    _assert_reconstruction(text, ChunkLimits(max_chunk_chars=60))


def test_separator_gap_fits_in_chunk():
    # Blank separator between blocks is preserved inside a chunk.
    res = _chunk("alpha\n\nbeta\n")
    assert res.chunk_count == 1
    assert res.chunks[0].content == "alpha\n\nbeta\n"


def test_separator_gap_at_chunk_boundary():
    # Force a break so the gap lands on a chunk edge; still reconstructs.
    text = "aaaa bbbb\n\ncccc dddd\n\neeee ffff\n"
    res = _chunk_small(text, 20)
    assert "".join(c.content for c in res.chunks) == \
        normalise_document(text).text
    assert all(len(c.content) <= 20 for c in res.chunks)


def test_heading_starts_new_chunk_after_gap():
    text = "para text here\n\n# Heading\n\nmore text\n"
    res = _chunk(text)
    joined = "".join(c.content for c in res.chunks)
    assert joined == normalise_document(text).text
    # The heading chunk begins at (or with whitespace before) the heading.
    heading_chunk = next(c for c in res.chunks if "# Heading" in c.content)
    assert heading_chunk.content.lstrip("\n").startswith("# Heading")


def test_trailing_newline_preserved():
    res = _chunk("single line\n")
    assert res.chunks[-1].content.endswith("\n")


def test_leading_blank_lines_preserved():
    # Normaliser strips leading blank lines? Verify behaviour: leading
    # blanks before first block must still reconstruct if present.
    doc = normalise_document("\n\n# H\n\nbody\n")
    res = chunk_document(doc)
    assert "".join(c.content for c in res.chunks) == doc.text


# ---------------------------------------------------------------------------
# Indented code blocks (29.3.2.1)
# ---------------------------------------------------------------------------

def test_indented_code_block_recognised():
    res = _chunk("para\n\n    x = 1\n    y = 2\n\nafter\n")
    code_chunk = next(c for c in res.chunks if "x = 1" in c.content)
    assert "    x = 1" in code_chunk.content
    assert "    y = 2" in code_chunk.content


def test_indented_code_preserves_indentation():
    res = _chunk("    def f():\n        return 1\n")
    assert res.chunks[0].content == "    def f():\n        return 1\n"


def test_tab_indented_code_block():
    res = _chunk("intro\n\n\tindented = True\n\tafter\n")
    joined = "".join(c.content for c in res.chunks)
    assert "\tindented = True" in joined
    assert "\tafter" in joined


def test_indented_code_with_interior_blank_lines():
    text = "    a = 1\n\n    b = 2\n"
    res = _chunk(text)
    assert "".join(c.content for c in res.chunks) == \
        normalise_document(text).text
    assert "    a = 1" in res.chunks[0].content
    assert "    b = 2" in res.chunks[0].content


def test_indented_code_cannot_interrupt_paragraph():
    # CommonMark: an indented line directly after paragraph text is lazy
    # continuation, not a code block.
    text = "paragraph line\n    still paragraph\n\nnext para\n"
    res = _chunk(text)
    joined = "".join(c.content for c in res.chunks)
    assert joined == normalise_document(text).text
    assert "paragraph line\n    still paragraph" in joined


def test_indented_code_followed_by_paragraph():
    res = _chunk("    code_line\n\nparagraph after\n")
    joined = "".join(c.content for c in res.chunks)
    assert "    code_line" in joined
    assert "paragraph after" in joined


def test_indented_code_near_heading():
    res = _chunk("# H\n\n    code = 1\n\n## S\n\n    more = 2\n")
    joined = "".join(c.content for c in res.chunks)
    assert joined == normalise_document(
        "# H\n\n    code = 1\n\n## S\n\n    more = 2\n").text
    assert "    code = 1" in joined
    assert "    more = 2" in joined


def test_oversized_indented_code_splits_at_line_boundaries():
    code = "\n".join(f"    line_{i} = {i}" for i in range(100))
    res = _chunk_small(code, 200)
    assert res.chunk_count > 1
    assert all(len(c.content) <= 200 for c in res.chunks)
    assert "".join(c.content for c in res.chunks) == \
        normalise_document(code).text
    for c in res.chunks:
        meta = c.metadata
        # Every line inside an indented-code chunk keeps its indentation.
        for ln in c.content.split("\n"):
            if ln.strip():
                assert ln.startswith("    ") or ln == ""


def test_oversized_indented_code_partial_metadata():
    code = "\n".join(f"    line_{i} = {i}" for i in range(100))
    res = _chunk_small(code, 200)
    partial = [c for c in res.chunks if c.metadata.get("partial_code_block")]
    assert partial, "expected partial_code_block metadata on fragments"
    for c in partial:
        assert "part_index" in c.metadata
        assert "part_count" in c.metadata


def test_indented_code_deterministic():
    text = "intro\n\n    x = 1\n    y = 2\n\noutro\n"
    assert _chunk(text) == _chunk(text)


def test_mixed_indented_and_fenced_code():
    text = (
        "```\nfenced = 1\n```\n\n"
        "    indented = 2\n\n"
        "```\nfenced2 = 3\n```\n"
    )
    _assert_reconstruction(text)


def test_indented_code_line_numbers():
    text = "para\n\n    x = 1\n    y = 2\n"
    res = _chunk(text)
    for c in res.chunks:
        json.dumps(c.metadata, allow_nan=False)
        assert c.metadata["start_line"] >= 1
        assert c.metadata["end_line"] >= c.metadata["start_line"]
