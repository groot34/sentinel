# Release Readiness Assessment — Phase 38

Date: 2026-10-25. Branch `main` @ `ab98d65` + uncommitted M37.x work.

## Architecture summary

Python 3.12 / Starlette API (`api/`) + React 19 / Vite SPA (`frontend/`) +
PostgreSQL 16/pgvector + transactional outbox worker + Docker Compose stack.
Multi-agent investigation pipeline with deterministic verification, human
approval boundary, session+API-key auth, CSRF, ownership isolation, SSE event
streaming, GitHub read-only integration, optional RAG (disabled by default).

## Findings and fixes

| # | Severity | Finding | Disposition |
|---|---|---|---|
| 1 | **High** | No production serving story for the SPA — dev relies on Vite proxy; no CORS middleware by design, so a split-origin deploy cannot work | **Fixed**: `SENTINEL_WEB_ROOT` / `web_root` param serves `frontend/dist` same-origin with SPA fallback; API namespaces guarded; 9 regression tests (`tests/test_static_web.py`) |
| 2 | Medium | `.env.example` missing session-auth, identity, RAG and web-root variables — operators cannot discover required prod config | **Fixed**: documented all missing vars with production guidance |
| 3 | Medium | Compose labelled dev-only; nothing documents which env vars MUST change for production | **Fixed**: DEPLOYMENT.md production table + checklist |
| 4 | Low | `api/__main__.py` env docstring incomplete | **Fixed**: added readiness + web-root vars |
| 5 | Info | In-process login rate limiter is per-process — multi-replica deployments need edge/WAF limiting | Documented in OPERATIONS.md (accepted limitation, pre-existing design note) |
| 6 | Info | `SENTINEL_API_AUTH_PROTECT_READS=true` blocks browser SSE (`EventSource` can't send Authorization) | Documented; session-cookie path is the intended browser auth anyway |

No critical security defects found: auth fails closed, CSRF Origin-checks all
cookie mutations + credential endpoints, session cookies are HttpOnly/
SameSite=Lax/Secure-by-default, API-key compare is `hmac.compare_digest`,
GitHub client is host-pinned HTTPS-only with token redaction, ingestion is
opt-in with byte/file limits and path-traversal guards, ownership checks
(`resolve_user_id`) cover all investigation/knowledge/connection routes, SSE
enforces ownership before streaming, error handlers redact secrets.

## Validation results (actual)

- `pytest tests` — **2731 passed, 11 skipped, 0 errors** (233s; PG live tests
  skipped via probe — no DB at 127.0.0.1:5433 in this environment).
- Focused: `test_app_lifecycle + test_api_auth + test_static_web` — 87+9 pass.
- Frontend: `npm run build` (tsc --noEmit + vite) — clean; `npm test` —
  **242 passed / 25 files**.
- `docker compose config` — valid. Docker 29.5.3 present; image build not run
  (no daemon verification performed this phase — CI container job covers it).
- Known suite fragility (pre-existing, not introduced): some `-k` subset runs
  fail on LLM provider-registry order dependence; full-suite order passes.

## Files changed this phase

- `api/app.py` — `web_root` param + `SENTINEL_WEB_ROOT` SPA serving
- `api/__main__.py` — docstring env vars
- `.env.example` — session auth, identity, RAG, web-root sections
- `tests/test_static_web.py` — new, 9 tests
- `docs/DEPLOYMENT.md`, `docs/OPERATIONS.md`, `docs/RELEASE_READINESS.md` — new
- `docs/PHASE_38_RELEASE_READINESS_REPORT.md` — this report's sibling

## Verdict: **READY WITH DOCUMENTED LIMITATIONS**

Backend starts with documented production config; frontend builds; auth,
ownership, CSRF, SSE, migrations, health/readiness and Docker config are
implemented and tested. Limitations: single-node rate limiting, no CORS
(mitigation: same-origin serving documented), Groq free-tier quota bounds
investigation throughput, PG-dependent features need the postgres backend.
