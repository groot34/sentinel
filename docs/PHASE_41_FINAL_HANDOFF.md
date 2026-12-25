# Sentinel 2.0 — Final Handoff (Phase 41)

Date: 2026-12-25
Status: **HANDOFF COMPLETE WITH LIMITATIONS**

---

## A. Project overview

Sentinel is an AI-assisted incident investigation platform. An operator
submits an incident bundle (logs, metrics, code diff, optional compose
file); a multi-agent pipeline produces an evidence-grounded diagnosis:

```
Incident bundle → Logs → Metrics → Code → Evidence Fusion
→ Knowledge Retrieval (opt-in RAG) → Hypothesis Engine
→ Deterministic Verification → Fix Proposal → Human Approval
```

Principles enforced in code and verified live:

- **LLM output is never treated as fact.** Hypotheses are verified by
  deterministic checks (e.g. AST scans, evidence grounding); the UI shows
  CONFIRMED / REJECTED / inconclusive honestly.
- **RAG results never satisfy verification**; knowledge is labelled
  contextual, never incident evidence.
- **Approval never applies a patch.** Decisions are immutable records;
  the API returns "fix patch has not been applied" and bundle files are
  untouched (verified by diff in Phase 40).
- Session auth (HttpOnly cookies), exact-Origin CSRF, per-user ownership
  isolation on every resource including SSE, API-key guard for
  non-browser clients, fail-loud startup on bad security config.

Stack: Python/Starlette API + React 19/TS/Vite SPA served same-origin +
PostgreSQL 16/pgvector + transactional outbox worker + SSE.

## B. Current deployment

- Host: local Windows workstation, Docker Desktop.
- Stack: `docker-compose.yml` + `docker-compose.prod.yml`, env files
  `.env` (repo secrets) + `.env.deploy` (deployment secrets, gitignored).
- Services: `postgres` (pgvector 1.0.0-pg16, volume `sentinel_pgdata`,
  host port 127.0.0.1:5433), `sentinel-api` (:8000, serves SPA),
  `sentinel-worker` (outbox).
- Ingress: cloudflared **quick tunnel** → `http://localhost:8000`.
- Verified live at handoff: `GET /ready` → 200 `persistence: ok`.

### Start / stop / recover

```bash
# start everything
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  --env-file .env --env-file .env.deploy up -d

# start tunnel (prints a NEW https://*.trycloudflare.com URL)
cloudflared tunnel --url http://localhost:8000

# after tunnel restart: update SENTINEL_TRUSTED_ORIGINS in .env.deploy
docker compose -f docker-compose.yml -f docker-compose.prod.yml \
  --env-file .env --env-file .env.deploy up -d sentinel-api

# stop (data persists in volumes)
docker compose -f docker-compose.yml -f docker-compose.prod.yml down
# NOTE: `down` keeps named volumes; never `down -v`.

# after reboot: start Docker Desktop, then the two commands above.
```

Current public URL is whatever the running `cloudflared` process printed
— check its log / console output. As of this handoff:
`https://employer-salt-desktops-plugins.trycloudflare.com` (verified).

Incident bundles live in `deploy/incidents/` (gitignored), bind-mounted
read-only at `/app/deploy_incidents`. Add a bundle by copying a
validated bundle directory there — no rebuild needed.

## C. Demonstration guide (~6 minutes)

Prereqs: stack + tunnel running; a pilot account (registration is
closed — credentials held by the operator, not in the repo).

| # | Step | What to show | Caveat |
|---|------|--------------|--------|
| 1 | Open URL → `/login` | Sign-in page, session cookie | Registration disabled by design |
| 2 | Dashboard `/` | Owner-scoped investigation list; only own records | Other users' investigations invisible (404, not 403) |
| 3 | Open `deploy_verify_02` | COMPLETED workspace: 8/8 stages, token counts | Richest record — use first |
| 4 | Scroll workspace | Pipeline stages, agent-activity timeline, SSE event history grouped by stage | "Not streaming" is correct for finished runs |
| 5 | Evidence explorer | Filter by source (Logs/Metrics/Git diff/Code), search, per-item "Cited by"/"Verified by" links jumping to hypotheses | Knowledge refs are labelled contextual, never evidence |
| 6 | Hypothesis cards | CONFIRMED vs REJECTED vs inconclusive ("no discriminating check") — deterministic verification reasoning shown verbatim | Inconclusive is honest, not a bug |
| 7 | Fix proposal | FIX-001 patch diff, status APPROVED, notice "fix patch has not been applied" | Approval is a record only — nothing is written to the repo |
| 8 | Optional: `/knowledge`, `/connections` | Knowledge base management (empty state), GitHub connections (unconfigured) | RAG disabled by default |
| 9 | Optional live run | Submit new bundle via `/new` → watch RUNNING → SSE "Live" → refresh mid-run (state persists, no duplicate events) | Costs Groq quota (~20–25k tokens/run, 200k/day cap) |

