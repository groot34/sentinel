"""Domain model tests for core.domain.knowledge (Mission 29.1.1 corrections).

Offline unit tests — no database required.
"""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from core.domain.knowledge import (
    EMBEDDING_DIMENSIONS,
    KnowledgeChunk,
    KnowledgeSource,
)

VALID_EMBEDDING = [0.01] * EMBEDDING_DIMENSIONS
VALID_HASH = "a" * 64


def _source(**overrides):
    base = dict(
        source_id="ksrc_test1",
        owner_user_id="user_a",
        source_type="runbook",
        uri="runbooks/db-outage.md",
        content_hash=VALID_HASH,
    )
    base.update(overrides)
    return KnowledgeSource(**base)


def _chunk(**overrides):
    base = dict(
        chunk_id="kchk_test1",
        source_id="ksrc_test1",
        owner_user_id="user_a",
        seq=0,
        content="restart the connection pool",
        embedding=list(VALID_EMBEDDING),
    )
    base.update(overrides)
    return KnowledgeChunk(**base)


class TestKnowledgeChunkEmbedding:
    def test_valid_384_dim_embedding_accepted(self):
        chunk = _chunk()
        assert chunk.embedding == VALID_EMBEDDING
        assert len(chunk.embedding) == EMBEDDING_DIMENSIONS

    def test_missing_embedding_rejected(self):
        with pytest.raises(ValidationError):
            _chunk(embedding=None)
        # And the field has no default — omitting it entirely also fails.
        with pytest.raises(ValidationError):
            KnowledgeChunk(
                chunk_id="kchk_x",
                source_id="ksrc_x",
                owner_user_id="user_a",
                seq=0,
                content="text",
            )

    def test_wrong_dimensions_rejected(self):
        with pytest.raises(ValidationError, match="384"):
            _chunk(embedding=[0.1] * 383)
        with pytest.raises(ValidationError, match="384"):
            _chunk(embedding=[0.1] * 385)
        with pytest.raises(ValidationError):
            _chunk(embedding=[])

    def test_non_numeric_embedding_rejected(self):
        # Unparseable values are rejected — by pydantic's float parsing or the
        # model validator; either way no invalid embedding is persisted.
        bad = list(VALID_EMBEDDING)
        bad[7] = "not-a-number"
        with pytest.raises(ValidationError):
            _chunk(embedding=bad)
        bad2 = list(VALID_EMBEDDING)
        bad2[3] = None
        with pytest.raises(ValidationError):
            _chunk(embedding=bad2)

    def test_non_finite_embedding_rejected(self):
        for bad_value in (math.nan, math.inf, -math.inf):
            bad = list(VALID_EMBEDDING)
            bad[10] = bad_value
            with pytest.raises(ValidationError, match="must be finite"):
                _chunk(embedding=bad)

    def test_embedding_normalised_to_float(self):
        chunk = _chunk(embedding=[1] * EMBEDDING_DIMENSIONS)
        assert all(isinstance(x, float) for x in chunk.embedding)


class TestKnowledgeMetadataValidation:
    def test_nested_json_metadata_accepted(self):
        meta = {
            "commit_sha": "abc123",
            "nested": {"list": [1, 2.5, True, None, {"deep": "x"}]},
            "flag": False,
        }
        source = _source(metadata=meta)
        assert source.metadata == meta
        chunk = _chunk(metadata=meta)
        assert chunk.metadata == meta

    def test_default_metadata_is_empty_dict(self):
        assert _source().metadata == {}
        assert _chunk().metadata == {}

    def test_unsupported_object_rejected_not_stringified(self):
        class Custom:
            def __str__(self):
                return "should-not-be-used"

        with pytest.raises(ValidationError, match="non-JSON"):
            _source(metadata={"obj": Custom()})
        with pytest.raises(ValidationError, match="non-JSON"):
            _chunk(metadata={"items": [Custom()]})
        with pytest.raises(ValidationError, match="non-JSON"):
            _source(metadata={"when": object()})

    def test_non_string_keys_rejected(self):
        # pydantic's Dict[str, Any] rejects non-string keys before the custom
        # validator runs — non-JSON-shaped metadata can never be stored.
        with pytest.raises(ValidationError):
            _source(metadata={1: "x"})

    def test_non_finite_float_rejected(self):
        with pytest.raises(ValidationError, match="non-finite"):
            _source(metadata={"score": math.nan})
        with pytest.raises(ValidationError, match="non-finite"):
            _chunk(metadata={"vals": [math.inf]})

    def test_non_dict_metadata_rejected(self):
        with pytest.raises(ValidationError):
            _source(metadata=["not", "a", "dict"])
        with pytest.raises(ValidationError):
            _chunk(metadata="string")

    def test_oversized_metadata_rejected(self):
        big = {"blob": "x" * (70 * 1024)}
        with pytest.raises(ValidationError, match="64 KiB"):
            _source(metadata=big)
        with pytest.raises(ValidationError, match="64 KiB"):
            _chunk(metadata=big)

    def test_size_limit_uses_actual_json_size(self):
        # Multi-byte characters count by UTF-8 bytes, not character length.
        meta = {"text": "é" * 40_000}  # ~80 KiB UTF-8, 40k chars
        with pytest.raises(ValidationError, match="64 KiB"):
            _source(metadata=meta)


class TestKnowledgeSourceBasics:
    def test_valid_source(self):
        s = _source()
        assert s.source_id == "ksrc_test1"
        assert s.status == "active"

    def test_invalid_source_type_rejected(self):
        with pytest.raises(ValidationError):
            _source(source_type="evil")

    def test_invalid_content_hash_rejected(self):
        with pytest.raises(ValidationError):
            _source(content_hash="not-a-hash")
        with pytest.raises(ValidationError):
            _source(content_hash="A" * 64)  # uppercase rejected
