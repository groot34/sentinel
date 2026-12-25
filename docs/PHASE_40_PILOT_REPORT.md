# Sentinel 2.0 — Phase 40 Pilot Report

Date: 2026-12-25
Verdict: **PILOT VALIDATED WITH LIMITATIONS**

## 1. Deployment availability

- Public URL (current): `https://employer-salt-desktops-plugins.trycloudflare.com`
  (cloudflared quick tunnel; hostname changed during Phase 40 — see §10).
- Previous Phase 39 URL `…remained-artificial-final-friday…` is retired.
- Containers: postgres (healthy), sentinel-api (healthy), sentinel-worker —
  all up throughout the pilot; `/ready` → `{"status":"ready","checks":{"persistence":"ok"}}`.
- Only host port exposed publicly is the tunnel → API :8000. Postgres stays
  on `127.0.0.1:5433`; no other ports published.

## 2. Registration and security configuration

- `SENTINEL_ALLOW_REGISTRATION` was `true` during account creation; a
  dedicated owner account `pilot-owner@example.com` was created and its
  login verified, then registration was set to `false` in `.env.deploy`
  and the API recreated.
- Verified after closing: `POST /auth/register` → 403
  `registration_disabled`; owner login → 200; `/auth/me` → 200.
- Pre-existing accounts (`deploy-test`, `deploy-verify`, `local`, `legacy`)
  untouched; no users deleted.
- Account recovery note: there is no password-reset flow; if all
  credentials are lost, accounts must be re-created by an operator with DB
  access (documented limitation, not a defect for a pilot).

## 3. Browser validation (real browser automation, public URL)

Performed in an actual browser against the tunnel origin:

- **Auth:** `/login` renders; sign-in succeeds; invalid-credential and
  empty-field errors surface as understandable messages; logout redirects
  to `/login` and protected routes are unreachable afterwards.
- **Dashboard:** renders investigation table with status/start-time/Open;
  owner-scoped (only own investigations listed); empty state has CTA.
- **Create investigation:** `/new` form renders with labelled fields and
  help text; empty submit → "An incident ID is required."; unknown ID →
  clear server error. No duplicate-submit issue observed.
- **Workspace:** `/investigations/<id>` deep-link now serves the SPA
  (see Bug 1 fix); pipeline stages (8/8 settled), per-stage token counts,
  agent-activity timeline grouped by stage, evidence explorer with
  source filters/search, hypothesis cards with CONFIRMED/REJECTED verdicts,
  verification reasoning (including honest "no discriminating check"
  inconclusive text), fix-proposal patch diff, recorded approval decision.
- **Live run:** submitted `deploy_ui_01` through the UI; status RUNNING,
  SSE showed "Live", events streamed in order; **mid-run browser refresh**
  reconnected SSE without losing state or duplicating events; investigation
  later reached COMPLETED (5 LLM calls).
- **Knowledge:** page renders, ingest forms present, explicit
  "never treated as incident evidence" disclaimer, empty state clear.
- **GitHub connections:** page renders, empty state + link to `/new`.
- **Network:** zero failed resource loads; navigation 200.

## 4. API-level validation (curl, authenticated sessions)

- Health/readiness, SPA serving, JSON-404 on unknown API paths,
  missing-asset 404 — all verified.
- Approval workflow: `POST …/approval` with `decision:"approved"` →
  recorded `APPROVED` + notice *"fix patch has not been applied"*;
  re-decision attempt → 409 (decisions immutable). Bundle `service/`
  diffed against original — **unchanged** (patch never applied).
- CSRF: POST without `Origin` → 403; wrong origin → 403.
- Registration closed → 403 (see §2).

## 5. Cross-user isolation (live)

User `deploy-verify` vs user `deploy-test`'s `deploy_check_01`:

- `GET /investigations/deploy_check_01` → 404 `investigation_not_found`.
- `GET …/events` (SSE) → 404.
- Dashboard lists only own investigations.
- Knowledge sources list is owner-scoped (empty for this user).
- Session revocation: logout → subsequent `/auth/me` 401 (verified
  Phase 39; re-verified client-side redirect in Phase 40).

## 6. SSE and persistence

- SSE streams `InvestigationStarted`/`StageStarted`/`StageCompleted`
  with correct ordering and token metrics; reconnect after refresh
  resumes without duplicate events (verified live mid-run).
- Persistence: api+worker recreated twice during the phase (image
  rebuilds); all investigations, sessions, approvals and outbox state
  survived — DB-backed, not in-process.