Verified investigation IDs (all persisted, owner `deploy-verify` unless
noted):

- `deploy_verify_02` — COMPLETED, 3 hypotheses, HYP-001 CONFIRMED,
  FIX-001 APPROVED (patch not applied). **Primary demo record.**
- `deploy_ui_01` — COMPLETED via UI submission; demonstrates the create
  → live SSE → refresh-resume journey.
- `deploy_verify_01` — FAILED (`LLMConfigurationError`, preserved
  intentionally; shows honest failure state).
- `deploy_check_01` — COMPLETED, owned by `deploy-test` account
  (demonstrates cross-user isolation if a second login is available).

Do NOT run the 10-incident eval benchmark for a demo — quota and time.

## D. Validation evidence

| Check | Result |
|---|---|
| `pytest tests` (Phase 40) | 2742 passed, 11 skipped, 1 flaky SSE timing failure — passes isolated, unrelated to changes |
| `pytest tests/test_static_web.py` | 12 passed (SPA negotiation, cache headers, asset 404) |
| Frontend `npm test` | 241/242 passed; 1 timeout flake (`ResultPanel.realdata`, 2.65 s vs 5 s limit under load) — passes isolated |
| Frontend `npm run build` (tsc+vite) | clean, Phase 41 rebuild included mobile CSS fix |
| `docker compose config` | valid |
| Live HTTP (tunnel) | /health, /ready, SPA, JSON-404s, auth, CSRF, SSE, approval — all verified Phase 39/40 |
| Live DB | pgvector 1.0.0, migrations 001–009, persistence across recreates, pg_dump verified |
| Browser validation | Full journey tested in real browser (Phase 40) |
| Mobile validation | Phase 41: iframe-emulated viewports 375/390/768/1280 — overflow found and fixed; re-verified zero horizontal overflow on `/`, `/new`, workspace, `/knowledge`, `/connections` |

## E. Limitations

- **Ephemeral tunnel URL** — changes on every cloudflared restart;
  `SENTINEL_TRUSTED_ORIGINS` must be updated + API recreated.
- **Single host** — Docker Desktop sleep/reboot stops everything;
  tunnel needs manual relaunch.
- **No password reset / invite flow** — new users need operator DB
  access; registration currently closed.
- **No admin role** — all accounts `role:"user"`.
- **Groq free tier 200k TPD** — ~8 full investigations/day max;
  pipeline resumes from cache on 429.
- **HF provider experimental**; **RAG disabled by default**.
- `deploy_verify_01` remains FAILED in DB (preserved, not a defect).
- Known flaky tests: backend SSE timing test
  (`test_events_committed_after_connection_received_without_duplicates`)
  and frontend `ResultPanel.realdata` timeout — both pass in isolation,
  neither related to shipped changes.
- Mobile check used viewport-emulated iframes (real layout engine, real
  CSS) — not a physical device; touch-target sizing not measured.
- GitHub integration code present but no connection configured.

## F. Git checkpoint

- Branch `main`, HEAD `ab98d65` — **4 commits ahead of origin**
  (pre-existing local commits; nothing pushed by these phases).
- Working tree: **31 modified/untracked entries** (14 modified,
  17 untracked) — all intentional phase work, **nothing staged,
  committed or pushed** across Phases 38–41.
- `.env`, `.env.deploy`, `deploy/` confirmed gitignored.
- CRLF-only change to `eval/results/sentinel/inc_01…/sentinel_final.json`
  preserved untouched.
- The repository is NOT committed to a clean state — the handoff
  assumes the working tree as-is. First recommended action for the
  user: review `git status` and commit the accumulated work.

## G. Hosting assessment

Current setup (local Docker + quick tunnel) is the right choice for
demonstrations:

- **Zero cost, zero accounts, zero migration.** PostgreSQL persistence,
  worker, SSE all work today.
- Free PaaS alternatives assessed: Render/Fly/Railway free tiers either
  sleep (killing SSE + slow first load), lack persistent disk for
  Postgres+pgvector without paid add-ons, or require a card. None meet
  "persistent PostgreSQL + background worker + no card" simultaneously.
- **Named Cloudflare Tunnel** is the only meaningful upgrade: stable
  hostname, still free — but requires a Cloudflare account (free) and
  either a domain (~$10/yr) or a free `*.cfargotunnel.com`-style setup
  is not generally available; quick tunnels remain the no-account option.
- Recommendation: **keep current setup for demos**; restart procedure
  in §B takes ~2 minutes.
