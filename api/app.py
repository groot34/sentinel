"""Application factory for Sentinel 2.0 API Layer."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
from typing import AsyncIterator, Optional

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.routing import Route

from api.auth import ApiKeyAuthMiddleware, AuthConfig, load_auth_config
from api.auth_routes import login, logout, me as auth_me, register
from api.session_auth import SessionAuthMiddleware, load_session_auth_config
from api.errors import (
    concurrency_exception_handler,
    error_json_response,
    generic_exception_handler,
    http_exception_handler,
    invalid_bundle_exception_handler,
    persistence_exception_handler,
)
from api.provider_routes import collect_github_evidence, resolve_github_url
from api.routes import (
    connect_repository,
    create_incident,
    create_investigation,
    create_readiness_runtime,
    delete_knowledge_source,
    disconnect_repository,
    get_approval_snapshot,
    get_connection,
    get_investigation,
    get_investigation_result,
    get_knowledge_source,
    get_repository_commit,
    health,
    ingest_github_knowledge_sources,
    ingest_knowledge_source,
    list_connections,
    list_investigation_events,
    list_investigations,
    list_knowledge_sources,
    list_repository_branches,
    list_repository_pull_requests,
    readiness,
    resume_investigation,
    search_knowledge,
    shutdown_readiness_executor,
    submit_approval,
    verify_connection,
)
from agents.bundle_ingest import (
    IngestionLimits,
    ingestion_enabled as env_ingestion_enabled,
    load_ingestion_limits,
)
from agents.bundle_validator import InvalidIncidentBundleError
from core.domain.user import validate_user_id
from core.integrations.filesystem_store import FilesystemIntegrationStore
from core.integrations.github_client import GitHubClient
from core.integrations.repository_store import IntegrationStore
from core.llm.base import BaseLLMProvider
from core.persistence import (
    ConcurrencyError,
    FilesystemRepository,
    PersistenceError,
    PersistenceRepository,
)
from core.persistence.factory import DEFAULT_PERSISTENCE_ROOT

logger = logging.getLogger(__name__)


def _is_spa_document_path(path: str) -> bool:
    """Whether ``path`` is a client-side route that must serve the SPA shell.

    Only paths that collide with real API GET routes need this check — every
    other unknown extensionless path already reaches the catch-all SPA route.
    The set mirrors ``frontend/src/App.tsx``: ``/``, ``/login``, ``/register``,
    ``/new``, ``/connections``, ``/knowledge``, ``/investigations`` and
    ``/investigations/<id>`` (single segment). Deeper paths
    (``.../result``, ``.../events``, ``/knowledge/sources``) are API endpoints
    and are never rewritten.
    """
    p = path.rstrip("/") or "/"
    if p == "/":
        return True
    segments = [s for s in p.split("/") if s]
    if not segments:
        return True
    head = segments[0]
    if head in ("login", "register", "new", "connections"):
        return len(segments) == 1
    if head == "investigations":
        return len(segments) <= 2
    if head == "knowledge":
        return len(segments) == 1
    return False


class _CORSMiddleware:
    """Exact-origin CORS for credentialed cross-origin deployments.

    Disabled unless ``allowed_origins`` is non-empty (env
    ``SENTINEL_CORS_ORIGINS``, comma-separated exact origins such as a
    ``https://app.vercel.app`` frontend). Never uses ``*`` — credentialed
    CORS forbids it. Preflight ``OPTIONS`` is answered here, before auth
    middleware, for allowed origins only; every other request passes
    through and matching responses gain ``Access-Control-Allow-Origin`` /
    ``Access-Control-Allow-Credentials`` plus ``Vary: Origin``.
    """

    _ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
    # `prefer` is required: the frontend sends `Prefer: respond-async` on
    # POST /investigations; without it the browser blocks the request at
    # preflight in split-origin deployments.
    _ALLOW_HEADERS = "content-type, authorization, prefer"

    def __init__(self, app, allowed_origins) -> None:
        self.app = app
        if isinstance(allowed_origins, str):
            allowed_origins = allowed_origins.split(",")
        self._origins = frozenset(
            o.strip().rstrip("/") for o in (allowed_origins or []) if o.strip()
        )

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or not self._origins:
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers") or [])
        origin = headers.get(b"origin", b"").decode("latin-1")
        if origin not in self._origins:
            await self.app(scope, receive, send)
            return
        if scope.get("method") == "OPTIONS":
            from starlette.responses import PlainTextResponse

            resp = PlainTextResponse("", status_code=204)
            self._apply(resp, origin)
            await resp(scope, receive, send)
            return

        async def send_with_cors(message):
            if message["type"] == "http.response.start":
                hdrs = list(message.get("headers") or [])
                existing = {k.lower() for k, _ in hdrs}
                for k, v in self._cors_headers(origin).items():
                    if k.lower().encode() not in existing:
                        hdrs.append((k.lower().encode(), v.encode()))
                message["headers"] = hdrs
            await send(message)

        await self.app(scope, receive, send_with_cors)

    def _cors_headers(self, origin: str) -> dict:
        return {
            "access-control-allow-origin": origin,
            "access-control-allow-credentials": "true",
            "vary": "Origin",
        }

    def _apply(self, response, origin: str) -> None:
        for k, v in self._cors_headers(origin).items():
            response.headers[k] = v
        response.headers["access-control-allow-methods"] = self._ALLOW_METHODS
        response.headers["access-control-allow-headers"] = self._ALLOW_HEADERS
        response.headers["access-control-max-age"] = "600"


class _SPAHtmlMiddleware:
    """Content negotiation for browser navigations.

    API GET routes (``/investigations``, ``/investigations/{id}``, …) shadow
    same-named SPA routes: a browser address-bar navigation or refresh sends
    ``Accept: text/html`` and would receive raw JSON instead of the app.
    This outermost middleware serves ``index.html`` for document requests on
    SPA paths only. API clients (``Accept: */*``, ``application/json``,
    ``text/event-stream`` for SSE) always pass through untouched.
    """

    def __init__(self, app, index_path: Path) -> None:
        self.app = app
        self._index_path = index_path

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope.get("method") == "GET":
            path = scope.get("path", "")
            headers = dict(scope.get("headers") or [])
            accept = headers.get(b"accept", b"").decode("latin-1")
            if "text/html" in accept and _is_spa_document_path(path):
                from starlette.responses import FileResponse

                # The same URL can return JSON (API) or HTML (SPA shell)
                # depending on Accept. Without Vary, shared/browser caches
                # may serve the HTML shell to API fetches (and vice versa).
                resp = FileResponse(self._index_path)
                resp.headers["Vary"] = "Accept"
                resp.headers["Cache-Control"] = "no-cache"
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


async def _shutdown_application(app: Starlette) -> None:
    """Release every resource owned by the application. Single-shot.

    Runs in the lifespan's ``finally`` block, so teardown still happens when
    startup or request handling has failed. The call is idempotent: a second
    shutdown (for example a duplicate signal handler) must not close the
    repository or integration pool or the readiness executor twice.

    Closing a connection pool is blocking — it waits for the pool's worker
    threads, bounded by the pool's own close timeout — so it is off-loaded to a
    worker thread rather than stalling the event loop. Each resource is released
    independently: a failure in one is logged and must not abort the others.
    """
    if getattr(app.state, "shutdown_complete", False):
        return
    app.state.shutdown_complete = True

    repository = getattr(app.state, "repository", None)
    runtime = getattr(app.state, "readiness_runtime", None)
    integration_store = getattr(app.state, "integration_store", None)
    github_client = getattr(app.state, "github_client", None)

    if repository is not None:
        try:
            # PersistenceRepository.close() is a no-op for backends without a
            # pool (filesystem, in-memory) and closes the pool for PostgreSQL.
            await asyncio.to_thread(repository.close)
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            logger.warning("Repository close failed (%s)", type(exc).__name__)

    if integration_store is not None:
        try:
            # IntegrationStore.close() is a no-op for the filesystem backend and
            # closes the pool for PostgreSQL.
            await asyncio.to_thread(integration_store.close)
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            logger.warning("Integration store close failed (%s)", type(exc).__name__)

    if github_client is not None:
        try:
            # Releases the read-only GitHub client's HTTP connection pool.
            await asyncio.to_thread(github_client.close)
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            logger.warning("GitHub client close failed (%s)", type(exc).__name__)

    if runtime is not None:
        shutdown_readiness_executor(runtime.executor)


def create_app(
    repository: Optional[PersistenceRepository] = None,
    incidents_root: Optional[Path | str] = None,
    llm_client: Optional[BaseLLMProvider] = None,
    ingestion_enabled: Optional[bool] = None,
    ingestion_limits: Optional[IngestionLimits] = None,
    auth_enabled: Optional[bool] = None,
    api_key: Optional[str] = None,
    auth_protect_reads: Optional[bool] = None,
    default_user_id: Optional[str] = None,
    api_key_user_id: Optional[str] = None,
    integration_store: Optional[IntegrationStore] = None,
    github_client: Optional[GitHubClient] = None,
    allow_registration: Optional[bool] = None,
    trusted_origins=None,
    cookie_secure: Optional[bool] = None,
    cors_origins=None,
    knowledge_retriever=None,
    knowledge_store=None,
    knowledge_ingestion_service=None,
    knowledge_github_ingestion_service=None,
    web_root: Optional[Path | str] = None,
) -> Starlette:
    """Create and configure a Starlette API instance.

    Args:
        repository: Persistence repository instance (defaults to FilesystemRepository).
        incidents_root: Root directory where incident bundles live (defaults to 'incidents').
        llm_client: Optional LLM provider instance.
        ingestion_enabled: Opt-in flag for POST /incidents. When None the flag is
            read from SENTINEL_ALLOW_INCIDENT_INGESTION (disabled by default).
        ingestion_limits: Optional resource limits for bundle ingestion
            (defaults to the environment configuration).
        auth_enabled: Enable the API-key guard. When None the flag is read from
            SENTINEL_API_AUTH_ENABLED (disabled by default).
        api_key: Static API key required when auth is enabled. When None the key
            is read from SENTINEL_API_KEY.
        auth_protect_reads: Also protect safe methods (GET/HEAD/OPTIONS) when
            True. When None the flag is read from SENTINEL_API_AUTH_PROTECT_READS
            (disabled by default). /health and /ready stay public for safe
            methods only.
        default_user_id: Sentinel user identity used for ownership in
            development mode (auth disabled). When None the value is read from
            SENTINEL_DEFAULT_USER_ID, falling back to "local". Setting it to
            "legacy" is the explicit opt-in that grants access to
            pre-ownership records.
        api_key_user_id: Sentinel user identity that API-key-authenticated
            callers map to. When None the value is read from
            SENTINEL_API_KEY_USER_ID, then falls back to default_user_id. The
            static key authenticates a trusted client, not an individual —
            this names the service account it acts as.
        cors_origins: Exact origins allowed for credentialed CORS
            (split-origin deployments, e.g. Vercel frontend → Render API).
            When None the value is read from SENTINEL_CORS_ORIGINS
            (comma-separated). Empty/None disables CORS entirely.
        integration_store: Persistence store for GitHub connections. When None a
            filesystem store rooted at the default persistence directory is used
            (the PostgreSQL backend is selected by the entry point via the
            integration-store factory). Ownership is transferred to the
            application: the injected store (or the default) is closed on
            shutdown, so the caller must not keep using or re-close it.
        github_client: Read-only GitHub client used by the integration routes.
            When None the GitHub endpoints report that the integration is not
            configured (503) — an unconfigured GitHub integration never blocks
            startup, and the token is always resolved server-side. Ownership is
            transferred to the application: an injected client is closed on
            shutdown.
        allow_registration: Enable public POST /auth/register. When None the
            flag is read from SENTINEL_ALLOW_REGISTRATION (disabled by default).
        trusted_origins: Origins allowed to make cookie-authenticated mutating
            requests (CSRF). When None read from SENTINEL_TRUSTED_ORIGINS,
            falling back to local-development defaults. Invalid entries fail
            startup.
        cookie_secure: Secure attribute on the session cookie. When None read
            from SENTINEL_COOKIE_SECURE (default true — disable only for local
            HTTP development).
        knowledge_retriever: Optional ``KnowledgeRetriever`` (or compatible
            object exposing ``search(owner_user_id=, query=, top_k=)``) backing
            POST /knowledge/search. When None and the repository is
            PostgreSQL-backed, a retriever is built on the repository's
            existing connection pool with the default local embedding
            provider — the embedding model itself loads lazily on first
            query, so construction never downloads weights. Filesystem and
            other pool-less backends leave the endpoint answering 503
            (``knowledge_unavailable``); they never fall back to another
            store. A construction failure is logged and degrades the same
            way rather than breaking application startup.
        knowledge_ingestion_service: Optional ``KnowledgeIngestionService``
            (or compatible object exposing ``ingest_document(...)``) backing
            POST /knowledge/sources. When None and the knowledge store is
            available, a service is built on that store with the default
            local embedding provider — the model loads lazily on first
            embed, so construction performs no downloads and no database or
            embedding calls. Filesystem/pool-less backends leave the
            endpoint answering 503 (``knowledge_unavailable``); construction
            failures degrade the same way.
        knowledge_github_ingestion_service: Optional
            ``GitHubDocIngestionService`` (or compatible object exposing
            ``ingest_documents(...)``) backing POST
            /knowledge/sources/github. When None and the knowledge store,
            integration store and GitHub client are all available, a service
            is built on them — same lazy FastEmbed convention, no startup
            GitHub or embedding calls. Missing dependencies degrade the
            endpoint to 503.
        web_root: Optional directory containing a built single-page
            application (e.g. ``frontend/dist``). When set — or when the
            ``SENTINEL_WEB_ROOT`` environment variable is set — GET requests
            that match no API route are served from this directory, with
            unknown paths falling back to ``index.html`` (SPA routing). The
            directory must exist and contain ``index.html`` or startup fails.
            Unset (the default) preserves the API-only behaviour exactly.

    Returns:
        Configured Starlette application.

    Raises:
        AuthConfigurationError: When authentication is enabled without a usable
            key (fails closed rather than serving unprotected requests).
    """
    # Resolve (and validate) authentication config before building the app so a
    # misconfiguration fails closed at construction time.
    auth_config: AuthConfig = load_auth_config(
        enabled=auth_enabled,
        api_key=api_key,
        protect_reads=auth_protect_reads,
    )

    routes = [
        Route("/health", endpoint=health, methods=["GET"]),
        Route("/ready", endpoint=readiness, methods=["GET"]),
        # Cookie-session authentication (Mission 28.1.3.2). These endpoints
        # implement their own credential checks and are exempt from the
        # API-key guard (see AUTH_ENDPOINT_PATHS in api.auth).
        Route("/auth/register", endpoint=register, methods=["POST"]),
        Route("/auth/login", endpoint=login, methods=["POST"]),
        Route("/auth/logout", endpoint=logout, methods=["POST"]),
        Route("/auth/me", endpoint=auth_me, methods=["GET"]),
        Route("/incidents", endpoint=create_incident, methods=["POST"]),
        Route("/investigations", endpoint=create_investigation, methods=["POST"]),
        Route("/investigations", endpoint=list_investigations, methods=["GET"]),
        Route("/investigations/{investigation_id}", endpoint=get_investigation, methods=["GET"]),
        Route("/investigations/{investigation_id}/result", endpoint=get_investigation_result, methods=["GET"]),
        Route("/investigations/{investigation_id}/events", endpoint=list_investigation_events, methods=["GET"]),
        Route("/investigations/{investigation_id}/resume", endpoint=resume_investigation, methods=["POST"]),
        Route("/investigations/{investigation_id}/approval", endpoint=submit_approval, methods=["POST"]),
        Route(
            "/investigations/{investigation_id}/approval/{proposal_id}/snapshot",
            endpoint=get_approval_snapshot,
            methods=["GET"],
        ),
        # GitHub integration (read-only). Non-safe methods (POST/DELETE) are
        # protected by the API-key guard exactly like the other mutating routes.
        Route(
            "/integrations/github/connections",
            endpoint=connect_repository,
            methods=["POST"],
        ),
        Route(
            "/integrations/github/connections",
            endpoint=list_connections,
            methods=["GET"],
        ),
        Route(
            "/integrations/github/connections/{connection_id}",
            endpoint=get_connection,
            methods=["GET"],
        ),
        Route(
            "/integrations/github/connections/{connection_id}",
            endpoint=disconnect_repository,
            methods=["DELETE"],
        ),
        Route(
            "/integrations/github/connections/{connection_id}/verify",
            endpoint=verify_connection,
            methods=["POST"],
        ),
        Route(
            "/integrations/github/connections/{connection_id}/branches",
            endpoint=list_repository_branches,
            methods=["GET"],
        ),
        Route(
            "/integrations/github/connections/{connection_id}/commits/{ref}",
            endpoint=get_repository_commit,
            methods=["GET"],
        ),
        # Collection form taking the (possibly slash-containing) ref as a query
        # parameter: /commits?ref=feature/add-auth. Starlette matches the
        # decoded ASGI path, so an encoded slash inside the path segment above
        # cannot reach the handler; this route exists for refs containing '/'.
        Route(
            "/integrations/github/connections/{connection_id}/commits",
            endpoint=get_repository_commit,
            methods=["GET"],
        ),
        Route(
            "/integrations/github/connections/{connection_id}/pull-requests",
            endpoint=list_repository_pull_requests,
            methods=["GET"],
        ),
        # Owner-scoped hybrid knowledge retrieval (Mission 29.5.1). The
        # retriever enforces owner + active-source filtering in SQL; the
        # handler resolves identity through api.identity like every other
        # authenticated route.
        Route(
            "/knowledge/search",
            endpoint=search_knowledge,
            methods=["POST"],
        ),
        # Owner-scoped knowledge source management (Mission 29.6.1).
        # Read-only listing/detail; identity resolved via api.identity.
        Route(
            "/knowledge/sources",
            endpoint=list_knowledge_sources,
            methods=["GET"],
        ),
        # Local document/runbook ingestion (Mission 29.6.2). Synchronous;
        # quotas are enforced inside the store transaction.
        Route(
            "/knowledge/sources",
            endpoint=ingest_knowledge_source,
            methods=["POST"],
        ),
        # GitHub document ingestion (Mission 29.6.4). Per-file outcomes;
        # commit pinned once per batch by the service.
        Route(
            "/knowledge/sources/github",
            endpoint=ingest_github_knowledge_sources,
            methods=["POST"],
        ),
        Route(
            "/knowledge/sources/{source_id}",
            endpoint=get_knowledge_source,
            methods=["GET"],
        ),
        # Owner-scoped hard delete (Mission 29.6.3); chunks cascade via FK.
        Route(
            "/knowledge/sources/{source_id}",
            endpoint=delete_knowledge_source,
            methods=["DELETE"],
        ),
        # Provider abstraction (Phase 44): GitHub URL resolution and evidence
        # collection. Public repos work without SENTINEL_GITHUB_TOKEN.
        Route(
            "/providers/github/resolve",
            endpoint=resolve_github_url,
            methods=["POST"],
        ),
        Route(
            "/providers/github/collect",
            endpoint=collect_github_evidence,
            methods=["POST"],
        ),
    ]

    # Optional single-page-application static serving (SENTINEL_WEB_ROOT).
    # Appended LAST so every API route above keeps precedence; only safe
    # methods reach it, and API namespaces are never shadowed by the SPA
    # fallback. Disabled entirely when no web root is configured.
    resolved_web_root = web_root if web_root is not None else os.getenv("SENTINEL_WEB_ROOT")
    if resolved_web_root:
        from starlette.responses import FileResponse, PlainTextResponse

        _spa_root = Path(resolved_web_root).expanduser().resolve()
        _spa_index = _spa_root / "index.html"
        if not _spa_root.is_dir() or not _spa_index.is_file():
            raise ValueError(
                f"SENTINEL_WEB_ROOT points to {_spa_root!s}, which is not a "
                "directory containing index.html. Build the frontend "
                "(cd frontend && npm run build) or unset SENTINEL_WEB_ROOT."
            )

        # First path segment of every API namespace. A GET that lands here
        # under one of these prefixes is an unknown API path, not a client
        # route — answer 404 JSON rather than the SPA shell.
        _API_PREFIXES = frozenset(
            {"health", "ready", "auth", "incidents", "investigations",
             "integrations", "knowledge", "providers"}
        )

        async def _serve_spa(request):
            rel = request.path_params.get("spa_path") or ""
            first = rel.split("/", 1)[0] if rel else ""
            if first in _API_PREFIXES:
                return error_json_response(404, "not_found", "Not found.")
            candidate = (_spa_root / rel).resolve()
            try:
                candidate.relative_to(_spa_root)
            except ValueError:
                candidate = _spa_index
            if candidate.is_file() and candidate != _spa_index:
                return FileResponse(candidate)
            # A miss on a path that looks like a static asset (has a file
            # extension) must not silently return the SPA shell — browsers
            # would execute HTML as JS/CSS and real 404s would be masked.
            if candidate != _spa_index and "." in rel.rsplit("/", 1)[-1]:
                return PlainTextResponse("Not found.", status_code=404)
            # index.html: same URL may also back API content negotiation, so
            # caches must key on Accept and always revalidate.
            index_response = FileResponse(_spa_index)
            index_response.headers["Vary"] = "Accept"
            index_response.headers["Cache-Control"] = "no-cache"
            return index_response

        routes.append(Route("/{spa_path:path}", endpoint=_serve_spa, methods=["GET"]))
        _spa_middleware_index = _spa_index
    else:
        _spa_middleware_index = None

    exception_handlers = {
        HTTPException: http_exception_handler,
        ConcurrencyError: concurrency_exception_handler,
        PersistenceError: persistence_exception_handler,
        InvalidIncidentBundleError: invalid_bundle_exception_handler,
        Exception: generic_exception_handler,
    }

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        """Own and release the resources belonging to this application instance.

        Startup creates the readiness probe runtime this application owns;
        requests are not served until it completes. Teardown sits in ``finally``
        so resources are still released when startup fails part-way or request
        handling has crashed. The repository is released through
        ``PersistenceRepository.close`` — a no-op for backends without a pool —
        and the readiness executor is shut down without waiting on abandoned
        probes, so shutdown cannot hang the API indefinitely.
        """
        try:
            app.state.readiness_runtime = create_readiness_runtime()
            app.state.shutdown_complete = False
            yield
        finally:
            await _shutdown_application(app)

    # Session-auth stores (Mission 28.1.3.2): derived from the persistence
    # pool when the repository (or integration store) is PostgreSQL-backed.
    # Filesystem/in-memory deployments get store=None — session cookies then
    # fail closed (invalid) rather than silently degrading identity.
    _auth_pool = getattr(repository, "pool", None) if repository is not None else None
    if _auth_pool is None and integration_store is not None:
        _auth_pool = getattr(integration_store, "pool", None)
    _user_store = _session_store = None
    if _auth_pool is not None:
        try:
            from core.persistence.sessions import PostgresSessionStore
            from core.persistence.users import PostgresUserStore

            _user_store = PostgresUserStore(_auth_pool)
            _session_store = PostgresSessionStore(_auth_pool)
        except Exception:  # noqa: BLE001 - non-PG pools cannot back sessions
            _user_store = _session_store = None

    session_auth_config = load_session_auth_config(
        session_store=_session_store,
        user_store=_user_store,
        allow_registration=allow_registration,
        trusted_origins=trusted_origins,
        cookie_secure=cookie_secure,
    )

    app = Starlette(
        debug=False,
        routes=routes,
        exception_handlers=exception_handlers,
        # SessionAuthMiddleware is listed FIRST so it is the outermost layer:
        # it resolves the cookie principal before the API-key guard runs.
        middleware=[
            # Outermost: CORS preflight + credentialed headers for
            # split-origin deployments (SENTINEL_CORS_ORIGINS). Disabled
            # unless explicitly configured — never emits '*'.
            Middleware(
                _CORSMiddleware,
                allowed_origins=(
                    cors_origins
                    if cors_origins is not None
                    else os.getenv("SENTINEL_CORS_ORIGINS", "")
                ),
            ),
            # Browser document requests (Accept: text/html) on SPA
            # routes get index.html even where an API GET route shares the
            # path. API/SSE clients are unaffected (different Accept).
            *([Middleware(_SPAHtmlMiddleware, index_path=_spa_middleware_index)]
              if _spa_middleware_index is not None else []),
            Middleware(SessionAuthMiddleware, config=session_auth_config),
            Middleware(ApiKeyAuthMiddleware, config=auth_config),
        ],
        lifespan=lifespan,
    )

    # Expose a redacted view: enablement state is introspectable, but the
    # secret is retained only inside the middleware, never on app.state.
    app.state.auth_config = auth_config.redacted()
    app.state.session_auth = session_auth_config
    # Ownership identity configuration (Mission 28.1.2). None means "resolve
    # from the environment / built-in default" inside api.identity. Explicitly
    # supplied identities are validated up front so a malformed value fails
    # fast at startup rather than surfacing as a per-request 503; environment
    # values are validated per-request in api.identity for the same reason.
    for _identity_name, _identity_value in (
        ("default_user_id", default_user_id),
        ("api_key_user_id", api_key_user_id),
    ):
        if _identity_value is not None:
            validate_user_id(_identity_value)
    app.state.default_user_id = default_user_id
    app.state.api_key_user_id = api_key_user_id
    # The application owns the repository for the duration of its lifespan: an
    # injected repository (created by the entry point) and the default
    # filesystem repository are both released on shutdown. The default is a
    # no-op, so backends without a pool keep working unchanged.
    app.state.repository = repository if repository is not None else FilesystemRepository()
    app.state.incidents_root = Path(incidents_root) if incidents_root is not None else Path("incidents")
    app.state.llm_client = llm_client
    # GitHub integration state. The store defaults to an inert filesystem store
    # (mirroring the repository default); the PostgreSQL backend is selected by
    # the entry point through the integration-store factory. A missing client
    # leaves the GitHub routes answering 503 without affecting any other route.
    app.state.integration_store = (
        integration_store
        if integration_store is not None
        else FilesystemIntegrationStore(DEFAULT_PERSISTENCE_ROOT)
    )
    app.state.github_client = github_client
    app.state.ingestion_enabled = (
        env_ingestion_enabled() if ingestion_enabled is None else bool(ingestion_enabled)
    )
    app.state.ingestion_limits = (
        ingestion_limits if ingestion_limits is not None else load_ingestion_limits()
    )

    # Knowledge store (Mission 29.6.1). When the repository exposes a
    # PostgreSQL pool, build the owner-scoped store once on that existing
    # pool (owns_pool=False — nothing to close) and share it between the
    # source-management endpoints and the retriever. Filesystem backends
    # leave it None and the /knowledge/* routes degrade to 503.
    app.state.knowledge_store = knowledge_store
    _knowledge_pool = getattr(app.state.repository, "pool", None)
    if app.state.knowledge_store is None and _knowledge_pool is not None:
        try:
            from core.persistence.knowledge_store import PostgresKnowledgeStore

            app.state.knowledge_store = PostgresKnowledgeStore(_knowledge_pool)
        except Exception as exc:  # noqa: BLE001 - degrade to 503, not crash
            logger.warning(
                "Knowledge store initialisation failed (%s); "
                "knowledge endpoints will return 503.",
                type(exc).__name__,
            )
            app.state.knowledge_store = None

    # Knowledge retrieval (Mission 29.5.1). An injected retriever is used
    # as-is (tests supply fakes). Otherwise, when the knowledge store is
    # available, build the retriever on it — the FastEmbed provider loads
    # its model lazily on first embed, so startup and unrelated endpoints
    # are unaffected. Any construction failure degrades
    # POST /knowledge/search to 503 without affecting the app.
    if knowledge_retriever is not None:
        app.state.knowledge_retriever = knowledge_retriever
    else:
        _knowledge_retriever = None
        if app.state.knowledge_store is not None:
            try:
                from core.embeddings.fastembed_provider import FastEmbedProvider
                from core.knowledge.retriever import KnowledgeRetriever

                _knowledge_retriever = KnowledgeRetriever(
                    store=app.state.knowledge_store,
                    embedder=FastEmbedProvider(),
                )
            except Exception as exc:  # noqa: BLE001 - degrade to 503, not crash
                logger.warning(
                    "Knowledge retriever initialisation failed (%s); "
                    "POST /knowledge/search will return 503.",
                    type(exc).__name__,
                )
                _knowledge_retriever = None
        app.state.knowledge_retriever = _knowledge_retriever

    # Local knowledge ingestion (Mission 29.6.2). An injected service is
    # used as-is (tests supply fakes). Otherwise, when the shared knowledge
    # store is available, build the ingestion service on it — same lazy
    # FastEmbed provider convention as the retriever. Construction never
    # touches the database or loads model weights; failures degrade
    # POST /knowledge/sources to 503 without affecting the app.
    if knowledge_ingestion_service is not None:
        app.state.knowledge_ingestion_service = knowledge_ingestion_service
    else:
        _knowledge_ingestion_service = None
        if app.state.knowledge_store is not None:
            try:
                from core.embeddings.fastembed_provider import FastEmbedProvider
                from core.knowledge.ingest import KnowledgeIngestionService

                _knowledge_ingestion_service = KnowledgeIngestionService(
                    store=app.state.knowledge_store,
                    embedder=FastEmbedProvider(),
                )
            except Exception as exc:  # noqa: BLE001 - degrade to 503, not crash
                logger.warning(
                    "Knowledge ingestion service initialisation failed "
                    "(%s); POST /knowledge/sources will return 503.",
                    type(exc).__name__,
                )
                _knowledge_ingestion_service = None
        app.state.knowledge_ingestion_service = _knowledge_ingestion_service

    # GitHub knowledge ingestion (Mission 29.6.4). An injected service is
    # used as-is (tests supply fakes). Otherwise build it only when all
    # three dependencies exist: the shared knowledge store, the integration
    # store and the read-only GitHub client. Construction performs no
    # GitHub requests, no embedding calls and no database work — the
    # FastEmbed model still loads lazily on first use.
    if knowledge_github_ingestion_service is not None:
        app.state.knowledge_github_ingestion_service = (
            knowledge_github_ingestion_service
        )
    else:
        _github_ingestion_service = None
        if (
            app.state.knowledge_store is not None
            and app.state.integration_store is not None
            and app.state.github_client is not None
        ):
            try:
                from core.embeddings.fastembed_provider import (
                    FastEmbedProvider,
                )
                from core.knowledge.github_ingest import (
                    GitHubDocIngestionService,
                )

                _github_ingestion_service = GitHubDocIngestionService(
                    store=app.state.knowledge_store,
                    embedder=FastEmbedProvider(),
                    connection_store=app.state.integration_store,
                    github_client=app.state.github_client,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to 503, not crash
                logger.warning(
                    "GitHub knowledge ingestion service initialisation "
                    "failed (%s); POST /knowledge/sources/github will "
                    "return 503.",
                    type(exc).__name__,
                )
                _github_ingestion_service = None
        app.state.knowledge_github_ingestion_service = _github_ingestion_service

    return app
