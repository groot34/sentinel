# Phase 38 — Release Readiness Report

## 1. Executive summary

Release-readiness audit of Sentinel 2.0 found the codebase already hardened
through Missions 1–37 (auth, CSRF, ownership, ingestion limits, SSRF guards,
secret redaction, outbox leases, SSE lifecycle, non-root containers, CI).
One genuine deployment gap existed — **no way to serve the built frontend in
production** — fixed via optional same-origin SPA serving
(`SENTINEL_WEB_ROOT`). Configuration discoverability gaps in `.env.example`
fixed. Full backend suite, frontend build/tests and Compose config validated.
Verdict: **READY WITH DOCUMENTED LIMITATIONS**.

## 2. Git state

Start: `main` @ `ab98d65`, dirty — M37.x modified + untracked files (all
preserved). End: same HEAD, same preserved set plus Phase-38 additions:
modified `api/app.py`, `api/__main__.py`, `.env.example`; new
`tests/test_static_web.py`, `docs/{DEPLOYMENT,OPERATIONS,RELEASE_READINESS,
PHASE_38_RELEASE_READINESS_REPORT}.md`. No staging/commit/push. The
pre-existing CRLF-only `inc_01` sentinel_final change untouched.

## 3. Components inspected

Backend: `api/app.py` (factory, lifespan, shutdown), `__main__.py` (entry,
env loading, fail-closed config), `auth.py` (API-key middleware),
`session_auth.py` (cookie sessions, CSRF, login rate limit), `rate_limit.py`,
`routes.py` (investigations, SSE stream, approval, GitHub, knowledge —
ownership via `resolve_user_id`/`owned_investigation`), `identity.py`,
`errors.py` (redaction), `agents/bundle_ingest.py` + `bundle_validator.py`
(limits, path safety), `core/integrations/github_client.py` (host-pinned,
HTTPS-only, token hygiene), `core/persistence/*` (migrations 001–009,
postgres pool, sessions, outbox), `api/event_worker/worker.py` (claims,
retry, lease recovery), `core/logging_config.py`.

Frontend: `vite.config.ts` (dev proxy, SSE passthrough), `api/client.ts`
(base URL, error mapping), auth context, RequireAuth, all pages/components —
covered by 242 vitest tests.

Infrastructure: `Dockerfile` (non-root uid 10001, healthcheck, runtime-only
deps), `docker-compose.yml` (pgvector pg16, api+worker, healthchecks, limits,
loopback DB port), `.github/workflows/ci.yml` (offline/postgres/container
jobs), `core/persistence/sql/001–009`.

## 4. Findings

**Critical:** none.

**High:**
- H1 — No production frontend serving path (fixed, §5).

**Medium:**
- M1 — `.env.example` omitted session-auth/identity/RAG vars (fixed).
- M2 — No production deployment documentation (fixed — DEPLOYMENT.md).

**Low:**
- L1 — Per-process login rate limiter; multi-replica needs edge limiting
  (documented; pre-existing explicit design note).
- L2 — `protect_reads` incompatible with headerless `EventSource` (documented;
  session-cookie auth is the intended browser path).
- L3 — Compose file carries dev-default credentials; production requires env
  overrides (documented, not code-fixed — parameterized already).

## 5. Fixes implemented

- `api/app.py`: `web_root` param + `SENTINEL_WEB_ROOT` env. When configured,
  a catch-all GET route (appended last, API routes keep precedence) serves
  files under the resolved root; unknown non-API paths return `index.html`.
  API prefixes (`health ready auth incidents investigations integrations
  knowledge`) never fall through to the SPA shell — they 404 JSON.
  `resolve()`+`relative_to` containment blocks traversal. Missing dir or
  missing `index.html` → `ValueError` at startup (fail loud). Unset →
  byte-identical previous behaviour.
- `api/__main__.py`: documented `SENTINEL_READINESS_TIMEOUT_SECONDS`,
  `SENTINEL_WEB_ROOT`.
- `.env.example`: added session auth (`SENTINEL_ALLOW_REGISTRATION`,
  `SENTINEL_TRUSTED_ORIGINS`, `SENTINEL_COOKIE_SECURE`), identity
  (`SENTINEL_DEFAULT_USER_ID`, `SENTINEL_API_KEY_USER_ID`), RAG flag
  (`SENTINEL_KNOWLEDGE_RAG_ENABLED`) and `SENTINEL_WEB_ROOT` sections.
