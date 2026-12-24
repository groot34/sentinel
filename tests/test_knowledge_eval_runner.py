"""Unit tests for eval/knowledge_eval.py runner mechanics (Mission 29.7.x).

These tests NEVER download FastEmbed, NEVER call the real model and NEVER
touch PostgreSQL. They inject the synthetic ``GeometryEmbedder`` and the
in-memory retrieval store to verify runner mechanics, JSON output and
safety guards only. The real-model baseline is produced exclusively by
``python -m eval.knowledge_eval`` against live PG + the model cache.
"""

from __future__ import annotations

import json

import pytest

import eval.knowledge_eval as ke
from core.domain.knowledge import EMBEDDING_DIMENSIONS
from core.embeddings.base import BaseEmbeddingProvider
from eval.knowledge.dataset import load_dataset
from tests.test_knowledge_retrieval_eval import (
    GeometryEmbedder,
    InMemoryRetrievalStore,
)

OWNERS = {"user_a": "eval_test_a", "user_b": "eval_test_b"}
V1 = load_dataset("v1")


class _FakeFastEmbedProvider(BaseEmbeddingProvider):
    """Provider that *imitates* the fastembed identity — must NOT be able
    to label an artifact as a real FastEmbed run (isinstance guard)."""

    @property
    def provider_name(self) -> str:
        return "fastembed"

    @property
    def dimensions(self) -> int:
        return EMBEDDING_DIMENSIONS

    @property
    def model_name(self) -> str:
        return "BAAI/bge-small-en-v1.5"

    @property
    def device(self) -> str:
        return "cpu"

    def _embed_batch(self, texts):
        return [[0.1] * EMBEDDING_DIMENSIONS for _ in texts]


