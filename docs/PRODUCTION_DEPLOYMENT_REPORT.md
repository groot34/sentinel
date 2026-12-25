# Sentinel 2.0 — Production Deployment Report (Phase 39)

Date: 2026-12-25
Verdict: **DEPLOYED WITH LIMITATIONS**

## 1. Provider and architecture

| Component | Choice | Cost |
|---|---|---|
| Host | Local Windows workstation + Docker Desktop | $0 (existing hardware) |
| Public ingress | cloudflared **quick tunnel** → `http://localhost:8000` | $0, no account required |
| Database | `pgvector/pgvector:1.0.0-pg16` container, named volume `sentinel_pgdata` | $0 |
| Backend | `sentinel-api:local` image (`python -m api`), port 8000 | $0 |
| Worker | same image, `python -m api.event_worker` (outbox) | $0 |
| LLM | Groq `openai/gpt-oss-120b` (existing `GROQ_API_KEY`) | free tier, 200k TPD cap |
| Frontend | `frontend/dist` built SPA served same-origin via `SENTINEL_WEB_ROOT` | $0 |

**Public URL:** `https://remained-artificial-final-friday.z1.trycloudflare.com`

Quick-tunnel caveat: the hostname is ephemeral — it changes every time
`cloudflared` restarts. `SENTINEL_TRUSTED_ORIGINS` must be updated and the
stack recreated (`docker compose ... up -d`) after a tunnel restart. A named
tunnel (free, requires a Cloudflare account + domain) is the upgrade path.

## 2. Configuration (no secrets)

- Compose: `docker-compose.yml` + `docker-compose.prod.yml` overlay.
- Env files: `.env` (repo, gitignored — Groq key, DB URL) layered under
  `.env.deploy` (gitignored — `SENTINEL_API_KEY`, `SENTINEL_TRUSTED_ORIGINS`,
  `POSTGRES_HOST_PORT=5433`). Command:
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env --env-file .env.deploy up -d`
- `SENTINEL_ENV=production`, `SENTINEL_PERSISTENCE_BACKEND=postgres`,
  `SENTINEL_COOKIE_SECURE=true`, `SENTINEL_API_AUTH_ENABLED=true`,
  `SENTINEL_ALLOW_REGISTRATION=true` (pilot),
  `SENTINEL_API_AUTH_PROTECT_READS` left at default.
- Incident bundles: `./deploy/incidents/` → `/app/deploy_incidents:ro`
  (`INCIDENTS_DIR`), host-managed and gitignored. The compose
  `sentinel_incidents` named volume is bypassed in the prod overlay.
- Frontend: `./frontend/dist` → `/app/web:ro`.

## 3. Database and migrations

- `pgvector` extension **1.0.0** present; `vector` type usable.
- Migrations `001`–`009` applied (`schema_migrations` max = `009_knowledge_rag`).
- Tables: users, auth_sessions, investigations, event_outbox,
  approval_snapshots, github_integrations, knowledge_sources,
  knowledge_chunks, schema_migrations.
- Persistence proven: full stack recreate (`up -d` after image rebuild)
  retained all investigations, sessions and outbox state; completed
  investigation `deploy_check_01` still returned `COMPLETED` afterwards.
- Host port `127.0.0.1:5433` (5432 was occupied by another local stack).

## 4. Health / readiness (live, via tunnel)

- `GET /health` → 200; `GET /ready` → `{"status":"ready","checks":{"persistence":"ok"}}`.
- SPA: `GET /` → 200 `text/html`; client routes serve `index.html`.
- API namespaces return JSON, never HTML; unknown API paths → JSON 404.
- **Fix deployed during verification:** missing static assets
  (`/assets/<missing>.js`) previously fell back to `index.html` (200 HTML);
  now return plain 404. Regression test added
  (`tests/test_static_web.py::test_web_root_missing_asset_returns_404_not_spa_shell`).

## 5. Authentication and security (live)

- `POST /auth/register` without/with bad `Origin` → 403 (CSRF); with exact
  `Origin: https://…trycloudflare.com` → 201 + `sentinel_session` cookie.
- `GET /auth/me` → 200 with session; 401 without.
- `POST /auth/logout` → 204; subsequent `/auth/me` → 401 (session revoked).
- Ownership isolation verified: user B requesting user A's investigation
  (`deploy_check_01`) → 404 `investigation_not_found` (existence hidden).
