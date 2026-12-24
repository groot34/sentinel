"""Unit tests for eval/retrieval_metrics.py — pure functions, no DB."""

from __future__ import annotations

from types import SimpleNamespace

from eval.retrieval_metrics import (
    dedupe_ranked_by_key,
    dedupe_uris_by_source,
    query_metrics,
)


def _cand(source_id, uri, rank_note=""):
    return SimpleNamespace(source_id=source_id, uri=uri, rank_note=rank_note)


class TestDedupeRankedByKey:
    def test_keeps_first_occurrence_per_key(self):
        items = ["a1", "b1", "a2", "c1", "b2"]
        out = dedupe_ranked_by_key(items, key=lambda s: s[0])
        assert out == ["a1", "b1", "c1"]

    def test_preserves_order(self):
        items = [(2, "x"), (1, "y"), (2, "z")]
        out = dedupe_ranked_by_key(items, key=lambda t: t[0])
        assert out == [(2, "x"), (1, "y")]

    def test_none_key_items_are_kept(self):
        # Missing identity must not silently drop evidence.
        items = [None, "a", None]
        out = dedupe_ranked_by_key(items, key=lambda s: s)
        assert out == [None, "a", None]

    def test_empty_input(self):
        assert dedupe_ranked_by_key([], key=lambda s: s) == []


class TestDedupeUrisBySource:
    def test_multi_chunk_source_counts_once(self):
        cands = [
            _cand("s1", "runbooks/a.md"),
            _cand("s1", "runbooks/a.md"),  # second chunk, same source
            _cand("s2", "docs/b.md"),
            _cand("s1", "runbooks/a.md"),  # third chunk
        ]
        assert dedupe_uris_by_source(cands) == ["runbooks/a.md", "docs/b.md"]

    def test_missing_source_id_falls_back_to_uri(self):
        cands = [
            _cand(None, "docs/x.md"),
            _cand("", "docs/x.md"),   # empty source_id -> uri fallback
            _cand("s9", "docs/y.md"),
        ]
        assert dedupe_uris_by_source(cands) == ["docs/x.md", "docs/y.md"]

    def test_distinct_sources_same_uri_stay_separate(self):
        # Same URI under different source_ids are distinct records.
        cands = [_cand("s1", "docs/x.md"), _cand("s2", "docs/x.md")]
        assert dedupe_uris_by_source(cands) == ["docs/x.md", "docs/x.md"]


class TestSourceLevelMetricEffect:
    def test_duplicate_chunks_cannot_fill_topk(self):
        # rel has one relevant source; three chunks of it plus one
        # irrelevant source. Chunk-level would score 3 hits; source-level
        # must score exactly 1.
        rel = {"docs/relevant.md": 2}
        chunk_level = ["docs/relevant.md"] * 3 + ["docs/other.md"]
        source_level = dedupe_uris_by_source(
            [_cand("s1", "docs/relevant.md")] * 3
            + [_cand("s2", "docs/other.md")]
        )
        assert query_metrics(chunk_level, rel, 5)["p@k"] == 3 / 5
        assert query_metrics(source_level, rel, 5)["p@k"] == 1 / 5
        assert query_metrics(source_level, rel, 5)["r@k"] == 1.0