class _StubOnnxModel:
    """Minimal stand-in for fastembed.TextEmbedding (no model load)."""

    def embed(self, texts):
        return [[0.05 * (i + 1)] * EMBEDDING_DIMENSIONS for i, _ in enumerate(texts)]

    def token_count(self, text):
        return max(1, len(text) // 4)


def _real_provider_with_stub():
    """Genuine FastEmbedProvider instance with injected stub backend —
    exercises the real-label path without loading ONNX."""
    from core.embeddings.fastembed_provider import FastEmbedProvider

    return FastEmbedProvider(model_instance=_StubOnnxModel())


@pytest.fixture()
def store():
    return InMemoryRetrievalStore()


@pytest.fixture()
def embedder():
    return GeometryEmbedder()


#: Retrieval arms reported per query: chunk-level (original metric
#: semantics) plus source-level (deduplicated by source_id).
ARMS = (
    "semantic", "keyword", "hybrid",
    "semantic_src", "keyword_src", "hybrid_src",
)


def _set_status(store):
    """Flip source status on the in-memory store, keyed by source_id.

    Lookup is lazy so it works when called after ingestion."""
    def _set(owner, source_id, status):
        for key, src in store.sources.items():
            if src.source_id == source_id:
                store.sources[key] = src.model_copy(
                    update={"status": status}
                )
                return
        raise AssertionError(f"unknown source_id {source_id}")

    return _set


# ---------------------------------------------------------------------------
# run_eval mechanics
# ---------------------------------------------------------------------------

class TestRunEval:
    def test_runs_all_arms_and_maps_owners(self, store, embedder):
        payload = ke.run_eval(
            store, embedder, OWNERS, V1, set_status=_set_status(store)
        )
        assert payload["counts"]["queries"] == len(V1.queries)
        assert payload["counts"]["documents"] == len(V1.documents)
        assert payload["counts"]["k"] == 5
        assert set(payload["aggregate"]) == set(ARMS)
        for row in payload["per_query"]:
            for arm in ARMS:
                assert f"{arm}_uris" in row
                assert f"{arm}_metrics" in row
        for arm in payload["aggregate"].values():
            assert 0.0 <= arm["p@k"] <= 1.0
            assert 0.0 <= arm["ndcg@k"] <= 1.0
        assert len(payload["per_query"]) == len(V1.queries)

    def test_v2_dataset_runs(self, store, embedder):
        v2 = load_dataset("v2")
        payload = ke.run_eval(
            store, embedder, OWNERS, v2, set_status=_set_status(store)
        )
        assert payload["dataset_info"]["name"] == "sentinel-knowledge-eval-v2"
        assert payload["counts"]["documents"] == len(v2.documents)
        assert payload["counts"]["queries"] == len(v2.queries)
        assert payload["expected_empty"]["queries"] > 0
        # v2 rows carry query ids
        assert all("query_id" in r for r in payload["per_query"])

    def test_eval_sources_cover_corpus_with_prefixed_uris(self, store, embedder):
        payload = ke.run_eval(store, embedder, OWNERS, V1)
        refs = payload["eval_sources"]
        assert len(refs) == len(V1.documents)
        for evald, ref in refs.items():
            assert evald.startswith(ke.DEFAULT_URI_PREFIX)
            assert ref["owner"] in OWNERS.values()
            assert ref["source_id"]
        assert {r["owner"] for r in refs.values()} == set(OWNERS.values())

    def test_hit_uris_stripped_of_prefix(self, store, embedder):
        payload = ke.run_eval(store, embedder, OWNERS, V1)
        for row in payload["per_query"]:
            for arm in ARMS:
                for uri in row[f"{arm}_uris"]:
                    assert not uri.startswith(ke.DEFAULT_URI_PREFIX)

    def test_status_flip_excludes_stale_deleted(self, store, embedder):
        payload = ke.run_eval(
            store, embedder, OWNERS, V1, set_status=_set_status(store)
        )
        for row in payload["per_query"]:
            for arm in ARMS:
                assert "docs/stale-source.md" not in row[f"{arm}_uris"]
                assert "docs/deleted-source.md" not in row[f"{arm}_uris"]

    def test_v2_stale_deleted_excluded(self, store, embedder):
        v2 = load_dataset("v2")
        stale_uris = {d.uri for d in v2.documents if d.status != "active"}
        payload = ke.run_eval(
            store, embedder, OWNERS, v2,
            uri_prefix="eval-v2/", set_status=_set_status(store),
        )
        for row in payload["per_query"]:
            for arm in ARMS:
                for uri in row[f"{arm}_uris"]:
                    assert uri not in stale_uris

    def test_query_owner_isolation(self, store, embedder):
        """user_b's runbook must never appear in user_a's results."""
        payload = ke.run_eval(store, embedder, OWNERS, V1)
        for row in payload["per_query"]:
            for arm in ARMS:
                assert "runbooks/db-failover-b.md" not in row[f"{arm}_uris"]

    def test_v2_cross_owner_isolation(self, store, embedder):
        v2 = load_dataset("v2")
        b_uris = {d.uri for d in v2.documents if d.owner == "user_b"}
        payload = ke.run_eval(
            store, embedder, OWNERS, v2,
            uri_prefix="eval-v2/", set_status=_set_status(store),
        )
        for row in payload["per_query"]:
            for arm in ARMS:
                for uri in row[f"{arm}_uris"]:
                    assert uri not in b_uris

    def test_expected_empty_summary(self, store, embedder):
        payload = ke.run_eval(
            store, embedder, OWNERS, V1, set_status=_set_status(store)
        )
        es = payload["expected_empty"]
        assert es["queries"] == 1  # v1 has one no-answer query
        assert "hybrid_returned_relevant" in es

    def test_latency_fields_present(self, store, embedder):
        payload = ke.run_eval(store, embedder, OWNERS, V1)
        lat = payload["latency"]
        assert lat["ingest_total_ms"] >= 0
        assert len(lat["ingest_per_doc_ms"]) == len(V1.documents)
        assert len(lat["embed_calls_ms"]) >= len(V1.documents)
        for row in payload["per_query"]:
            for key in ("embed_query_ms", "semantic_search_ms",
                        "keyword_search_ms", "hybrid_search_ms"):
                assert row[key] >= 0

    def test_missing_owner_mapping_rejected(self, store, embedder):
        with pytest.raises(ke.KnowledgeEvalError):
            ke.run_eval(store, embedder, {"user_b": "only_b"}, V1)

    def test_embedder_restored_after_run(self, store, embedder):
        original = embedder.embed
        ke.run_eval(store, embedder, OWNERS, V1)
        assert embedder.embed == original


# ---------------------------------------------------------------------------
# Artifact building / serialisation / provider spoof guard
# ---------------------------------------------------------------------------

class TestArtifact:
    def _payload(self, store, embedder, dataset=V1):
        return ke.run_eval(store, embedder, OWNERS, dataset)

    def test_synthetic_provider_not_labelled_real(self, store, embedder):
        artifact = ke.build_artifact(
            self._payload(store, embedder), embedder,
            store_description="in-memory-test",
        )
        assert artifact["real_fastembed"] is False
        assert artifact["evaluation_kind"] == "non-production-embedder"
        assert artifact["model"]["provider"] == "geometry"

    def test_spoofed_fastembed_identity_not_labelled_real(self, store):
        """A fake provider imitating provider_name/model_name/device must
        NOT produce real_fastembed=true."""
        provider = _FakeFastEmbedProvider()
        payload = ke.run_eval(store, provider, OWNERS, V1)
        artifact = ke.build_artifact(
            payload, provider, store_description="in-memory-test"
        )
        assert artifact["real_fastembed"] is False
        assert artifact["evaluation_kind"] == "non-production-embedder"

    def test_genuine_provider_class_labelled_real(self, store):
        """A real FastEmbedProvider (stub backend, no ONNX load) IS labelled
        real — isinstance is the guard, not attributes."""
        provider = _real_provider_with_stub()
        payload = ke.run_eval(store, provider, OWNERS, V1)
        artifact = ke.build_artifact(
            payload, provider, store_description="in-memory-test"
        )
        assert artifact["real_fastembed"] is True
        assert artifact["evaluation_kind"] == "real-fastembed"
        assert artifact["model"]["provider"] == "fastembed"

    def test_artifact_has_required_sections(self, store, embedder):
        artifact = ke.build_artifact(
            self._payload(store, embedder, load_dataset("v2")), embedder,
            store_description="postgresql-pgvector", dataset_tag="v2",
        )
        for key in ("artifact", "eval_version", "dataset", "dataset_info",
                    "run_at", "model", "store", "retrieval_config", "corpus",
                    "aggregate", "per_query", "latency", "counts",
                    "real_fastembed", "expected_empty"):
            assert key in artifact
        assert artifact["dataset"] == "v2"
        assert artifact["dataset_info"]["version"] == "2.0.0"
        assert artifact["retrieval_config"]["rrf_k"] == 60
        assert artifact["retrieval_config"]["semantic_candidates"] == 50
        blob = json.dumps(artifact)
        assert "postgresql://" not in blob
        assert "password" not in blob.lower()
        assert "embedding_vector" not in blob

    def test_dataset_metadata_recorded(self, store, embedder):
        v2 = load_dataset("v2")
        artifact = ke.build_artifact(
            self._payload(store, embedder, v2), embedder,
            store_description="x", dataset_tag="v2",
        )
        assert artifact["dataset"] == "v2"
        assert artifact["dataset_info"]["name"] == "sentinel-knowledge-eval-v2"
        assert artifact["dataset_info"]["synthetic"] is True
        assert artifact["dataset_info"]["review_status"] == "pending-human-review"
        assert artifact["counts"]["documents"] == len(v2.documents)
        assert artifact["expected_empty"]["queries"] == sum(
            1 for q in v2.queries if q.expected_empty
        )

    def test_eval_sources_not_in_artifact(self, store, embedder):
        artifact = ke.build_artifact(
            self._payload(store, embedder), embedder,
            store_description="x",
        )
        assert "eval_sources" not in artifact
        assert "source_id" not in json.dumps(artifact["per_query"])

    def test_json_roundtrip(self, store, embedder, tmp_path):
        artifact = ke.build_artifact(
            self._payload(store, embedder), embedder, store_description="x"
        )
        out = ke.write_artifact(tmp_path / "run.json", artifact)
        loaded = json.loads(out.read_text(encoding="utf-8"))
        assert loaded["artifact"] == "sentinel-knowledge-retrieval-eval"
        assert loaded["aggregate"]["hybrid"]["ndcg@k"] >= 0


class TestWriteArtifact:
    def test_refuses_overwrite_without_flag(self, tmp_path):
        p = tmp_path / "a.json"
        ke.write_artifact(p, {"x": 1})
        with pytest.raises(ke.KnowledgeEvalError):
            ke.write_artifact(p, {"x": 2})

    def test_overwrite_with_flag(self, tmp_path):
        p = tmp_path / "a.json"
        ke.write_artifact(p, {"x": 1})
        ke.write_artifact(p, {"x": 2}, overwrite=True)
        assert json.loads(p.read_text())["x"] == 2

    def test_default_path_timestamped_unique_and_tagged(self):
        p1 = ke.artifact_path(dataset="v2")
        p2 = ke.artifact_path(dataset="v2")
        assert p1 != p2
        assert p1.parent == ke.RESULTS_DIR
        assert "v2" in p1.name
        assert p1.suffix == ".json"

    def test_explicit_output_path_respected(self, tmp_path):
        p = ke.artifact_path(str(tmp_path / "custom.json"))
        assert p == tmp_path / "custom.json"


# ---------------------------------------------------------------------------
# Failure behaviour
# ---------------------------------------------------------------------------

class TestFailures:
    def test_missing_db_env_var(self, monkeypatch):
        monkeypatch.delenv("SENTINEL_DATABASE_URL", raising=False)
        with pytest.raises(ke.KnowledgeEvalError, match="SENTINEL_DATABASE_URL"):
            ke._store_from_env("SENTINEL_DATABASE_URL")

    def test_unreachable_db_clear_error(self, monkeypatch):
        monkeypatch.setenv(
            "SENTINEL_DATABASE_URL", "postgresql://invalid invalid"
        )
        with pytest.raises(ke.KnowledgeEvalError, match="Cannot connect"):
            ke._store_from_env("SENTINEL_DATABASE_URL")

    def test_main_returns_2_without_db(self, monkeypatch, capsys):
        """PG unavailable → exit code 2 with actionable stderr."""
        monkeypatch.setattr(ke, "_build_embedder",
                            lambda allow: GeometryEmbedder())
        monkeypatch.delenv("SENTINEL_DATABASE_URL", raising=False)
        rc = ke.main(["--output", "x.json"])
        assert rc == 2
        assert "SENTINEL_DATABASE_URL" in capsys.readouterr().err

    def test_main_bad_dataset_rejected(self, monkeypatch):
        """Unknown --dataset value → argparse SystemExit(2)."""
        monkeypatch.setattr(ke, "_build_embedder",
                            lambda allow: GeometryEmbedder())
        monkeypatch.setattr(ke, "_store_from_env",
                            lambda v: InMemoryRetrievalStore())
        with pytest.raises(SystemExit) as exc:
            ke.main(["--dataset", "v99"])
        assert exc.value.code == 2

    def test_main_end_to_end_fake_infra(self, monkeypatch, tmp_path):
        """Full main() path with injected fake store/embedder — mechanics
        only; this is NOT the real-model baseline."""
        store = InMemoryRetrievalStore()
        monkeypatch.setattr(ke, "_build_embedder",
                            lambda allow: GeometryEmbedder())
        monkeypatch.setattr(ke, "_store_from_env", lambda v: store)
        monkeypatch.setattr(ke, "_prepare_owner", lambda s, o: False)
        monkeypatch.setattr(ke, "_pg_set_status", lambda s: _set_status(store))
        monkeypatch.setattr(ke, "_cleanup", lambda *a, **k: None)
        out = tmp_path / "baseline.json"
        rc = ke.main(["--dataset", "v2", "--output", str(out)])
        assert rc == 0
        artifact = json.loads(out.read_text())
        assert artifact["real_fastembed"] is False
        assert artifact["evaluation_kind"] == "non-production-embedder"
        assert artifact["dataset"] == "v2"
        v2 = load_dataset("v2")
        assert artifact["counts"]["queries"] == len(v2.queries)
        assert artifact["counts"]["documents"] == len(v2.documents)
