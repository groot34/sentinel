"""Validation tests for eval/knowledge datasets (v1 + v2)."""

from __future__ import annotations

import json

import pytest

from eval.knowledge import dataset as ds_mod
from eval.knowledge.dataset import (
    DatasetError,
    EvalDataset,
    EvalDocument,
    EvalQuery,
    available_datasets,
    load_dataset,
    validate_dataset,
)


class TestV1Dataset:
    def test_loads_and_validates(self):
        ds = load_dataset("v1")
        assert ds.name == "sentinel-knowledge-eval-v1"
        assert len(ds.documents) == 13
        assert len(ds.queries) == 10
        assert sum(1 for q in ds.queries if q.expected_empty) == 1

    def test_stale_deleted_marked(self):
        ds = load_dataset("v1")
        statuses = {d.uri: d.status for d in ds.documents}
        assert statuses["docs/stale-source.md"] == "stale"
        assert statuses["docs/deleted-source.md"] == "deleted"


class TestV2Dataset:
    @pytest.fixture(scope="class")
    def ds(self):
        return load_dataset("v2")

    def test_counts(self, ds):
        assert len(ds.documents) == 58
        assert len(ds.queries) == 36

    def test_owner_distribution(self, ds):
        owners = {}
        for d in ds.documents:
            owners[d.owner] = owners.get(d.owner, 0) + 1
        assert owners["user_a"] == 52
        assert owners["user_b"] == 6

    def test_source_type_mix(self, ds):
        types = {d.source_type for d in ds.documents}
        assert types == {"doc", "runbook", "github_doc"}
        assert any(d.source_type == "github_doc" for d in ds.documents)

    def test_status_mix(self, ds):
        statuses = {}
        for d in ds.documents:
            statuses[d.status] = statuses.get(d.status, 0) + 1
        assert statuses["active"] > 40
        assert statuses["stale"] == 3
        assert statuses["deleted"] == 3

    def test_expected_empty_queries(self, ds):
        empties = [q for q in ds.queries if q.expected_empty]
        assert len(empties) >= 5
        for q in empties:
            assert not any(g > 0 for g in q.qrels.values())

    def test_grade_distribution(self, ds):
        grades = {}
        for q in ds.queries:
            for g in q.qrels.values():
                grades[g] = grades.get(g, 0) + 1
        assert grades.get(2, 0) > 0
        assert grades.get(1, 0) > 0
        assert grades.get(0, 0) > 0  # explicit irrelevant judgements exist

    def test_adversarial_and_distractor_docs_present(self, ds):
        uris = {d.uri for d in ds.documents}
        assert "docs/adversarial-injection-note.md" in uris
        assert "runbooks/adversarial-quickfix.md" in uris
        assert "docs/mysql-failover-runbook.md" in uris
        assert "runbooks/rate-limit-v1.md" in uris
        assert "runbooks/rate-limit-v2.md" in uris

    def test_github_provenance_metadata(self, ds):
        gh = [d for d in ds.documents if d.source_type == "github_doc"]
        assert len(gh) >= 5
        for d in gh:
            assert d.metadata.get("commit_sha")
            assert d.metadata.get("repo_full_name")

    def test_synthetic_declared_pending_review(self, ds):
        assert ds.synthetic is True
        assert ds.review_status == "pending-human-review"

    def test_deterministic_load(self):
        a = load_dataset("v2")
        b = load_dataset("v2")
        assert [d.uri for d in a.documents] == [d.uri for d in b.documents]
        assert [q.query_id for q in a.queries] == [q.query_id for q in b.queries]


