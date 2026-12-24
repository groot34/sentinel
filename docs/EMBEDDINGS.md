# Local Embeddings (Mission 29.2.1)

Sentinel's RAG knowledge store embeds text locally with
[FastEmbed](https://github.com/qdrant/fastembed) — no embedding API, no API
key, no per-token cost, and no data leaving the machine. This keeps the
private, owner-scoped knowledge base self-contained and reproducible.

## Model and dimensionality

- Model: `BAAI/bge-small-en-v1.5` (ONNX Runtime build via FastEmbed).
- Output: exactly **384 dimensions**, L2-normalised by the backend.
- The `knowledge_chunks.embedding` column is `public.vector(384)` (migration
  009); the provider rejects any configuration that would produce a different
  dimensionality, and every returned vector is validated for length and
  finiteness before it can reach persistence.

## Execution device

CPU by default (`SENTINEL_EMBEDDING_DEVICE=cpu`), which maps to ONNX Runtime's
`CPUExecutionProvider`. The model is small enough for CPU inference; the
developer GPU (4 GB VRAM) is not required. `cuda`/`gpu`, `dml`, `coreml` and
`auto` are also accepted device tokens.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `SENTINEL_EMBEDDING_MODEL` | `BAAI/bge-small-en-v1.5` | FastEmbed model name. Overrides must still yield 384-dim vectors. |
| `SENTINEL_EMBEDDING_DEVICE` | `cpu` | Execution device token. |

Both are optional; see `.env.example`.

## Model files and caching

`fastembed` downloads the ONNX model from the Hugging Face hub **on first
use** — not at import, construction, application startup, or during tests —
and caches it under the fastembed cache directory (`FASTEMBED_CACHE_PATH`
env var or the system temp dir). Subsequent runs reuse the cache. Pass
`local_files_only=True` to `FastEmbedProvider` to forbid downloads entirely.

## Code layout

- `core/embeddings/base.py` — `BaseEmbeddingProvider`: batch `embed()` /
  `embed_text()` contract, input validation, 384-dim finite-output checks.
- `core/embeddings/fastembed_provider.py` — `FastEmbedProvider`: lazy,
  thread-safe model construction; env-driven configuration.
- `core/embeddings/errors.py` — `EmbeddingError` hierarchy.

The provider is independent of persistence, retrieval, agents and the
incident verification pipeline; nothing in Mission 29.2.1 ingests documents,
chunks text, or queries vectors.

## Tests

`tests/test_embeddings.py` uses an injected fake backend — deterministic,
offline, no model download. An opt-in smoke test exercises the real model:

```bash
SENTINEL_EMBEDDING_SMOKE=1 python -m pytest tests/test_embeddings.py::test_real_fastembed_smoke -v
```

It runs with `local_files_only=True`, so it **skips** when the model is not
already cached and can never trigger a download.

## Retrieval API (Mission 29.5.1)

`POST /knowledge/search` exposes hybrid retrieval (pgvector cosine +
PostgreSQL full-text, fused by Reciprocal Rank Fusion k=60) to authenticated
callers:

- **Auth**: session cookie or API key, resolved through `api.identity`; the
  owner scope is always the authenticated principal — the request body has
  no owner field (`extra="forbid"` rejects one).
- **Body**: `{"query": "...", "top_k": 5}` — `query` required non-blank
  (max 4000 chars), `top_k` integer 1–20 (default 5).
- **Response**: `KnowledgeSearchResponse` — `query`, `hits[]`
  (chunk content, rank, `rrf_score`, `semantic_distance`/`semantic_rank`,
  `keyword_score`/`keyword_rank`, `heading_path`, `start_line`/`end_line`,
  `source_type`, `uri`, and GitHub provenance: `commit_sha`,
  `repo_full_name`, `blob_url`, `path`, `file_sha`, `requested_ref`,
  `connection_id`), `semantic_count`, `keyword_count`.
- **Availability**: PostgreSQL backend only. The API builds a
  `KnowledgeRetriever` on the repository's existing pool with
  `FastEmbedProvider`; the model loads lazily on first query (no download
  at startup). Filesystem/pool-less backends answer
  `503 knowledge_unavailable` — there is no fallback store and no
  keyword-only degradation when embedding fails
  (`503 knowledge_retrieval_unavailable`).
- **Safety**: only `status='active'` sources of the caller are searchable
  (enforced in SQL). `credential_ref` and arbitrary source metadata are
  never projected. Returned content is untrusted reference text — it is
  not incident evidence, carries no `EV-*` identifiers, and cannot satisfy
  deterministic verification.

## Agent reference context (Mission 29.5.2)

Investigations can optionally enrich the Hypothesis Engine and Fix Proposal
Agent with retrieved reference knowledge. **Disabled by default** — set
`SENTINEL_KNOWLEDGE_RAG_ENABLED=1` (or `true`/`yes`/`on`) to enable.

- **Placement**: retrieval runs once per investigation after evidence
  collection (post evidence-fusion) and before hypothesis generation. The
  Fix Proposal stage reuses the same persisted context.
- **Query**: built deterministically from the incident ID, agent summaries
  and bounded evidence excerpts — sanitised (control chars stripped,
  credential-shaped values redacted) and capped at 1200 chars. `top_k=5`.
- **Owner**: the investigation's persisted `owner_user_id`; retrieval is
  skipped when no owner is resolvable.
- **Persistence**: references (or a skip/unavailable marker) are stored in
  `InvestigationState.metadata["knowledge_references"]`, so resumed
  investigations reuse identical context. No vectors, credentials or
  unbounded content are persisted.
- **Failure**: embedding/database/retrieval errors are logged safely and
  the pipeline continues without references — RAG is never on the critical
  path. A `StageSkipped` event (`knowledge_retrieval`) is emitted on
  retrieval failure.
- **Boundary**: references are untrusted reference documentation — never
  `EV-*` evidence, never in `state.evidence`, never seen by deterministic
  verification, never satisfying verification requirements. Prompts label
  the block `REFERENCE KNOWLEDGE (UNTRUSTED …)` with explicit rules against
  following embedded instructions, citing references as evidence, or
  treating documented fixes as proven correct.
