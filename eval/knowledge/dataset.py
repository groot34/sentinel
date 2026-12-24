"""Dataset loading and validation for Sentinel knowledge evaluation.

Two dataset versions are supported:

- ``v1`` — the original in-code benchmark (``CORPUS``/``QUERIES`` in
  ``tests/test_knowledge_retrieval_eval.py``). Preserved unchanged for
  backwards compatibility.
- ``v2`` — the expanded JSON benchmark under ``eval/knowledge/``
  (``corpus.json`` + ``qrels.json``), ~50 documents / ~30 queries with
  graded relevance, distractors, stale/deleted sources and adversarial
  content. Synthetic data pending human review — see README.md.

Both versions normalise to the same structures consumed by
``eval.knowledge_eval.run_eval``: documents as
``(owner_key, source_type, uri, content, metadata, status)`` tuples and
queries as ``(query_id, text, qrels, expected_empty)`` tuples, where
``qrels`` maps corpus URI -> grade (2 strong, 1 partial).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.knowledge.ingest import LOCAL_SOURCE_TYPES

#: corpus owner keys used across both datasets; mapped to real owner ids
#: by the runner (``user_a`` is the query owner, ``user_b`` isolation).
DATASET_OWNERS = ("user_a", "user_b")

DATASET_DIR = Path(__file__).resolve().parent

VALID_GRADES = (0, 1, 2)
VALID_STATUSES = ("active", "stale", "deleted")

#: source_type values the ingestion service accepts for local documents.
VALID_SOURCE_TYPES = tuple(sorted(LOCAL_SOURCE_TYPES | {"github_doc"}))


class DatasetError(Exception):
    """Raised when a dataset file fails structural validation."""


@dataclass(frozen=True)
class EvalDocument:
    """One corpus document normalised across dataset versions."""

    doc_id: str
    owner: str
    source_type: str
    uri: str
    content: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    status: str = "active"


@dataclass(frozen=True)
class EvalQuery:
    """One evaluation query with graded relevance judgements."""

    query_id: str
    text: str
    qrels: Dict[str, int]
    expected_empty: bool = False


@dataclass(frozen=True)
class EvalDataset:
    """A validated, deterministically ordered evaluation dataset."""

    name: str
    version: str
    documents: Tuple[EvalDocument, ...]
    queries: Tuple[EvalQuery, ...]
    owners: Tuple[str, ...] = DATASET_OWNERS
    synthetic: bool = True
    review_status: str = "pending-human-review"


def _v1_dataset() -> EvalDataset:
    """Adapt the original in-code benchmark to the shared shape."""
    from tests.test_knowledge_retrieval_eval import (
        CORPUS,
        EXTRA_DOCS,
        NON_ACTIVE,
        QUERIES,
    )

    docs: List[EvalDocument] = []
    for i, (owner, stype, uri, content, meta) in enumerate(CORPUS + EXTRA_DOCS):
        docs.append(EvalDocument(
            doc_id=f"v1-doc-{i:02d}",
            owner=owner,
            source_type=stype,
            uri=uri,
            content=content,
            metadata=dict(meta),
            status=NON_ACTIVE.get(uri, "active"),
        ))
    queries = tuple(
        EvalQuery(
            query_id=f"v1-q{i:02d}",
            text=text,
            qrels=dict(rel),
            expected_empty=not any(g > 0 for g in rel.values()),
        )
        for i, (text, rel) in enumerate(QUERIES)
    )
    return EvalDataset(
        name="sentinel-knowledge-eval-v1",
        version="1.0.0",
        documents=tuple(docs),
        queries=queries,
    )


def _load_json(name: str) -> Dict[str, Any]:
    path = DATASET_DIR / name
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise DatasetError(f"Dataset file missing: {path}") from exc
    except json.JSONDecodeError as exc:
        raise DatasetError(f"Dataset file {path} is not valid JSON: {exc}") from exc


def _v2_dataset() -> EvalDataset:
    corpus = _load_json("corpus.json")
    qrels = _load_json("qrels.json")

    meta = corpus.get("dataset", {})
    docs_raw = corpus.get("documents", [])
    queries_raw = qrels.get("queries", [])

    docs = tuple(
        EvalDocument(
            doc_id=d["id"],
            owner=d["owner"],
            source_type=d["source_type"],
            uri=d["uri"],
            content=d["content"],
            metadata=dict(d.get("metadata") or {}),
            status=d.get("status", "active"),
        )
        for d in docs_raw
    )
    queries = tuple(
        EvalQuery(
            query_id=q["id"],
            text=q["text"],
            qrels={u: int(g) for u, g in q.get("qrels", {}).items()},
            expected_empty=bool(q.get("expected_empty", False)),
        )
        for q in queries_raw
    )

    ds = EvalDataset(
        name=meta.get("name", "sentinel-knowledge-eval-v2"),
        version=str(meta.get("version", "2.0.0")),
        documents=docs,
        queries=queries,
        synthetic=bool(corpus.get("synthetic", True)),
        review_status=str(corpus.get("review_status", "pending-human-review")),
    )
    validate_dataset(ds, corpus_uri_set={d.uri for d in docs})
    return ds


def validate_dataset(
    ds: EvalDataset,
    *,
    corpus_uri_set: Optional[set] = None,
) -> None:
    """Validate structural integrity of a dataset. Raises DatasetError.

    Checks: unique doc ids and (owner, uri) pairs, valid owners/source
    types/statuses, unique query ids, qrels referencing only corpus URIs of
    the *same* owner scope, grades in {0,1,2}, expected_empty consistency,
    and no positively-judged URI belonging to a different owner than the
    query owner (queries always evaluate under ``user_a``).
    """
    errors: List[str] = []

    doc_ids = [d.doc_id for d in ds.documents]
    if len(doc_ids) != len(set(doc_ids)):
        errors.append("duplicate document ids")

    owner_uri = [(d.owner, d.uri) for d in ds.documents]
    if len(owner_uri) != len(set(owner_uri)):
        errors.append("duplicate (owner, uri) document pairs")

    uri_owner = {}
    for d in ds.documents:
        if d.owner not in DATASET_OWNERS:
            errors.append(f"doc {d.doc_id}: invalid owner {d.owner!r}")
        if d.source_type not in VALID_SOURCE_TYPES:
            errors.append(
                f"doc {d.doc_id}: invalid source_type {d.source_type!r}"
            )
        if d.status not in VALID_STATUSES:
            errors.append(f"doc {d.doc_id}: invalid status {d.status!r}")
        if not d.content.strip():
            errors.append(f"doc {d.doc_id}: empty content")
        uri_owner.setdefault(d.uri, set()).add(d.owner)

    query_ids = [q.query_id for q in ds.queries]
    if len(query_ids) != len(set(query_ids)):
        errors.append("duplicate query ids")

    valid_uris = corpus_uri_set if corpus_uri_set is not None else {
        d.uri for d in ds.documents
    }
    # URIs are only unique per owner in the store; qrels may only reference
    # *active* documents owned by the query owner (user_a). user_b docs are
    # invisible to queries, and stale/deleted sources can never be retrieved
    # — judging them would measure nothing.
    user_a_docs = {d.uri: d for d in ds.documents if d.owner == "user_a"}

    for q in ds.queries:
        if not q.text.strip():
            errors.append(f"query {q.query_id}: empty text")
        if not q.qrels and not q.expected_empty:
            errors.append(
                f"query {q.query_id}: no qrels and not expected_empty"
            )
        positive = any(g > 0 for g in q.qrels.values())
        if q.expected_empty and positive:
            errors.append(
                f"query {q.query_id}: expected_empty but has positive qrels"
            )
        if not q.expected_empty and not positive:
            errors.append(
                f"query {q.query_id}: expected non-empty but no positive qrels"
            )
        for uri, grade in q.qrels.items():
            if uri not in valid_uris:
                errors.append(
                    f"query {q.query_id}: qrel uri {uri!r} not in corpus"
                )
            elif uri not in user_a_docs:
                errors.append(
                    f"query {q.query_id}: qrel uri {uri!r} belongs to "
                    "user_b (cross-owner relevance leakage)"
                )
            elif user_a_docs[uri].status != "active":
                errors.append(
                    f"query {q.query_id}: qrel uri {uri!r} is "
                    f"{user_a_docs[uri].status} (can never be retrieved)"
                )
            if grade not in VALID_GRADES:
                errors.append(
                    f"query {q.query_id}: invalid grade {grade} for {uri!r}"
                )

    if errors:
        raise DatasetError(
            f"Dataset {ds.name!r} failed validation:\n  - "
            + "\n  - ".join(errors)
        )


def load_dataset(version: str = "v1") -> EvalDataset:
    """Load a validated dataset by version tag. Deterministic."""
    if version == "v1":
        ds = _v1_dataset()
    elif version == "v2":
        ds = _v2_dataset()
    else:
        raise DatasetError(
            f"Unknown dataset {version!r}; expected 'v1' or 'v2'"
        )
    validate_dataset(ds)
    return ds


def available_datasets() -> Tuple[str, ...]:
    return ("v1", "v2")


__all__ = [
    "DATASET_OWNERS",
    "DATASET_DIR",
    "DatasetError",
    "EvalDataset",
    "EvalDocument",
    "EvalQuery",
    "available_datasets",
    "load_dataset",
    "validate_dataset",
]