- `pg_dump -Fc` backup verified valid (Phase 39 artefact still present at
  `D:\Assignemt\sentinel-backups\sentinel_20261225.dump`, outside repo).
- Migrations 001–009 applied; `vector` 1.0.0 present.

## 7. Bugs found and fixed (Phase 40)

1. **SPA deep-links returned API JSON** (Critical UX): GET
   `/investigations`, `/investigations/<id>`, `/knowledge` etc. are real
   API routes, so browser refresh/direct navigation received raw JSON.
   Fixed with `_SPAHtmlMiddleware` — content negotiation on
   `Accept: text/html` for SPA document paths only; API/SSE clients
   unaffected. Files: `api/app.py`, `tests/test_static_web.py`.
2. **Cache poisoning between HTML and JSON on shared URLs** (High):
   SPA shell responses lacked `Vary: Accept`; browsers heuristic-cached
   `index.html` and served it to `fetch()` calls, breaking the workspace
   ("Unexpected token '<'"). Fixed: `Vary: Accept` + `Cache-Control:
   no-cache` on all `index.html` responses. Verified live after a tunnel
   restart cleared stale caches.
3. **SPA route predicate corrected**: `/investigations/new` is not a
   route (routes are `/new`, `/connections`); predicate aligned to
   `App.tsx`.

Regression coverage: `tests/test_static_web.py` now 12 tests incl.
browser-navigation, API-client pass-through, SSE non-interception,
asset-404 and cache-header assertions.

## 8. Responsive / frontend quality

- Desktop viewport fully exercised (all pages above).
- Mobile: CSS has a single `@media (max-width: 640px)` block that hides
  non-essential table columns; **not device-tested** — browser tooling
  could not resize the viewport. Flagged for manual check; not a blocker
  for a desktop demo.
- Console errors: no failed network requests observed; JS console not
  directly readable via automation — manual spot-check recommended.

## 9. Automated tests

- `pytest tests/test_static_web.py` → 12 passed (includes new
  negotiation/cache tests).
- Full `pytest tests` → **2742 passed, 11 skipped, 1 failed** — the failure
  was `test_events_committed_after_connection_received_without_duplicates`,
  a timing-sensitive SSE test (0.05 s sleep vs 0.02 s poll) unrelated to
  Phase 40 changes (middleware does not touch `text/event-stream`
  requests); it **passed on isolated rerun** and the whole
  `test_event_streaming_api.py` file passes clean (25/25). Classified as a
  pre-existing flake, not a regression.
- Frontend suite/build unchanged since Phase 38 (242 tests, clean build);
  no frontend files modified in Phase 40.

## 10. Operational findings

- Quick-tunnel restart procedure exercised for real: killed cloudflared,
  relaunched, updated `SENTINEL_TRUSTED_ORIGINS` in `.env.deploy`,
  `up -d` — worked as documented; also served to flush poisoned caches.
- `.env.deploy` must be layered AFTER `.env`
  (`--env-file .env --env-file .env.deploy`) or `GROQ_API_KEY`
  interpolation is lost — already documented in DEPLOYMENT.md §11.
- Logs accessible via `docker logs`; readiness accurate; backup file
  intact outside repo.

## 11. Remaining limitations

- Ephemeral tunnel hostname (changed once already); single-host pilot;
  host sleep/reboot takes app down; tunnel needs manual relaunch.
- Open registration now closed, but there is no self-service password
  reset or invite flow — new users require an operator.
- No admin role; all accounts are `role:"user"`.
- Mobile layout untested on real device; one CSS breakpoint only.
- Groq 200k TPD caps investigation throughput.
- GitHub integration and RAG configured but unused in pilot.
- `deploy_verify_01` remains FAILED in DB (preserved, not deleted);
  `deploy_verify_02` ends APPROVED (patch verified not applied).

## 12. Git state

- Branch `main`, HEAD `ab98d65` — unchanged; **no staging, commits or
  pushes** at any point.
- Phase 40 modified: `api/app.py` (SPA negotiation middleware + cache
  headers), `tests/test_static_web.py` (+3 tests), `docs/DEPLOYMENT.md`
  (actual URL, registration status), this report.
- New untracked: `docs/PHASE_40_PILOT_REPORT.md`.
- `.env.deploy`, `deploy/` remain gitignored; no secrets in Git.
- All Phase 38/39 work and evaluation artefacts intact.

## 13. Recommendation for next phase

Pilot is safe for a controlled demonstration to technical users on
desktop. Before wider exposure: commit the accumulated work (M37–40) to
establish a baseline, consider a named Cloudflare tunnel for a stable
hostname, and do a manual mobile-viewport pass.
