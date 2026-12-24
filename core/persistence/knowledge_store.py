"""PostgreSQL-backed store for the Sentinel RAG knowledge layer (Mission 29.3.3).

Persists :class:`core.domain.knowledge.KnowledgeSource` /
:class:`core.domain.knowledge.KnowledgeChunk` records created by migration
``009_knowledge_rag.sql``. This is data access only: normalisation, chunking,
embedding and URI policy live in :mod:`core.knowledge.ingest`.

Ownership and concurrency
-------------------------
Every statement is owner-scoped in SQL — a source is only ever located by
``(owner_user_id, source_type, uri)`` and chunks are only written or read
under the same ``(source_id, owner_user_id)`` pair the composite foreign key
enforces. No method loads a row by ID alone and then checks ownership in
application code.

``upsert_source`` performs the whole read-check-write cycle inside ONE
transaction:

1. ``INSERT ... ON CONFLICT (owner_user_id, source_type, uri) DO NOTHING``
   claims the idempotent re-ingestion key. The unique index makes concurrent
   inserts for the same key serialise: the loser blocks until the winner
   commits, then sees the row.
2. On conflict the existing row is re-read ``FOR UPDATE`` — the second layer
   of serialisation — and its ``content_hash``/``status`` re-checked, so a
   concurrent ingestion that already stored identical content becomes a
   no-op instead of a duplicate write.
3. Changed content updates the source row and replaces all chunks in the
   same transaction; any failure rolls back source *and* chunks together,
   preserving the previously stored version.

Status semantics enforced here:

* ``deleted`` sources raise :class:`KnowledgeSourceDeletedError` — they are
  never silently resurrected.
* ``active``/``stale`` sources with an unchanged ``content_hash`` return
  ``unchanged`` without touching ``updated_at``; a stale source stays stale
  (refreshing it is a deliberate decision deferred to a later milestone).
* Changed content always lands as ``active``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from core.domain.knowledge import (
    EMBEDDING_DIMENSIONS,
    KNOWLEDGE_SOURCE_STATUSES,
    KNOWLEDGE_SOURCE_TYPES,
    SOURCE_STATUS_ACTIVE,
    SOURCE_STATUS_DELETED,
    KnowledgeChunk,
    KnowledgeSource,
)
from core.persistence.postgres import (
    DEFAULT_POOL_MAX_SIZE,
    DEFAULT_POOL_MIN_SIZE,
    DEFAULT_POOL_TIMEOUT_SECONDS,
    pool_config_from_env,
)
from core.persistence.repository import PersistenceError


class KnowledgeStoreError(PersistenceError):
    """Raised when a knowledge source or chunk cannot be persisted or loaded."""


_SOURCE_COLUMNS = (
    "source_id",
    "owner_user_id",
    "source_type",
    "uri",
    "content_hash",
    "status",
    "metadata",
    "created_at",
    "updated_at",
)
_SOURCE_SELECT = ", ".join(_SOURCE_COLUMNS)

_CHUNK_COLUMNS = (
    "chunk_id",
    "source_id",
    "owner_user_id",
    "seq",
    "content",
    "token_count",
    "embedding",
    "metadata",
    "created_at",
)
_CHUNK_SELECT = ", ".join(_CHUNK_COLUMNS)

_OUTCOME_CREATED = "created"
_OUTCOME_UPDATED = "updated"
_OUTCOME_UNCHANGED = "unchanged"
_OUTCOME_METADATA_REFRESHED = "metadata_refreshed"


_WORD_RE = re.compile(r"[a-z0-9]+")

#: Upper bound on OR terms in a keyword tsquery. Retrieval queries are
#: incident-derived and bounded, but the cap keeps pathological inputs from
#: producing arbitrarily large tsquery strings.
_TSQUERY_MAX_TERMS = 64


def build_or_tsquery(query: str) -> str:
    """Build an OR-joined ``to_tsquery`` expression from free text.

    Keeps alphanumeric tokens of length >= 2 (deduped, order preserved),
    caps the term count at :data:`_TSQUERY_MAX_TERMS`, and single-quotes each
    term so reserved words (``and``/``or``/``not``/punctuation-free lexemes)
    are treated as literals rather than tsquery operators. Returns ``""``
    when no usable terms remain — callers must treat that as match-nothing
    and must never pass it to ``to_tsquery``.
    """
    seen = set()
    terms: List[str] = []
    for tok in _WORD_RE.findall(query.lower()):
        if len(tok) < 2 or tok in seen:
            continue
        seen.add(tok)
        terms.append(f"'{tok}'")
        if len(terms) >= _TSQUERY_MAX_TERMS:
            break
    return " | ".join(terms)


@dataclass(frozen=True)
class KnowledgeSearchCandidate:
    """One ranked candidate row from a knowledge retrieval arm.

    ``score`` is arm-specific: cosine distance (lower = closer) for
    :meth:`PostgresKnowledgeStore.search_semantic`, ``ts_rank_cd`` score
    (higher = better) for :meth:`PostgresKnowledgeStore.search_keyword`.
    ``chunk_metadata``/``source_metadata`` are raw JSONB dicts — callers
    must validate shape before exposing typed fields.
    """

    chunk_id: str
    source_id: str
    owner_user_id: str
    seq: int
    content: str
    token_count: int
    chunk_metadata: Dict[str, Any]
    source_type: str
    uri: str
    source_metadata: Dict[str, Any]
    score: float


@dataclass(frozen=True)
class KnowledgeUpsertResult:
    """Outcome of :meth:`PostgresKnowledgeStore.upsert_source`.

    Attributes:
        outcome: ``'created'``, ``'updated'``, ``'unchanged'`` or
            ``'metadata_refreshed'`` (same content hash, different metadata —
            provenance updated without touching chunks or embeddings).
        source_id: The persisted source's ID (existing ID on update/no-op).
        chunk_count: Number of chunks stored after the call.
    """

    outcome: str
    source_id: str
    chunk_count: int


@dataclass(frozen=True)
class KnowledgeSourceListItem:
    """One source row plus its chunk count for list responses.

    ``chunk_count`` is computed in the same query via a grouped subquery —
    listing never issues per-source count queries (no N+1).
    """

    source: KnowledgeSource
    chunk_count: int


def _vector_literal(embedding: Sequence[float]) -> str:
    """Render a float vector as a pgvector ``[...]`` input literal."""
    return "[" + ",".join(str(float(x)) for x in embedding) + "]"


def _parse_vector_literal(value: Any) -> List[float]:
    """Parse a ``vector`` column value back into a list of floats.

    Without the optional ``pgvector`` psycopg typecaster the driver returns
    the textual ``[1,2,...]`` form, which is valid JSON for finite floats.
    """
    if isinstance(value, str):
        return [float(x) for x in json.loads(value)]
    return [float(x) for x in value]


class PostgresKnowledgeStore:
    """PostgreSQL implementation of the knowledge-source store."""

    def __init__(
        self,
        pool_or_conninfo: Union[ConnectionPool, str],
        min_size: int = DEFAULT_POOL_MIN_SIZE,
        max_size: int = DEFAULT_POOL_MAX_SIZE,
        timeout: float = DEFAULT_POOL_TIMEOUT_SECONDS,
    ) -> None:
        """Initialize with a ConnectionPool or a PostgreSQL conninfo string.

        For isolated-schema tests pass a pool whose connections pin
        ``search_path`` (e.g. via a ``configure`` callback running
        ``SET search_path TO <schema>``).
        """
        if isinstance(pool_or_conninfo, str):
            if not pool_or_conninfo.strip():
                raise KnowledgeStoreError(
                    "PostgreSQL connection string cannot be empty"
                )
            self._pool = ConnectionPool(
                conninfo=pool_or_conninfo,
                min_size=min_size,
                max_size=max_size,
                timeout=timeout,
                open=True,
            )
            self._owns_pool = True
        elif hasattr(pool_or_conninfo, "connection") or isinstance(
            pool_or_conninfo, ConnectionPool
        ):
            self._pool = pool_or_conninfo
            self._owns_pool = False
        else:
            raise KnowledgeStoreError(
                f"Expected ConnectionPool or conninfo string, got "
                f"{type(pool_or_conninfo).__name__}"
            )

    @property
    def pool(self) -> ConnectionPool:
        return self._pool

    @classmethod
    def from_env(cls, env_var: str = "SENTINEL_DATABASE_URL") -> "PostgresKnowledgeStore":
        """Construct the store from environment configuration."""
        import os

        conn_str = os.getenv(env_var)
        if not conn_str or not conn_str.strip():
            raise KnowledgeStoreError(
                f"Environment variable '{env_var}' is not set or empty."
            )
        config = pool_config_from_env()
        return cls(
            conn_str.strip(),
            min_size=config.min_size,
            max_size=config.max_size,
            timeout=config.timeout,
        )

    def close(self) -> None:
        """Close the connection pool if owned by this store."""
        if self._owns_pool and self._pool is not None:
            self._pool.close()

    def __enter__(self) -> "PostgresKnowledgeStore":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Row mapping
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_source(row: tuple) -> KnowledgeSource:
        return KnowledgeSource(
            source_id=row[0],
            owner_user_id=row[1],
            source_type=row[2],
            uri=row[3],
            content_hash=row[4],
            status=row[5],
            metadata=row[6] if isinstance(row[6], dict) else json.loads(row[6] or "{}"),
            created_at=row[7].isoformat() if row[7] else None,
            updated_at=row[8].isoformat() if row[8] else None,
        )

    @staticmethod
    def _row_to_chunk(row: tuple) -> KnowledgeChunk:
        return KnowledgeChunk(
            chunk_id=row[0],
            source_id=row[1],
            owner_user_id=row[2],
            seq=row[3],
            content=row[4],
            token_count=row[5],
            embedding=_parse_vector_literal(row[6]),
            metadata=row[7] if isinstance(row[7], dict) else json.loads(row[7] or "{}"),
            created_at=row[8].isoformat() if row[8] else None,
        )

    # ------------------------------------------------------------------
    # Reads (all owner-scoped in SQL)
    # ------------------------------------------------------------------

    def find_source_by_uri(
        self,
        owner_user_id: str,
        source_type: str,
        uri: str,
    ) -> Optional[KnowledgeSource]:
        """Find a source by its idempotent re-ingestion key, or None.

        Returns the row regardless of ``status`` so callers can apply the
        documented status policy (unchanged / stale / deleted).
        """
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SOURCE_SELECT}
                        FROM knowledge_sources
                        WHERE owner_user_id = %s
                          AND source_type = %s
                          AND uri = %s;
                        """,
                        (owner_user_id, source_type, uri),
                    )
                    row = cur.fetchone()
                    return self._row_to_source(row) if row else None
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error finding knowledge source: {e}"
            ) from e

    def get_source(
        self, owner_user_id: str, source_id: str
    ) -> Optional[KnowledgeSource]:
        """Retrieve one source by ID, scoped to its owner."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_SOURCE_SELECT}
                        FROM knowledge_sources
                        WHERE source_id = %s AND owner_user_id = %s;
                        """,
                        (source_id, owner_user_id),
                    )
                    row = cur.fetchone()
                    return self._row_to_source(row) if row else None
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error loading knowledge source '{source_id}': {e}"
            ) from e

    def count_chunks(self, owner_user_id: str, source_id: str) -> int:
        """Return the number of chunks stored for a source, owner-scoped."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT count(*) FROM knowledge_chunks
                        WHERE source_id = %s AND owner_user_id = %s;
                        """,
                        (source_id, owner_user_id),
                    )
                    return int(cur.fetchone()[0])
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error counting chunks for source "
                f"'{source_id}': {e}"
            ) from e

    def get_chunks(
        self, owner_user_id: str, source_id: str
    ) -> List[KnowledgeChunk]:
        """Return all chunks of a source in ``seq`` order, owner-scoped."""
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {_CHUNK_SELECT}
                        FROM knowledge_chunks
                        WHERE source_id = %s AND owner_user_id = %s
                        ORDER BY seq ASC;
                        """,
                        (source_id, owner_user_id),
                    )
                    return [self._row_to_chunk(row) for row in cur.fetchall()]
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error loading chunks for source '{source_id}': {e}"
            ) from e

    def list_sources(
        self,
        owner_user_id: str,
        *,
        status: Optional[str] = None,
        source_type: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Tuple[List[KnowledgeSourceListItem], int]:
        """List an owner's sources with chunk counts and total match count.

        Returns ``(items, total)`` where ``items`` is a list of
        :class:`KnowledgeSourceListItem` ordered by
        ``created_at DESC, source_id DESC`` — deterministic even when
        timestamps tie. ``total`` counts every row matching the filters,
        independent of the current page.

        Both queries run in one ``REPEATABLE READ`` transaction so the count
        and the page observe the same snapshot. Chunk counts come from a
        single grouped subquery — never per-source queries.

        Raises:
            KnowledgeStoreError: On invalid arguments or database failure.
        """
        if not isinstance(owner_user_id, str) or not owner_user_id.strip():
            raise KnowledgeStoreError("owner_user_id must be a non-empty string")
        owner = owner_user_id.strip()
        if status is not None and status not in KNOWLEDGE_SOURCE_STATUSES:
            raise KnowledgeStoreError(f"Invalid source status filter: {status!r}")
        if source_type is not None and source_type not in KNOWLEDGE_SOURCE_TYPES:
            raise KnowledgeStoreError(
                f"Invalid source_type filter: {source_type!r}"
            )
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or not 1 <= limit <= 200
        ):
            raise KnowledgeStoreError("limit must be an integer in [1, 200]")
        if (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or offset > 1_000_000
        ):
            raise KnowledgeStoreError("offset must be an integer in [0, 1000000]")

        where = ["s.owner_user_id = %s"]
        params: List[Any] = [owner]
        if status is not None:
            where.append("s.status = %s")
            params.append(status)
        if source_type is not None:
            where.append("s.source_type = %s")
            params.append(source_type)
        where_sql = " AND ".join(where)

        source_select = ", ".join(f"s.{c}" for c in _SOURCE_COLUMNS)
        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        # Snapshot isolation keeps the count and the page
                        # consistent with each other.
                        cur.execute(
                            "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                        )
                        cur.execute(
                            f"SELECT count(*) FROM knowledge_sources s "
                            f"WHERE {where_sql};",
                            params,
                        )
                        total = int(cur.fetchone()[0])
                        cur.execute(
                            f"""
                            SELECT {source_select},
                                   COALESCE(c.chunk_count, 0) AS chunk_count
                            FROM knowledge_sources s
                            LEFT JOIN (
                                SELECT source_id, owner_user_id,
                                       count(*) AS chunk_count
                                FROM knowledge_chunks
                                WHERE owner_user_id = %s
                                GROUP BY source_id, owner_user_id
                            ) c
                              ON c.source_id = s.source_id
                             AND c.owner_user_id = s.owner_user_id
                            WHERE {where_sql}
                            ORDER BY s.created_at DESC, s.source_id DESC
                            LIMIT %s OFFSET %s;
                            """,
                            [owner, *params, limit, offset],
                        )
                        items = [
                            KnowledgeSourceListItem(
                                source=self._row_to_source(row[:9]),
                                chunk_count=int(row[9]),
                            )
                            for row in cur.fetchall()
                        ]
                        return items, total
        except KnowledgeStoreError:
            raise
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error listing knowledge sources: {e}"
            ) from e

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------

    def upsert_source(
        self,
        source: KnowledgeSource,
        chunks: Sequence[KnowledgeChunk],
    ) -> KnowledgeUpsertResult:
        """Atomically create or replace a source and its chunks.

        The whole read-check-write cycle runs in one transaction (see the
        module docstring for the concurrency protocol). ``chunks`` must be
        non-empty; on the update path their ``source_id`` field is ignored
        and rebound to the existing source's ID — chunk IDs remain stable
        per call but are regenerated by the caller for each ingestion.

        Raises:
            KnowledgeSourceDeletedError: Existing source status is
                ``deleted`` — never silently resurrected.
            KnowledgeStoreError: On database failure (full rollback).
        """
        # Imported lazily: ``core.knowledge.__init__`` imports the ingestion
        # service, which imports this module — a module-level import here
        # would create a circular-import failure when this store is the
        # first Sentinel module loaded.
        from core.knowledge.errors import (
            KnowledgeQuotaExceededError,
            KnowledgeSourceDeletedError,
        )
        from core.knowledge.limits import (
            MAX_CHUNKS_PER_OWNER,
            MAX_SOURCES_PER_OWNER,
        )

        if not isinstance(source, KnowledgeSource):
            raise KnowledgeStoreError(
                f"upsert_source() accepts only KnowledgeSource, "
                f"got {type(source).__name__}"
            )
        chunk_list = list(chunks)
        if not chunk_list:
            raise KnowledgeStoreError("upsert_source() requires at least one chunk")
        for c in chunk_list:
            if not isinstance(c, KnowledgeChunk):
                raise KnowledgeStoreError(
                    f"upsert_source() chunks must be KnowledgeChunk, "
                    f"got {type(c).__name__}"
                )
            if c.owner_user_id != source.owner_user_id:
                raise KnowledgeStoreError(
                    "Chunk owner_user_id must equal the source owner_user_id"
                )

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        # Per-owner advisory transaction lock: serialises
                        # quota check + write so concurrent upserts for the
                        # same owner cannot race past the source/chunk
                        # quotas. Released automatically at commit/rollback.
                        cur.execute(
                            "SELECT pg_advisory_xact_lock("
                            "hashtextextended(%s, 0));",
                            (source.owner_user_id,),
                        )
                        cur.execute(
                            """
                            INSERT INTO knowledge_sources (
                                source_id, owner_user_id, source_type, uri,
                                content_hash, status, metadata
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                            ON CONFLICT (owner_user_id, source_type, uri)
                            DO NOTHING
                            RETURNING source_id;
                            """,
                            (
                                source.source_id,
                                source.owner_user_id,
                                source.source_type,
                                source.uri,
                                source.content_hash,
                                SOURCE_STATUS_ACTIVE,
                                Jsonb(source.metadata),
                            ),
                        )
                        row = cur.fetchone()

                        if row is not None:
                            actual_source_id = row[0]
                            outcome = _OUTCOME_CREATED
                            # Source quota: the just-inserted row is
                            # included in the count, so a 201st non-deleted
                            # source for this owner is rejected and the whole
                            # transaction (including the INSERT) rolls back.
                            cur.execute(
                                "SELECT count(*) FROM knowledge_sources "
                                "WHERE owner_user_id = %s "
                                "AND status <> 'deleted';",
                                (source.owner_user_id,),
                            )
                            if int(cur.fetchone()[0]) > MAX_SOURCES_PER_OWNER:
                                raise KnowledgeQuotaExceededError(
                                    "Knowledge source quota exceeded for "
                                    "this account"
                                )
                        else:
                            cur.execute(
                                """
                                SELECT source_id, status, content_hash, metadata
                                FROM knowledge_sources
                                WHERE owner_user_id = %s
                                  AND source_type = %s
                                  AND uri = %s
                                FOR UPDATE;
                                """,
                                (
                                    source.owner_user_id,
                                    source.source_type,
                                    source.uri,
                                ),
                            )
                            existing = cur.fetchone()
                            if existing is None:  # pragma: no cover - race guard
                                raise KnowledgeStoreError(
                                    "Knowledge source vanished during upsert"
                                )
                            actual_source_id, status, stored_hash, stored_meta = existing
                            if status == SOURCE_STATUS_DELETED:
                                raise KnowledgeSourceDeletedError(
                                    "Knowledge source is deleted; explicit "
                                    "restoration is required before ingestion"
                                )
                            if stored_hash == source.content_hash:
                                # Same content: refresh provenance metadata
                                # only when it actually changed (e.g. a newer
                                # commit SHA for a github_doc). Equivalent
                                # metadata is a pure no-op — no timestamp
                                # bump, no chunk rewrite, no re-embedding.
                                if self._metadata_equal(stored_meta, source.metadata):
                                    cur.execute(
                                        "SELECT count(*) FROM knowledge_chunks "
                                        "WHERE source_id = %s AND owner_user_id = %s;",
                                        (actual_source_id, source.owner_user_id),
                                    )
                                    count = cur.fetchone()[0]
                                    return KnowledgeUpsertResult(
                                        outcome=_OUTCOME_UNCHANGED,
                                        source_id=actual_source_id,
                                        chunk_count=count,
                                    )
                                cur.execute(
                                    """
                                    UPDATE knowledge_sources
                                    SET metadata = %s, updated_at = NOW()
                                    WHERE source_id = %s AND owner_user_id = %s;
                                    """,
                                    (
                                        Jsonb(source.metadata),
                                        actual_source_id,
                                        source.owner_user_id,
                                    ),
                                )
                                cur.execute(
                                    "SELECT count(*) FROM knowledge_chunks "
                                    "WHERE source_id = %s AND owner_user_id = %s;",
                                    (actual_source_id, source.owner_user_id),
                                )
                                count = cur.fetchone()[0]
                                return KnowledgeUpsertResult(
                                    outcome=_OUTCOME_METADATA_REFRESHED,
                                    source_id=actual_source_id,
                                    chunk_count=count,
                                )
                            cur.execute(
                                """
                                UPDATE knowledge_sources
                                SET content_hash = %s,
                                    metadata = %s,
                                    status = %s,
                                    updated_at = NOW()
                                WHERE source_id = %s AND owner_user_id = %s;
                                """,
                                (
                                    source.content_hash,
                                    Jsonb(source.metadata),
                                    SOURCE_STATUS_ACTIVE,
                                    actual_source_id,
                                    source.owner_user_id,
                                ),
                            )
                            cur.execute(
                                """
                                DELETE FROM knowledge_chunks
                                WHERE source_id = %s AND owner_user_id = %s;
                                """,
                                (actual_source_id, source.owner_user_id),
                            )
                            outcome = _OUTCOME_UPDATED

                        # Chunk quota: counted after any DELETE of the
                        # replaced chunks, so a refresh accounts for
                        # incoming chunks only — old and new are never
                        # double-counted. Applies to created and updated
                        # outcomes; unchanged/metadata-only paths returned
                        # earlier and add no chunks.
                        cur.execute(
                            "SELECT count(*) FROM knowledge_chunks "
                            "WHERE owner_user_id = %s;",
                            (source.owner_user_id,),
                        )
                        if (
                            int(cur.fetchone()[0]) + len(chunk_list)
                            > MAX_CHUNKS_PER_OWNER
                        ):
                            raise KnowledgeQuotaExceededError(
                                "Knowledge chunk quota exceeded for "
                                "this account"
                            )

                        for chunk in chunk_list:
                            cur.execute(
                                """
                                INSERT INTO knowledge_chunks (
                                    chunk_id, source_id, owner_user_id, seq,
                                    content, token_count, embedding, metadata
                                ) VALUES (%s, %s, %s, %s, %s, %s,
                                          %s::public.vector, %s);
                                """,
                                (
                                    chunk.chunk_id,
                                    actual_source_id,
                                    source.owner_user_id,
                                    chunk.seq,
                                    chunk.content,
                                    chunk.token_count,
                                    _vector_literal(chunk.embedding),
                                    Jsonb(chunk.metadata),
                                ),
                            )

                        return KnowledgeUpsertResult(
                            outcome=outcome,
                            source_id=actual_source_id,
                            chunk_count=len(chunk_list),
                        )
        except (
            KnowledgeSourceDeletedError,
            KnowledgeQuotaExceededError,
            KnowledgeStoreError,
        ):
            raise
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error upserting knowledge source "
                f"'{source.uri}': {e}"
            ) from e

    @staticmethod
    def _metadata_equal(stored: Any, new: Dict[str, Any]) -> bool:
        """Compare JSONB metadata semantically (dict equality, order-free).

        ``jsonb`` already normalises key order and whitespace; Python dict
        equality covers the remaining cases. Numeric ``1`` vs ``1.0``
        compares equal, which is acceptable — they are the same JSON value
        for provenance purposes.
        """
        stored_dict = (
            stored
            if isinstance(stored, dict)
            else json.loads(stored or "{}")
        )
        return stored_dict == new

    def refresh_source_metadata(
        self,
        owner_user_id: str,
        source_type: str,
        uri: str,
        metadata: Dict[str, Any],
        expected_content_hash: Optional[str] = None,
    ) -> Optional[str]:
        """Update only a source's metadata, preserving chunks and hash.

        Used when content is unchanged but provenance changed (e.g. a
        ``github_doc`` re-ingested at a newer commit SHA). Runs ``SELECT
        ... FOR UPDATE`` so concurrent refreshes serialise; equivalent
        metadata is a no-op that does not touch ``updated_at``.

        Args:
            expected_content_hash: When given, the refresh only applies if
                the stored ``content_hash`` still matches — protecting
                against clobbering metadata written by a concurrent content
                update. On mismatch returns ``'conflict'``.

        Returns:
            ``'metadata_refreshed'``, ``'unchanged'``, ``'conflict'``, or
            ``None`` when no source exists for the key.

        Raises:
            KnowledgeSourceDeletedError: Source status is ``deleted``.
            KnowledgeStoreError: On database failure (full rollback).
        """
        from core.knowledge.errors import KnowledgeSourceDeletedError

        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT source_id, status, content_hash, metadata
                            FROM knowledge_sources
                            WHERE owner_user_id = %s
                              AND source_type = %s
                              AND uri = %s
                            FOR UPDATE;
                            """,
                            (owner_user_id, source_type, uri),
                        )
                        row = cur.fetchone()
                        if row is None:
                            return None
                        source_id, status, stored_hash, stored_meta = row
                        if status == SOURCE_STATUS_DELETED:
                            raise KnowledgeSourceDeletedError(
                                "Knowledge source is deleted; explicit "
                                "restoration is required before refresh"
                            )
                        if (
                            expected_content_hash is not None
                            and stored_hash != expected_content_hash
                        ):
                            return "conflict"
                        if self._metadata_equal(stored_meta, metadata):
                            return "unchanged"
                        cur.execute(
                            """
                            UPDATE knowledge_sources
                            SET metadata = %s, updated_at = NOW()
                            WHERE source_id = %s AND owner_user_id = %s;
                            """,
                            (Jsonb(metadata), source_id, owner_user_id),
                        )
                        return "metadata_refreshed"
        except (KnowledgeSourceDeletedError, KnowledgeStoreError):
            raise
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error refreshing knowledge source '{uri}': {e}"
            ) from e

    # ------------------------------------------------------------------
    # Retrieval (Mission 29.4.1 — owner-scoped, active sources only)
    # ------------------------------------------------------------------

    _SEARCH_COLUMNS = (
        "c.chunk_id",
        "c.source_id",
        "c.owner_user_id",
        "c.seq",
        "c.content",
        "c.token_count",
        "c.metadata AS chunk_metadata",
        "s.source_type",
        "s.uri",
        "s.metadata AS source_metadata",
    )

    @staticmethod
    def _row_to_candidate(row: tuple, score: float) -> KnowledgeSearchCandidate:
        def _meta(v: Any) -> Dict[str, Any]:
            return v if isinstance(v, dict) else json.loads(v or "{}")

        return KnowledgeSearchCandidate(
            chunk_id=row[0],
            source_id=row[1],
            owner_user_id=row[2],
            seq=row[3],
            content=row[4],
            token_count=row[5],
            chunk_metadata=_meta(row[6]),
            source_type=row[7],
            uri=row[8],
            source_metadata=_meta(row[9]),
            score=score,
        )

    @staticmethod
    def _check_search_limit(limit: int) -> int:
        if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
            raise KnowledgeStoreError("search limit must be a positive integer")
        return limit

    def search_semantic(
        self,
        owner_user_id: str,
        embedding: Sequence[float],
        limit: int = 50,
    ) -> List[KnowledgeSearchCandidate]:
        """Top-``limit`` chunks by pgvector cosine distance, owner-scoped.

        Only chunks whose source is ``active`` for ``owner_user_id`` are
        eligible — ownership and status are enforced inside SQL via the
        composite-ownership join, never in Python. ``score`` on each
        returned candidate is the cosine distance (lower = closer).
        """
        limit = self._check_search_limit(limit)
        if (
            not isinstance(embedding, Sequence)
            or isinstance(embedding, (str, bytes))
            or len(embedding) != EMBEDDING_DIMENSIONS
        ):
            raise KnowledgeStoreError(
                f"embedding must be a sequence of {EMBEDDING_DIMENSIONS} floats"
            )
        try:
            vector = _vector_literal(embedding)
        except (TypeError, ValueError) as e:
            raise KnowledgeStoreError(
                f"embedding must contain only finite numbers: {e}"
            ) from e
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT {", ".join(self._SEARCH_COLUMNS)},
                               (c.embedding OPERATOR(public.<=>)
                                %s::public.vector) AS distance
                        FROM knowledge_chunks c
                        JOIN knowledge_sources s
                          ON s.source_id = c.source_id
                         AND s.owner_user_id = c.owner_user_id
                        WHERE c.owner_user_id = %s
                          AND s.status = 'active'
                        ORDER BY distance ASC, c.chunk_id ASC
                        LIMIT %s;
                        """,
                        (vector, owner_user_id, limit),
                    )
                    return [
                        self._row_to_candidate(row[:10], float(row[10]))
                        for row in cur.fetchall()
                    ]
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error in semantic knowledge search: {e}"
            ) from e

    def search_keyword(
        self,
        owner_user_id: str,
        query: str,
        limit: int = 50,
    ) -> List[KnowledgeSearchCandidate]:
        """Top-``limit`` chunks by FTS rank, owner-scoped.

        Query terms are OR-joined via :func:`build_or_tsquery` and parsed
        with ``to_tsquery('english', ...)``. This is deliberate: retrieval
        queries are natural-language incident text where requiring *every*
        term (``websearch_to_tsquery`` AND semantics, previously used)
        collapsed recall on paraphrase and error-message queries — the v2
        benchmark measured nDCG@5 of 0.273 for AND vs 0.729 for OR on the
        same corpus. OR trading precision for recall is correct here because
        this arm feeds RRF fusion alongside the semantic arm, and
        ``ts_rank_cd`` still ranks multi-term matches higher. An empty term
        set returns no candidates. Ranking is ``ts_rank_cd(search, q, 32)``;
        ``score`` on each candidate is the FTS rank (higher = better).
        """
        limit = self._check_search_limit(limit)
        if not isinstance(query, str):
            raise KnowledgeStoreError("query must be a string")
        tsq = build_or_tsquery(query)
        if not tsq:
            return []
        try:
            with self._pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        WITH q AS (
                            SELECT to_tsquery('english', %s) AS tsq
                        )
                        SELECT {", ".join(self._SEARCH_COLUMNS)},
                               ts_rank_cd(c.search, q.tsq, 32) AS score
                        FROM q
                        JOIN knowledge_chunks c ON c.search @@ q.tsq
                        JOIN knowledge_sources s
                          ON s.source_id = c.source_id
                         AND s.owner_user_id = c.owner_user_id
                        WHERE c.owner_user_id = %s
                          AND s.status = 'active'
                        ORDER BY score DESC, c.chunk_id ASC
                        LIMIT %s;
                        """,
                        (tsq, owner_user_id, limit),
                    )
                    return [
                        self._row_to_candidate(row[:10], float(row[10]))
                        for row in cur.fetchall()
                    ]
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error in keyword knowledge search: {e}"
            ) from e

    def delete_source(self, owner_user_id: str, source_id: str) -> bool:
        """Delete a source and (via FK cascade) all its chunks.

        Owner-scoped: returns False when no such source exists *for that
        owner* — a source owned by someone else is indistinguishable from a
        missing one.
        """
        try:
            with self._pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            DELETE FROM knowledge_sources
                            WHERE source_id = %s AND owner_user_id = %s;
                            """,
                            (source_id, owner_user_id),
                        )
                        return cur.rowcount > 0
        except psycopg.Error as e:
            raise KnowledgeStoreError(
                f"Database error deleting knowledge source '{source_id}': {e}"
            ) from e


__all__ = [
    "KnowledgeSearchCandidate",
    "build_or_tsquery",
    "KnowledgeSourceListItem",
    "KnowledgeStoreError",
    "KnowledgeUpsertResult",
    "PostgresKnowledgeStore",
]