class TestValidation:
    def _mini_dataset(self, **over):
        docs = [
            EvalDocument("d1", "user_a", "doc", "docs/a.md", "content a"),
            EvalDocument("d2", "user_b", "runbook", "runbooks/b.md", "content b"),
        ]
        queries = [
            EvalQuery("q1", "find a", {"docs/a.md": 2}),
            EvalQuery("q2", "nothing", {}, expected_empty=True),
        ]
        kw = dict(name="mini", version="0.0.1", documents=tuple(docs),
                  queries=tuple(queries))
        kw.update(over)
        return EvalDataset(**kw)

    def test_valid_mini(self):
        validate_dataset(self._mini_dataset())  # no raise

    def test_duplicate_doc_ids(self):
        ds = self._mini_dataset()
        bad = EvalDataset(ds.name, ds.version,
                          (ds.documents[0], ds.documents[0], ds.documents[1]),
                          ds.queries)
        with pytest.raises(DatasetError, match="duplicate document"):
            validate_dataset(bad)

    def test_duplicate_owner_uri(self):
        ds = self._mini_dataset()
        dup = EvalDocument("d3", "user_a", "doc", "docs/a.md", "other")
        bad = EvalDataset(ds.name, ds.version,
                          ds.documents + (dup,), ds.queries)
        with pytest.raises(DatasetError, match="duplicate"):
            validate_dataset(bad)

    def test_invalid_owner(self):
        ds = self._mini_dataset()
        bad_doc = EvalDocument("d9", "user_c", "doc", "docs/c.md", "x")
        bad = EvalDataset(ds.name, ds.version,
                          ds.documents + (bad_doc,), ds.queries)
        with pytest.raises(DatasetError, match="invalid owner"):
            validate_dataset(bad)

    def test_invalid_source_type(self):
        ds = self._mini_dataset()
        bad_doc = EvalDocument("d9", "user_a", "url", "docs/c.md", "x")
        bad = EvalDataset(ds.name, ds.version,
                          ds.documents + (bad_doc,), ds.queries)
        with pytest.raises(DatasetError, match="source_type"):
            validate_dataset(bad)

    def test_invalid_status(self):
        ds = self._mini_dataset()
        bad_doc = EvalDocument("d9", "user_a", "doc", "docs/c.md", "x",
                               status="archived")
        bad = EvalDataset(ds.name, ds.version,
                          ds.documents + (bad_doc,), ds.queries)
        with pytest.raises(DatasetError, match="status"):
            validate_dataset(bad)

    def test_qrel_unknown_uri(self):
        ds = self._mini_dataset()
        bad_q = EvalQuery("q9", "x", {"docs/nonexistent.md": 2})
        bad = EvalDataset(ds.name, ds.version, ds.documents,
                          ds.queries + (bad_q,))
        with pytest.raises(DatasetError, match="not in corpus"):
            validate_dataset(bad)

    def test_qrel_cross_owner_rejected(self):
        """user_b URI in qrels = cross-owner relevance leakage."""
        ds = self._mini_dataset()
        bad_q = EvalQuery("q9", "x", {"runbooks/b.md": 2})
        bad = EvalDataset(ds.name, ds.version, ds.documents,
                          ds.queries + (bad_q,))
        with pytest.raises(DatasetError, match="cross-owner"):
            validate_dataset(bad)

    def test_qrel_to_stale_doc_rejected(self):
        ds = self._mini_dataset()
        stale = EvalDocument("d3", "user_a", "doc", "docs/stale.md", "x",
                             status="stale")
        bad_q = EvalQuery("q9", "x", {"docs/stale.md": 2})
        bad = EvalDataset(ds.name, ds.version,
                          ds.documents + (stale,), ds.queries + (bad_q,))
        with pytest.raises(DatasetError, match="stale"):
            validate_dataset(bad)

    def test_invalid_grade(self):
        ds = self._mini_dataset()
        bad_q = EvalQuery("q9", "x", {"docs/a.md": 5})
        bad = EvalDataset(ds.name, ds.version, ds.documents,
                          ds.queries + (bad_q,))
        with pytest.raises(DatasetError, match="grade"):
            validate_dataset(bad)

    def test_expected_empty_with_positive_qrel(self):
        ds = self._mini_dataset()
        bad_q = EvalQuery("q9", "x", {"docs/a.md": 1}, expected_empty=True)
        bad = EvalDataset(ds.name, ds.version, ds.documents,
                          ds.queries + (bad_q,))
        with pytest.raises(DatasetError, match="expected_empty"):
            validate_dataset(bad)

    def test_non_empty_without_positive_qrel(self):
        ds = self._mini_dataset()
        bad_q = EvalQuery("q9", "x", {"docs/a.md": 0})
        bad = EvalDataset(ds.name, ds.version, ds.documents,
                          ds.queries + (bad_q,))
        with pytest.raises(DatasetError, match="no positive"):
            validate_dataset(bad)

    def test_duplicate_query_ids(self):
        ds = self._mini_dataset()
        bad = EvalDataset(ds.name, ds.version, ds.documents,
                          ds.queries + (ds.queries[0],))
        with pytest.raises(DatasetError, match="duplicate query"):
            validate_dataset(bad)

    def test_empty_content_rejected(self):
        ds = self._mini_dataset()
        bad_doc = EvalDocument("d9", "user_a", "doc", "docs/e.md", "   ")
        bad = EvalDataset(ds.name, ds.version,
                          ds.documents + (bad_doc,), ds.queries)
        with pytest.raises(DatasetError, match="empty content"):
            validate_dataset(bad)


class TestLoader:
    def test_unknown_version(self):
        with pytest.raises(DatasetError, match="Unknown dataset"):
            load_dataset("v99")

    def test_available_versions(self):
        assert available_datasets() == ("v1", "v2")

    def test_json_files_parse(self):
        corpus = json.loads(
            (ds_mod.DATASET_DIR / "corpus.json").read_text(encoding="utf-8")
        )
        qrels = json.loads(
            (ds_mod.DATASET_DIR / "qrels.json").read_text(encoding="utf-8")
        )
        assert corpus["dataset"]["synthetic"] is True
        assert qrels["dataset"] == "sentinel-knowledge-eval-v2"
