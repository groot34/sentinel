"""Deterministic heading-aware chunking for normalised knowledge documents.

Pure Python, stdlib only. Consumes the :class:`NormalisedDocument` produced by
:func:`core.knowledge.normalise_document` — never raw input — so chunk content
is always a set of exact, non-overlapping slices of the canonical text.

Pipeline:

1. **Parse** the normalised text into line-addressed *blocks*: ATX headings,
   fenced code blocks (``` or ~~~), indented code blocks (>=4 leading spaces
   or a tab, per a CommonMark subset), and prose runs (paragraphs, lists,
   tables — contiguous non-blank lines). Each block records its character
   span and heading hierarchy.
2. **Split** oversized blocks with an *effective* limit of
   ``max_chunk_chars - _GAP_RESERVE``: prose prefers paragraph → sentence →
   line → whitespace → hard-character boundaries; code blocks (fenced or
   indented) split at line boundaries (hard-splitting only a single
   over-limit line). Nothing is dropped.
3. **Pack** pieces greedily into chunks under ``max_chunk_chars``. Chunk
   boundaries may fall anywhere inside the whitespace-only gaps between
   blocks; boundaries are chosen so the ordered chunks *tile* the whole
   document — ``"".join(c.content for c in chunks) == document.text``
   always holds. A boundary is forced whenever the heading path changes, so
   every chunk has one unambiguous ``heading_path`` and sections stay
   coherent.

The ``_GAP_RESERVE`` headroom exists because inter-block gaps (collapsed
blank runs, at most 3 characters after normalisation) must be assigned to a
neighbouring chunk to preserve the reconstruction invariant; reserving a
few characters per piece guarantees a piece plus its adjacent gap can
always fit, so ``max_chunk_chars`` is never exceeded — not even by
whitespace.

Chunk ``content`` is the exact source slice ``text[start:end]`` — Markdown
structure, code indentation and blank lines inside code blocks are preserved
byte-for-byte.

Oversized fenced code blocks are split into raw line-boundary fragments: the
first fragment naturally contains the opening fence and the last the closing
fence; middle fragments are bare code lines. Fragments are *never* given an
invented closing fence — metadata marks them ``partial_code_block`` with
``part_index``/``part_count`` so consumers know they are not complete blocks.

Determinism: identical ``NormalisedDocument.text`` + identical ``ChunkLimits``
produce identical chunks, sequence numbers and metadata. No timestamps, no
random IDs — persistent chunk IDs are derived later by the ingestion service
once source identity is known.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from core.knowledge.errors import (
    KnowledgeChunkLimitExceededError,
    KnowledgeEmptyDocumentError,
    KnowledgeInputError,
)
from core.knowledge.limits import DEFAULT_CHUNK_LIMITS, ChunkLimits
from core.knowledge.normalise import NormalisedDocument

#: Bump when chunking semantics change; stored in every chunk's metadata so
#: re-ingestion can detect stale chunks produced by an older chunker.
CHUNKER_VERSION = 1

#: Characters reserved per piece so a piece plus its adjacent inter-block
#: whitespace gap can always share a chunk without exceeding
#: ``max_chunk_chars``. Normalisation caps blank runs at two empty lines,
#: so a gap is at most 3 characters ("\n\n\n"); 8 leaves margin.
_GAP_RESERVE = 8

_ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*$)")
_SENTENCE_END = re.compile(r"[.!?…]+[\"'”’)\]]*[ \t]+")


# ---------------------------------------------------------------------------
# Public result types
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TextChunk:
    """One chunk of normalised document text with provenance metadata.

    This is *not* a ``core.domain.knowledge.KnowledgeChunk``: no embedding or
    token count exists yet — those are added by the ingestion service.
    ``metadata`` is JSON-compatible and validated-compatible with the strict
    rules in ``core.domain.knowledge``.
    """

    seq: int
    content: str
    metadata: Dict[str, Any]


@dataclass(frozen=True)
class ChunkedDocument:
    """Ordered result of :func:`chunk_document`."""

    chunks: Tuple[TextChunk, ...]
    chunk_count: int
    total_chars: int


# ---------------------------------------------------------------------------
# Internal block/piece model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Block:
    """A parsed document block covering whole lines ``[start_idx, end_idx]``."""

    kind: str  # 'heading' | 'code' | 'prose'
    start_idx: int  # 0-based line index, inclusive
    end_idx: int  # 0-based line index, inclusive
    cs: int  # char offset of first line start in normalised text
    ce: int  # char offset just past last line end
    heading_path: Tuple[str, ...]


@dataclass(frozen=True)
class _Piece:
    """A ≤ limit-sized slice of a block, ready for packing."""

    cs: int
    ce: int
    heading_path: Tuple[str, ...]
    block_id: int
    part_index: Optional[int]  # 0-based within its block, None if unsplit
    part_count: int  # 1 when unsplit
    code_partial: bool  # True when a fragment of a split code block


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def _fence_open(line: str) -> Tuple[str, int]:
    """Return ('`'|'~', run_length) if *line* opens a fenced code block.

    Mirrors the normaliser's fence interpretation (<=3 leading spaces, run of
    >=3 backticks or tildes, optional info string). Returns ``("", 0)`` for
    non-fence lines. The run length is kept so a closing fence must be at
    least as long as its opener, per CommonMark.
    """
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return "", 0
    for ch in ("`", "~"):
        if stripped.startswith(ch * 3):
            run = 0
            for c in stripped:
                if c == ch:
                    run += 1
                else:
                    break
            return ch, run
    return "", 0


def _fence_close(line: str, fence_char: str, min_len: int) -> bool:
    """True when *line* is a bare closing fence for *fence_char*.

    A closing fence has no info string: only a fence run at least as long as
    the opener plus whitespace.
    """
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return False
    run = 0
    for ch in stripped:
        if ch == fence_char:
            run += 1
        else:
            break
    return run >= max(3, min_len) and not stripped[run:].strip()


def _indent_cols(line: str) -> int:
    """Leading indentation width in columns.

    Spaces count 1; a tab advances to the next multiple of 4 (CommonMark
    tab stops). Only leading whitespace is measured.
    """
    col = 0
    for ch in line:
        if ch == " ":
            col += 1
        elif ch == "\t":
            col = (col // 4 + 1) * 4
        else:
            break
    return col


def _is_indented_code_start(line: str) -> bool:
    """True when *line* can begin an indented code block.

    CommonMark subset: >=4 columns of leading indentation (four spaces or
    a tab) followed by non-whitespace content. Callers must only invoke
    this at a block boundary — indented code cannot interrupt a paragraph,
    so prose runs keep consuming indented lines as lazy continuation.
    """
    return _indent_cols(line) >= 4 and bool(line.strip())


def _heading_match(line: str) -> Optional[Tuple[int, str]]:
    """Return (level, title) for an ATX heading line, else None."""
    m = _ATX_HEADING.match(line)
    if not m:
        return None
    level = len(m.group(1))
    title = (m.group(2) or "").strip()
    return level, title


def _parse_blocks(text: str) -> Tuple[List[_Block], List[int]]:
    """Split normalised text into blocks; also return per-line char offsets.

    ``line_offsets[i]`` is the char offset where line ``i`` (0-based) starts.
    """
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()  # single trailing newline produces a phantom empty line

    line_offsets: List[int] = []
    pos = 0
    for ln in lines:
        line_offsets.append(pos)
        pos += len(ln) + 1  # +1 for the '\n' separator

    blocks: List[_Block] = []
    stack: List[Tuple[int, str]] = []  # (level, title) heading stack
    i = 0
    n = len(lines)

    def _span(kind: str, start_idx: int, end_idx: int,
              path: Tuple[str, ...]) -> _Block:
        cs = line_offsets[start_idx]
        ce = line_offsets[end_idx] + len(lines[end_idx])
        return _Block(kind, start_idx, end_idx, cs, ce, path)

    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        heading = _heading_match(line)
        if heading is not None:
            level, title = heading
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, title))
            # The heading block's path includes itself so it packs with the
            # content that follows under the same hierarchy.
            blocks.append(_span("heading", i, i, tuple(t for _, t in stack)))
            i += 1
            continue

        fence_char, fence_len = _fence_open(line)
        if fence_char:
            j = i + 1
            while j < n and not _fence_close(lines[j], fence_char, fence_len):
                j += 1
            end_idx = j if j < n else n - 1  # unclosed fence: code to EOF
            blocks.append(_span("code", i, end_idx, tuple(t for _, t in stack)))
            i = end_idx + 1
            continue

        if _is_indented_code_start(line):
            # Indented code block: consecutive lines that are either
            # indented >=4 columns or blank. Interior blank lines stay in
            # the block; trailing blank lines are excluded and become
            # inter-block separator whitespace.
            j = i
            while j < n:
                l = lines[j]
                if not l.strip() or _indent_cols(l) >= 4:
                    j += 1
                else:
                    break
            end_idx = j
            while end_idx > i and not lines[end_idx - 1].strip():
                end_idx -= 1
            blocks.append(
                _span("code", i, end_idx - 1, tuple(t for _, t in stack))
            )
            i = end_idx
            continue

        # Prose run: contiguous non-blank lines that are not headings/fences.
        # Indented lines stay in the run — indented code cannot interrupt a
        # paragraph (CommonMark lazy continuation).
        j = i
        while j < n:
            l = lines[j]
            if not l.strip():
                break
            if _heading_match(l) is not None:
                break
            if _fence_open(l)[0]:
                break
            j += 1
        blocks.append(_span("prose", i, j - 1, tuple(t for _, t in stack)))
        i = j

    return blocks, line_offsets


# ---------------------------------------------------------------------------
# Oversized-block splitting
# ---------------------------------------------------------------------------

def _choose_prose_cut(text: str, limit: int) -> int:
    """Pick a split offset <= limit for oversized prose.

    Preference order: paragraph boundary, sentence boundary, line boundary,
    whitespace boundary, hard character cut. Always returns 1..limit.
    """
    window = text[: limit + 1]

    idx = window.rfind("\n\n")
    if idx >= 0:
        return idx + 2

    best = -1
    for m in _SENTENCE_END.finditer(window):
        if m.end() <= limit:
            best = m.end()
        else:
            break
    if best > 0:
        return best

    idx = window.rfind("\n")
    if idx >= 0:
        return idx + 1

    idx = window.rfind(" ")
    if idx >= 0:
        return idx + 1

    return limit


def _split_prose(text: str, limit: int) -> List[str]:
    """Split oversized prose into pieces of at most ``limit`` chars."""
    pieces: List[str] = []
    rest = text
    while len(rest) > limit:
        cut = _choose_prose_cut(rest, limit)
        pieces.append(rest[:cut])
        rest = rest[cut:]
    if rest:
        pieces.append(rest)
    return pieces


def _split_code(text: str, limit: int) -> List[str]:
    """Split oversized code-block text at line boundaries.

    A single line longer than ``limit`` is hard-split at character boundaries
    as a last resort. Piece texts are exact substrings of ``text``.
    """
    lines = text.split("\n")
    pieces: List[str] = []
    cur: List[str] = []

    def _flush() -> None:
        if cur:
            pieces.append("\n".join(cur))
            cur.clear()

    for ln in lines:
        trial = "\n".join(cur + [ln]) if cur else ln
        if len(trial) <= limit:
            cur.append(ln)
            continue
        _flush()
        if len(ln) <= limit:
            cur.append(ln)
            continue
        # Single over-limit line: hard-split; the tail may still join later
        # lines if it fits, keeping pieces contiguous substrings of `text`.
        s = ln
        while len(s) > limit:
            pieces.append(s[:limit])
            s = s[limit:]
        if s:
            cur.append(s)
    _flush()
    return pieces


def _block_pieces(
    text: str,
    block: _Block,
    block_id: int,
    limit: int,
) -> List[_Piece]:
    """Yield packable pieces for one block, splitting when oversized."""
    block_text = text[block.cs : block.ce]
    if len(block_text) <= limit:
        return [
            _Piece(block.cs, block.ce, block.heading_path, block_id,
                   None, 1, False)
        ]

    if block.kind == "code":
        parts = _split_code(block_text, limit)
        code_partial = len(parts) > 1
    else:
        # 'prose' and oversized single-line 'heading' blocks share the
        # prose splitter.
        parts = _split_prose(block_text, limit)
        code_partial = False

    pieces: List[_Piece] = []
    cursor = block.cs
    multi = len(parts) > 1
    for idx, part in enumerate(parts):
        if not part:
            continue  # defensive: never emit an empty piece
        pos = text.find(part, cursor)
        if pos < 0:  # pragma: no cover - pieces are exact substrings by construction
            raise KnowledgeInputError("Internal chunking error: piece not found")
        pieces.append(
            _Piece(
                pos,
                pos + len(part),
                block.heading_path,
                block_id,
                idx if multi else None,
                len(parts),
                code_partial,
            )
        )
        cursor = pos + len(part)
    return pieces


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def chunk_document(
    document: NormalisedDocument,
    limits: ChunkLimits = DEFAULT_CHUNK_LIMITS,
) -> ChunkedDocument:
    """Chunk a normalised document into ordered, provenance-tagged pieces.

    Args:
        document: Output of :func:`normalise_document`. Raw strings/bytes are
            rejected — normalisation (and therefore hashing) must happen first.
        limits: :class:`ChunkLimits`; defaults apply when omitted.

    Returns:
        :class:`ChunkedDocument` with zero-based ``seq`` ordering.

    Raises:
        KnowledgeInputError: ``document`` is not a ``NormalisedDocument``.
        KnowledgeEmptyDocumentError: Document text is empty/whitespace-only.
        KnowledgeConfigurationError: Invalid ``limits``.
        KnowledgeChunkLimitExceededError: Chunk count would exceed
            ``max_chunks_per_document`` (never truncates silently).
    """
    if not isinstance(document, NormalisedDocument):
        raise KnowledgeInputError(
            f"chunk_document expects a NormalisedDocument, "
            f"got {type(document).__name__}"
        )
    text = document.text
    if not text or not text.strip():
        raise KnowledgeEmptyDocumentError("Document text is empty")

    blocks, line_offsets = _parse_blocks(text)

    # Flatten blocks into pieces, splitting oversized ones. Pieces are cut
    # at ``max_chunk_chars - _GAP_RESERVE`` so a piece plus its adjacent
    # inter-block whitespace gap always fits inside a chunk.
    split_limit = max(1, limits.max_chunk_chars - _GAP_RESERVE)
    all_pieces: List[_Piece] = []
    for block_id, block in enumerate(blocks):
        all_pieces.extend(_block_pieces(text, block, block_id, split_limit))

    # Pack pieces into chunks as an exact tiling of text[0:len(text)]:
    # chunk boundaries fall at piece edges or inside the whitespace-only
    # gaps between blocks, never inside a piece, so
    # "".join(c.content for c in chunks) == text always holds. A boundary
    # is forced on heading-path changes; a chunk never exceeds
    # max_chunk_chars.
    total_len = len(text)
    m = len(all_pieces)
    ranges: List[Tuple[int, int, Tuple[str, ...], List[_Piece]]] = []
    s = 0  # current chunk start; first chunk absorbs leading blank gap
    i = 0
    while i < m:
        path = all_pieces[i].heading_path
        end = s
        j = i
        while j < m and all_pieces[j].heading_path == path:
            piece = all_pieces[j]
            max_end = all_pieces[j + 1].cs if j + 1 < m else total_len
            if j == m - 1:
                # Last piece: accept only if the whole remainder (piece +
                # trailing separator newline) fits, so no stray whitespace
                # is left uncovered.
                if total_len - s > limits.max_chunk_chars:
                    break
                e = total_len
            else:
                e = min(max_end, s + limits.max_chunk_chars)
            if e < piece.ce:
                break
            end = e
            j += 1
        if j == i:
            # Defensive: unreachable given _GAP_RESERVE, but never emit an
            # empty chunk or loop forever.
            end = min(all_pieces[i].ce, s + limits.max_chunk_chars)
            if end <= s:
                end = all_pieces[i].ce
            j = i + 1
        ranges.append((s, end, path, all_pieces[i:j]))
        s = end
        i = j
    if s < total_len and ranges:
        # Defensive: trailing whitespace not covered (unreachable with
        # _GAP_RESERVE) — attach it to the last chunk.
        cs0, _, p0, pcs0 = ranges[-1]
        ranges[-1] = (cs0, total_len, p0, pcs0)

    if len(ranges) > limits.max_chunks_per_document:
        raise KnowledgeChunkLimitExceededError(
            f"Document produces {len(ranges)} chunks, exceeding "
            f"max_chunks_per_document={limits.max_chunks_per_document}; "
            "split the source document instead of truncating"
        )

    chunks: List[TextChunk] = []
    for seq, (cs, ce, path, pieces) in enumerate(ranges):
        content = text[cs:ce]
        # bisect_right returns the 1-based line number directly: line_offsets
        # are 0-based char offsets, and an offset inside line k yields k+1.
        metadata: Dict[str, Any] = {
            "heading_path": list(path),
            "start_line": bisect.bisect_right(line_offsets, cs),
            "end_line": bisect.bisect_right(line_offsets, ce - 1),
            "chunker_version": CHUNKER_VERSION,
        }

        # Part metadata only when every piece in the chunk comes from the same
        # oversized block — a mixed chunk has no single meaningful part index.
        first = pieces[0]
        if (
            first.part_index is not None
            and all(p.block_id == first.block_id for p in pieces)
        ):
            metadata["part_index"] = first.part_index
            metadata["part_count"] = first.part_count
            if first.code_partial:
                metadata["partial_code_block"] = True

        chunks.append(TextChunk(seq=seq, content=content, metadata=metadata))

    return ChunkedDocument(
        chunks=tuple(chunks),
        chunk_count=len(chunks),
        total_chars=sum(len(c.content) for c in chunks),
    )


__all__ = [
    "CHUNKER_VERSION",
    "ChunkedDocument",
    "TextChunk",
    "chunk_document",
]