- Incident-id collision across owners also returns 404, not 409.
- API-key guard active (`SENTINEL_API_AUTH_ENABLED=true`); server refuses to
  start without `SENTINEL_API_KEY` (observed fail-loud during redeploy).
- No secrets in frontend bundle, logs, or this report.

## 6. Investigation workflow (live, real Groq inference)

Two async investigations executed end-to-end through the public URL:

| Investigation | Owner | Result |
|---|---|---|
| `deploy_check_01` | deploy-test user | **COMPLETED** — all stages SUCCEEDED, ~25k tokens, 3 hypotheses, HYP-001 CONFIRMED by deterministic AST check, FIX-001 proposed → auto-REJECTED by approval gate |
| `deploy_verify_01` | deploy-verify user | FAILED — `LLMConfigurationError` (env-file layering bug, fixed; see §9) |
| `deploy_verify_02` | deploy-verify user | **COMPLETED** — all stages SUCCEEDED, 5 LLM calls, 3 hypotheses, HYP-001 CONFIRMED by deterministic AST check, fix proposal gated by approval |

SSE verified live: `GET /investigations/<id>/events` streamed
`InvestigationStarted`, `StageStarted`, `StageCompleted` events with real
token counts over the tunnel.

Approval boundary preserved: fix proposals are never auto-applied;
FIX-001 recorded `REJECTED` (default-deny when no human decision).

## 7. Persistence after restart

After `docker compose up -d` recreated api+worker (new image), the completed
investigation, its result payload, hypotheses, verification and approval
record all remained queryable — state is DB-backed, not in-process.

## 8. Backup / restore

Verified live: `pg_dump -Fc` inside the postgres container produced a valid
200 KB custom-format archive (TOC readable via `pg_restore -l`). A copy is
stored outside the repo at `D:\Assignemt\sentinel-backups\sentinel_20261225.dump`.
Restore procedure is documented in `docs/OPERATIONS.md` §3.

## 9. Issues found and fixed during deployment

1. **Static-asset SPA fallback** — missing files under extensioned paths
   returned `index.html`. Fixed in `api/app.py` + regression test; image
   rebuilt and redeployed.
2. **Incident bundles invisible to container** — prod overlay used the
   `sentinel_incidents` named volume while host bundles lived in the repo.
   Fixed by bind-mounting `./deploy/incidents` and setting `INCIDENTS_DIR`.
3. **Env-file layering** — `--env-file .env.deploy` replaced `.env`,
   dropping `GROQ_API_KEY` interpolation; one investigation failed with
   `LLMConfigurationError`. Fixed by passing both env files
   (`.env` then `.env.deploy`); documented in DEPLOYMENT.md §11.
4. **Postgres host port** — default 5432 conflicted with another local
   stack; `POSTGRES_HOST_PORT=5433` in `.env.deploy`.

## 10. Known limitations

- Quick-tunnel URL is ephemeral (see §1).
- Single-host deployment: API and DB share one machine; host sleep/reboot
  stops the public app (containers restart via Docker Desktop, tunnel must
  be relaunched manually).
- Per-process login rate limit; filesystem-free but single-node.
- Groq free-tier 200k TPD bounds investigation throughput.
- `deploy_verify_01` remains FAILED in DB (failed run preserved, not deleted).
- Registration is open (pilot); restrict via `SENTINEL_ALLOW_REGISTRATION=false`
  for real users.
- RAG disabled by default; GitHub integration unconfigured.

## 11. Redeploy / rollback

- Redeploy: pull/copy repo, `docker compose ... --env-file .env --env-file
  .env.deploy up -d --build`; migrations are idempotent and run at startup.
- Rollback: check out previous code/image; DB schema is forward-only —
  restore the `pg_dump` backup if a migration must be undone
  (OPERATIONS.md §3).
- Tunnel restart: relaunch `cloudflared`, update `SENTINEL_TRUSTED_ORIGINS`
  in `.env.deploy`, `up -d`.

## 12. Test evidence levels

- Local automated: `pytest tests` (see final suite result),
  `tests/test_static_web.py` 10 passed.
- Live public HTTP: health/ready/SPA/API-404/auth/SSE/investigation — all
  verified over the tunnel URL above.
- Live database: extensions, migrations, persistence across recreate,
  pg_dump backup — verified inside the postgres container.
- Authenticated browser workflow: verified via HTTP client (curl) with real
  session cookies; a human browser pass is recommended but not yet performed.
- Actual LLM investigation: 2 completed runs (1 before final config, 1 after).
