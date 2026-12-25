# Sentinel 2.0 — Deployment Guide

How to deploy Sentinel for real use. Two supported topologies:

- **Single container** — API serves the built SPA same-origin (`SENTINEL_WEB_ROOT`).
- **Split** — API container + any static host/reverse proxy for `frontend/dist`.

Both require PostgreSQL 16 + pgvector for anything beyond trivial local use:
session auth, durable event history (SSE), ownership isolation, knowledge RAG
and the outbox worker all depend on it.

## 1. Prerequisites

- Docker + Docker Compose (or any PostgreSQL 16 with the `vector` extension).
- A Groq API key (`GROQ_API_KEY`) — required for investigations. Optional:
  `SENTINEL_LLM_PROVIDER=hf` for local-model experiments (not recommended for
  production; see README limitations).
- Optional: `SENTINEL_GITHUB_TOKEN` — read-only fine-grained PAT if the GitHub
  integration will be used.

## 2. Environment variables

All variables are documented in `.env.example` (copied to `.env`; real shell
env vars take precedence). Minimum production set:

| Variable | Production value | Notes |
|---|---|---|
| `SENTINEL_PERSISTENCE_BACKEND` | `postgres` | filesystem backend has no sessions/SSE/outbox |
| `SENTINEL_DATABASE_URL` | real DSN | never commit real credentials |
| `POSTGRES_PASSWORD` | strong random | compose dev default is `sentinel_dev_password` — MUST override |
| `GROQ_API_KEY` | secret | required for investigations |
| `SENTINEL_API_AUTH_ENABLED` | `true` | API-key guard for non-browser clients |
| `SENTINEL_API_KEY` | strong random | required when auth enabled; server refuses to start without it |
| `SENTINEL_ALLOW_REGISTRATION` | `true`/`false` | self-signup; decide deliberately |
| `SENTINEL_TRUSTED_ORIGINS` | `https://your-ui-origin` | REQUIRED when UI is cross-origin or cookie auth is used; defaults are localhost-only |
| `SENTINEL_COOKIE_SECURE` | `true` | keep true behind HTTPS; only disable for local HTTP |
| `SENTINEL_WEB_ROOT` | `frontend/dist` | optional same-origin SPA serving |
| `SENTINEL_DEFAULT_USER_ID` | e.g. `service` | dev-mode identity; never `legacy` |
| `SENTINEL_API_KEY_USER_ID` | service account name | identity API-key callers map to |
| `INCIDENTS_DIR` | `/app/incidents` in compose | bundle root |
| `LOG_LEVEL` | `INFO` | |

Do NOT set `SENTINEL_API_AUTH_PROTECT_READS=true` unless every client (including
the browser SSE `EventSource`, which cannot send `Authorization`) has a session
cookie — see README Web UI limitations.

## 3. Docker deployment

`docker-compose.yml` runs postgres + API + outbox worker. It is labelled
"local development" because of its **default credentials** — with real env
values it is production-suitable: non-root containers (uid 10001), healthchecks,
restart policies, resource limits, loopback-only Postgres port binding.

```bash
# .env (never commit)
POSTGRES_PASSWORD=<strong random>
SENTINEL_DATABASE_URL=postgresql://sentinel:<same>@postgres:5432/sentinel_db
GROQ_API_KEY=...
SENTINEL_API_AUTH_ENABLED=true
SENTINEL_API_KEY=<strong random>
SENTINEL_ALLOW_REGISTRATION=true
SENTINEL_TRUSTED_ORIGINS=https://your-domain.example.com
SENTINEL_WEB_ROOT=/app/web          # see step 4
SENTINEL_PERSISTENCE_BACKEND=postgres

# Build + start
docker compose up -d --build postgres sentinel-api sentinel-worker

# Apply migrations (idempotent, ordered 001→009)
docker compose exec sentinel-api python -m core.persistence.schema apply
# or from host against exposed port:
# python -m core.persistence.schema apply --url "$SENTINEL_DATABASE_URL"
```

Notes:
- Compose does **not** run migrations — apply them explicitly (above). The
  runner is idempotent and tracks applied versions.
- Postgres publishes only on `127.0.0.1` — reachable from the host for admin,
  not from the network. Keep it that way; the API/worker reach it internally.
- The API port binding `${SENTINEL_API_HOST_PORT:-8000}:8000` listens on all
  host interfaces. Front it with a TLS-terminating reverse proxy
  (Caddy/nginx/Traefik) and set `SENTINEL_TRUSTED_ORIGINS` +
  `SENTINEL_COOKIE_SECURE=true` accordingly.

## 4. Frontend build + serving

```bash
cd frontend
npm ci
npm run build          # tsc --noEmit && vite build → dist/
```

Two serving options:

**A. Same-origin via the API (simplest).** Make `dist/` reachable inside the
API container and set `SENTINEL_WEB_ROOT`. With the stock Dockerfile the
frontend is not copied in — either bind-mount it
(`- ./frontend/dist:/app/web:ro` + `SENTINEL_WEB_ROOT=/app/web`) or build a
small variant image. The API then serves `index.html` for any non-API GET —
no CORS needed, cookies stay first-party.

