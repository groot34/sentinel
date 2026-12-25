# Sentinel 2.0 — Operations Guide

Day-2 operations: logs, backups, failure recovery, rate limits, maintenance.

## 1. Logs and diagnostics

- `LOG_LEVEL` controls `api`, `agents`, `core` loggers (DEBUG…CRITICAL;
  default INFO). Uvicorn keeps its own `--log-level`.
- API: `docker compose logs -f sentinel-api`. Worker:
  `docker compose logs -f sentinel-worker`.
- Investigation lifecycle is also durable: every stage transition and outbox
  event is persisted — `GET /investigations/{id}/events` (JSON) or the SSE
  stream (`Accept: text/event-stream`) replays history after reconnect via
  `Last-Event-ID`.
- Secrets hygiene: API keys, the GitHub token and DB credentials are never
  logged; error payloads pass through `redact_secret`. If you add logging,
  keep it that way — log identifiers, not payloads containing credentials.

## 2. Health and readiness

- `/health` — process alive.
- `/ready` — persistence backend reachable within
  `SENTINEL_READINESS_TIMEOUT_SECONDS` (default 2s, cap 30s). A blocked DB
  operation can outlive the HTTP deadline but stays bounded by readiness
  admission capacity.
- Compose healthcheck uses `/ready`; a 503 there means DB/pool trouble, not
  app crash.

## 3. Backup and restore (PostgreSQL)

```bash
# Backup
docker compose exec postgres pg_dump -U sentinel -Fc sentinel_db > sentinel_$(date +%F).dump

# Restore (into a fresh database — destructive, confirm first)
docker compose exec -T postgres pg_restore -U sentinel -d sentinel_db --clean --if-exists < sentinel_YYYY-MM-DD.dump
```

Also back up the `sentinel_incidents` volume (incident bundles) and, for
filesystem-backend deployments, `.sentinel_persistence/`.

Migrations are forward-only; there are no down-migrations. Restore =
`pg_dump`/`pg_restore`, not schema rollback.

## 4. Investigation recovery

- Investigations are leased (`execution lease`) and resumable:
  `POST /investigations/{id}/resume` re-runs from the last succeeded stage.
  Stage outputs persist in the repository; the eval runner's file caches are
  a separate mechanism (see EVALUATION.md).
- API restart mid-investigation: lease expiry lets another worker/replica
  reclaim; check `docker compose logs sentinel-api` for
  `lease`/`resume` lines.
- PARTIAL status means some stages failed — inspect
  `GET /investigations/{id}/result` stage errors before resuming.

## 5. Outbox recovery

- `sentinel-worker` claims outbox rows atomically (`claim_pending`),
  delivers at-least-once through the in-process EventBus, retries with
  in-DB exponential backoff + jitter (`schedule_retry`), max 5 attempts.
- Abandoned claims (crashed worker) are recovered after the visibility
  timeout (`DEFAULT_CLAIM_TTL_SECONDS` = 300s) via `release_expired_claims`.
- Delivery is **at-least-once** — consumers must be idempotent on `event_id`.
- Worker stuck/dead: events accumulate as `pending`; restart the worker —
  no data loss. Check `docker compose ps` and worker logs for claim errors.

## 6. Rate limits and quota behaviour

- **Login**: `LoginRateLimiter` — 5 attempts/min per IP *and* per account
  (in-process; see rate_limit.py deployment note for multi-instance).
- **Groq**: free tier ~200k tokens/day (TPD). On 429 the Groq client retries
  twice with backoff, then the stage fails → investigation PARTIAL.
  `eval` runner has `--fail-fast-on-rate-limit` (0 retries, 0 wait) for
  benchmark resumes; stage caches make resume cheap.
- **GitHub API**: read-only client honours `github_rate_limited` → HTTP 429;
  transient errors leave connection state untouched.
- **Ingestion**: disabled by default; when enabled, per-bundle limits
  (files/bytes/request) are env-configured — see `.env.example`.

## 7. Common failure scenarios

| Symptom | Likely cause | Action |
|---|---|---|
| `/ready` 503 | DB down/unreachable, pool exhausted | check postgres, `SENTINEL_PG_POOL_*` |
| Login 403 `csrf_rejected` | Origin not in `SENTINEL_TRUSTED_ORIGINS` | fix env, redeploy |
| 401 `ambiguous_credentials` | cookie + Authorization header together | client bug — send one credential |
| SSE no events | worker down or filesystem backend | run worker; use postgres backend |
| Investigation PARTIAL | stage error (LLM 429, timeout) | read stage error, `POST .../resume` |
| 503 `knowledge_unavailable` | filesystem backend / no pool | use postgres backend + migrations |
| GitHub 503 `github_not_configured` | `SENTINEL_GITHUB_TOKEN` unset | set token or ignore feature |

## 8. Maintenance

- **Dependency updates**: `pip install -r requirements-runtime.txt`
  (pinned); frontend `npm ci` from lockfile. Rebuild image, redeploy.
- **Schema upgrades**: add `NNN_*.sql`, run `schema apply` — ordering is
  by filename; never edit applied migrations.
- **Log rotation**: container logs via runtime; no app-level rotation.
- **Capacity**: pool sizing via `SENTINEL_PG_POOL_MIN/MAX_SIZE`,
  `SENTINEL_PG_POOL_TIMEOUT_SECONDS`; retry tuning via
  `SENTINEL_PG_RETRY_*`. Compose memory limits: api 1g, worker 512m.

## 9. What Sentinel will NOT do (by design)

- Apply patches automatically — approval records a decision only.
- Count RAG/knowledge retrieval as incident evidence.
- Accept credentials from clients for GitHub (server-side env only).
- Replace an existing incident bundle in place (conflict → new ID).
