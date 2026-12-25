# Sentinel 2.0 — Cloud Split Deployment (Vercel + Render + Neon)

Topology: **Vercel** serves the React SPA · **Render** runs the Starlette
API · **Neon** provides persistent PostgreSQL 16 + pgvector.

```
Browser ──HTTPS──> sentinel-xxx.vercel.app   (static SPA, vercel.json SPA fallback)
     │ fetch/EventSource (credentials: include)
     └──HTTPS──> sentinel-api.onrender.com   (Starlette API, CORS exact-origin)
                        │
                        └──TLS──> Neon Postgres (SENTINEL_DATABASE_URL?sslmode=require)
```

All three have usable free tiers. Costs: **$0**. No credit card required
for any of them (verify current terms — free tiers change).

## Why these pieces

- **Same-origin is not possible** across Vercel+Render, so the backend now
  supports opt-in credentialed CORS (`SENTINEL_CORS_ORIGINS`) and
  `SameSite=None` session cookies (`SENTINEL_COOKIE_SAMESITE=none`,
  requires `SENTINEL_COOKIE_SECURE=true`). Both are off by default —
  same-origin deployments are unaffected.
- **EventSource** sends the session cookie cross-origin only with
  `withCredentials: true` (frontend sets it; backend CORS allows it).
- **Neon** free tier: persistent Postgres, `vector` extension supported,
  no 30-day expiry (unlike Render's free Postgres).
- **Render free web service sleeps** after ~15 min idle — cold start
  ~30–60 s. Fine for demos; use a paid instance for always-on.

## 1. Neon (database)

1. neon.tech → sign up (GitHub/Google) → create project `sentinel`.
2. Copy the connection string (pooler or direct). Use the **direct**
   endpoint for migrations reliability; either works for the app.
3. Enable extensions in the Neon SQL editor:
   ```sql
   CREATE EXTENSION IF NOT EXISTS vector;
   ```
4. Connection string for Render:
   `postgresql://<user>:<pass>@<host>/<db>?sslmode=require`
   (append `channel_binding=require` only if Neon asks for it).

Migrations 001–009 apply automatically at API startup
(`initialize_schema` is idempotent and ordered).

## 2. Render (API)

1. render.com → sign up → **New → Blueprint** → connect the GitHub repo.
   `render.yaml` at the repo root configures the web service
   (`runtime: docker`, `healthCheckPath: /ready`, `plan: free`).
2. Fill the `sync:false` env vars in the Render dashboard:

   | Var | Value |
   |---|---|
   | `SENTINEL_DATABASE_URL` | Neon conn string + `?sslmode=require` |
   | `GROQ_API_KEY` | existing Groq key |
   | `SENTINEL_API_KEY` | `python -c "import secrets;print(secrets.token_urlsafe(32))"` |
   | `SENTINEL_TRUSTED_ORIGINS` | `https://<app>.vercel.app` |
   | `SENTINEL_CORS_ORIGINS` | same Vercel origin |

   Fixed values are already in `render.yaml` (postgres backend, samesite
   none, secure cookies, registration closed, ingestion enabled, RAG off).
3. Deploy. First boot runs migrations; `/ready` goes green when the DB is
   reachable. Note the `https://sentinel-api-xxxx.onrender.com` URL.

**Worker:** `api.event_worker` delivers outbox events to an in-process
EventBus that nothing in the HTTP path consumes — SSE reads durable
events straight from Postgres. The worker is therefore **not required**
for this deployment. If outbox delivery guarantees are needed later, run
it as a separate always-on process (Render background workers are paid).

**Incident bundles:** Render containers are ephemeral — there is no
persistent `incidents/` volume. `SENTINEL_ALLOW_INCIDENT_INGESTION=true`
is set so bundles are uploaded via `POST /incidents` (JSON-inline) and
live in container storage until the next deploy/restart. Re-ingest after
each redeploy. Investigations, events, sessions and results persist in
Neon regardless.

## 3. Vercel (frontend)

1. vercel.com → sign up → **Add New → Project** → import the repo.
2. Framework preset: **Other**. `vercel.json` already sets
   `outputDirectory: frontend/dist`, install/build commands and the SPA
   rewrite fallback.
3. Environment variable (Production):
   `VITE_SENTINEL_API_BASE_URL` = `https://<service>.onrender.com`
   (no trailing slash). This is baked into the bundle at build time —
   rebuild after changing it.
4. Deploy → `https://<project>.vercel.app`.
5. Update Render's `SENTINEL_TRUSTED_ORIGINS` + `SENTINEL_CORS_ORIGINS`
   to that exact origin and redeploy the API.

## 4. Verify

```bash
API=https://<service>.onrender.com
WEB=https://<project>.vercel.app

curl $API/ready                                   # {"status":"ready",...}
curl -H "Origin: $WEB" $API/health -i | grep -i access-control   # ACAO=$WEB
curl -X OPTIONS $API/auth/login -H "Origin: $WEB" \
     -H "Access-Control-Request-Method: POST" -i | head -5       # 204 + CORS
```

Then in the browser: open `$WEB` → register is closed, so an operator
must create the first account — temporarily set
`SENTINEL_ALLOW_REGISTRATION=true` on Render, register, set it back.
Login → dashboard → create investigation (ingest bundle first via
`POST /incidents` if needed) → watch SSE.

## 5. Operational notes

- **Cold starts:** first request after idle may take ~1 min on free
  Render. `/ready` warms it.
- **SSE through Render:** works (Render supports streaming responses);
  the free-tier sleep can drop idle streams — the frontend reconnects
  automatically.
- **Backup:** Neon dashboard → Branches → snapshot, or
  `pg_dump "$SENTINEL_DATABASE_URL" -Fc > backup.dump`.
- **Secrets:** never in `vercel.json`/`render.yaml` — dashboard env only.
- **Rollback:** Render → deploy previous commit/image; Neon point-in-time
  restore via branching.

## 6. Limitations of this topology

- Two vendors, two dashboards; env must be kept in sync manually.
- Render free sleeps; Neon free has compute limits (0.5 GB storage,
  autosuspend) — fine for pilot/demo scale.
- Incident bundles ephemeral (see above).
- Groq quota unchanged (200k TPD shared across deployments).