**B. Reverse proxy.** Serve `dist/` statically (nginx/Caddy) and proxy the API
prefixes (`/health /ready /auth /incidents /investigations /integrations
/knowledge`) to the API. Then set `VITE_SENTINEL_API_BASE_URL` **empty** at
build time is wrong for split origins — instead keep the UI same-origin with
the proxy and leave the variable unset. Do NOT point the browser directly at
the API cross-origin: the backend has no CORS middleware by design; cookie
auth + CSRF assume same-origin or a trusted-origin proxy.

## 5. Migrations

`core/persistence/sql/001…009` are applied in order by
`python -m core.persistence.schema apply` (see `core/persistence/schema.py`).
The command is idempotent — safe to re-run; it records applied versions.
Rollback is **restore-from-backup**, not down-migrations: take a `pg_dump`
before upgrading (see OPERATIONS.md).

pgvector: migration 009 needs the `vector` extension — the compose image
`pgvector/pgvector:1.0.0-pg16` provides it. On vanilla Postgres run
`CREATE EXTENSION IF NOT EXISTS vector;` first.

## 6. Health checks

- `GET /health` — liveness, always public.
- `GET /ready` — readiness: verifies the configured persistence backend
  (and pool) within `SENTINEL_READINESS_TIMEOUT_SECONDS` (default 2s).
  Returns 503 while the DB is unreachable — use it for load-balancer
  draining and deploy verification.
- Container `HEALTHCHECK` in the Dockerfile probes `/ready`.

## 7. Startup order

1. Postgres healthy (`pg_isready` / compose healthcheck).
2. `python -m core.persistence.schema apply` (once, idempotent).
3. `sentinel-api` and `sentinel-worker` — worker hard-requires postgres.

## 8. Verification checklist after deploy

```bash
curl -fsS https://your-domain/health
curl -fsS https://your-domain/ready          # 200 = DB reachable
curl -fsS https://your-domain/               # SPA shell (if web root set)
# register/login via UI, create investigation, watch SSE progress
```

## 9. Troubleshooting

- **API exits at startup**: check stderr — `AuthConfigurationError` (auth on,
  no key), `PersistenceError` (bad DSN/backend), `ValueError` (bad
  `SENTINEL_WEB_ROOT` or `SENTINEL_TRUSTED_ORIGINS`).
- **Login fails / session never sticks**: `SENTINEL_PERSISTENCE_BACKEND` must
  be `postgres` (session stores are DB-only) and migrations 007–008 applied.
- **CSRF 403 on mutations**: `Origin` header must exactly match an entry in
  `SENTINEL_TRUSTED_ORIGINS`.
- **SSE stalls**: requires postgres backend + worker running; check
  `docker compose logs sentinel-worker`.
- **429 from Groq**: free-tier TPD limit (200k tokens/day); pipeline stages
  resume from cache — see OPERATIONS.md.

## 10. Rollback

- App rollback: redeploy previous image; schema is forward-only — restore
  `pg_dump` backup if a migration must be undone.
- Config rollback: env vars are read at process start; fix `.env` and
  `docker compose up -d` again. No in-place state migration needed.

## 11. Live pilot deployment (Phase 39 — actual instance)

The first real deployment runs on a single Windows host with Docker Desktop:

- **Public URL:** `https://employer-salt-desktops-plugins.trycloudflare.com`
  (cloudflared quick tunnel — free, no account; URL changes on tunnel restart).
- **Stack:** `docker-compose.yml` + `docker-compose.prod.yml` override,
  env file `.env.deploy` (gitignored; holds `SENTINEL_API_KEY`,
  `SENTINEL_TRUSTED_ORIGINS`, `POSTGRES_HOST_PORT=5433`).
- **Services:** `postgres` (pgvector/pgvector:1.0.0-pg16, named volume
  `sentinel_pgdata`, host port 5433), `sentinel-api` (port 8000, serves SPA
  from `./frontend/dist` via `SENTINEL_WEB_ROOT`), `sentinel-worker`
  (outbox event worker).
- **Incident bundles:** `./deploy/incidents/` bind-mounted read-only at
  `/app/deploy_incidents` (`INCIDENTS_DIR`); the compose named volume
  `sentinel_incidents` is NOT used in the prod overlay. Add bundles by
  copying a validated bundle directory into `deploy/incidents/`.
- **Secrets:** `GROQ_API_KEY` comes from the repo `.env` (never committed);
  `SENTINEL_API_KEY` lives only in `.env.deploy`.
- **Registration:** closed (`SENTINEL_ALLOW_REGISTRATION=false` in
  `.env.deploy`, Phase 40). Pilot accounts were created while it was open;
  login still works, `POST /auth/register` now returns 403
  `registration_disabled`. Re-enable only for a controlled window.
- **Start/stop:**
  `docker compose -f docker-compose.yml -f docker-compose.prod.yml --env-file .env --env-file .env.deploy up -d`
- **Tunnel:** `cloudflared tunnel --url http://localhost:8000` (quick tunnel;
  for a stable hostname a named tunnel + domain is required — out of scope
  for the free pilot).
- Full details: `docs/PRODUCTION_DEPLOYMENT_REPORT.md`.