- `tests/test_static_web.py`: 9 tests — index/assets, SPA fallback,
  API non-shadowing, API-prefix 404 JSON, traversal rejection, startup
  failures, disabled default, env-var path.

## 6. Security assessment

Verified, not assumed: fail-closed auth config; `hmac.compare_digest` key
check; duplicate Authorization/cookie rejection; Origin-exact CSRF on all
cookie mutations + `/auth/*`; HttpOnly+SameSite=Lax+Secure-default cookies;
session validation fail-closed; per-IP+account login limiting; ingestion
off by default with file/byte/request caps and `.`/`..` path rejection;
GitHub client pinned to `https://api.github.com` with token redaction in
errors; ownership checks precede every resource read incl. SSE; secret
redaction in error handlers. No new attack surface: SPA handler is GET-only,
containment-checked, and cannot shadow API routes.

## 7. Reliability assessment

Lifespan-owned shutdown (idempotent, per-resource isolation, blocking calls
off-loop); readiness runtime with bounded probes; PG pool lifecycle; outbox
atomic claims + in-DB retry backoff + abandoned-claim recovery; execution
leases + resume; SSE keyset pagination, cursor resolution, keepalives,
disconnect handling, terminal draining, `asyncio.to_thread` DB access;
worker requires postgres outright; migrations idempotent and ordered.
Partial-investigation resume path exercised in M37.9/37.10.

## 8. Frontend assessment

React 19 + TS 5.8 + Vite 6 build clean; 242 tests pass covering auth guards,
login/register, dashboard, create-investigation (incl. GitHub connect
states), workspace, SSE hook, evidence/hypothesis/proposal/approval
components, knowledge page. UX states (loading/empty/error/retry) present
and tested. No changes needed.

## 9. Infrastructure assessment

Dockerfile: pinned runtime deps, non-root, no secrets/tests copied,
healthcheck, graceful SIGTERM. Compose: pgvector image, healthchecks,
depends_on conditions, resource limits, loopback DB binding, restart
policies — production-suitable once env credentials are overridden.
CI: three jobs (offline, live postgres, container smoke). Migrations
documented + idempotent runner verified in code.

## 10. Validation commands and results

| Command | Result |
|---|---|
| `pytest tests` | 2731 passed, 11 skipped, 0 errors (233.86s) |
| `pytest tests/test_app_lifecycle.py tests/test_api_auth.py tests/test_static_web.py` | 96 passed |
| `cd frontend && npm run build` | clean (tsc + vite, 365 kB bundle) |
| `cd frontend && npm test` | 242 passed / 25 files |
| `docker compose config` | valid |
| `python -m eval.run_sentinel_eval --rescore` | 10 incidents rescored offline |

Not run: live PG tests (no DB at 127.0.0.1:5433 — skipped by probe);
Docker image build (daemon not exercised this phase; CI container job
covers it); live Groq inference (not needed for readiness).

## 11. Known limitations

- Session auth and durable events require the postgres backend; filesystem
  mode is single-identity dev only.
- Login rate limiting is per-process.
- No CORS — deployment must be same-origin (SPA serving or reverse proxy).
- `protect_reads` + headerless SSE conflict (documented).
- Groq free-tier TPD (~200k/day) bounds investigation throughput.
- HF provider remains experimental.
- RAG disabled by default; enabling requires PG + migration 009 + embedding
  model download on first use.

## 12. Deployment readiness verdict

**READY WITH DOCUMENTED LIMITATIONS** — deploy per `docs/DEPLOYMENT.md`
(postgres backend, real credentials, `SENTINEL_TRUSTED_ORIGINS`, auth
enabled, migrations applied, `/ready` green).

## 13. Phase 39 recommendation

Execute the first real deployment per DEPLOYMENT.md on a low-cost host
(single VPS or free-tier container + managed/free Postgres), then a
supervised pilot: register users, run 2–3 real incident bundles, exercise
SSE/approval/resume paths, and capture operational findings into
OPERATIONS.md. Do not expand features before pilot telemetry exists.
