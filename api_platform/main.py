"""
api_platform/main.py — the FastAPI application: routers, health, and the SPA mount.
"""

import logging
from contextlib import asynccontextmanager

import config
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from api_platform import __version__
from api_platform.database import initialize_db, utcnow
from api_platform.deps import require_admin
from api_platform.runner import job_runner
from api_platform.routes import projects, jobs
from api_platform.routes.downloads import router as downloads_router
from api_platform.routes.analytics import router as analytics_router
from api_platform.routes.websockets import router as ws_router
from api_platform.routes.auth import router as auth_router
from api_platform.routes.groq_key import router as groq_key_router
from api_platform.routes.admin import router as admin_router
from api_platform.routes import gallery
from api_platform.routes import reports
from api_platform.ratelimit import limiter, rate_limit_exceeded
from slowapi.errors import RateLimitExceeded

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ───────────────────────────────────────────
    logger.info(f"🚀 Starting AI App Builder Platform v{__version__}")

    # Pre-deploy hardening: under ENV=production, refuse a configuration that
    # would start and serve real users unsafely (local sandbox, insecure
    # cookie, generated secrets, codes in the log, dev CORS origins). First,
    # so nothing is created on disk by a server that is about to refuse.
    from api_platform import deployment
    deployment.check_production()

    initialize_db()
    logger.info("✅ Database initialized")

    # Phase 29: users' Groq keys are encrypted at rest — a deployment without
    # KEY_ENCRYPTION_SECRET stops here, not at the first key a user saves. And
    # from now on every Groq call must name whose key it spends: a code path
    # that loses the build's context raises instead of borrowing the pool.
    from api_platform import groq_key
    groq_key.check_configuration()
    import llm_client
    llm_client.require_explicit_key_context()

    # Phase 33: a production deployment without a Turnstile secret would accept
    # every registration and every password-reset request from a script. That
    # must be a server that refuses to start, not a quiet default.
    from api_platform import turnstile
    turnstile.check_configuration()

    # Before the worker pool: a server that cannot sandbox generated code must
    # not accept builds. On the docker backend (the default) an unreachable
    # engine stops startup here with SandboxError, instead of failing every
    # build at its first import check.
    from tools import sandbox
    description = sandbox.preflight()
    if sandbox.backend() == "docker":
        logger.info(f"🐳 Sandbox: {description}")
    else:
        logger.warning(f"⚠️  Sandbox: {description}")

    # Phase 34: settle builds the PREVIOUS process left mid-flight. A crash
    # leaves the row saying `running` with no thread behind it, and Phase 33's
    # one-build-per-account limit reads those rows — so a single crashed build
    # locks its owner out permanently. Before the pool starts, so it cannot
    # race a real build.
    from api_platform.startup_sweep import sweep_interrupted_builds
    sweep_interrupted_builds()

    # The containers and volumes of the builds just settled, and of any other
    # owner that died, are killed and removed here and every 10 minutes after:
    # nothing else would ever stop them (api_platform/reaper.py).
    from api_platform import reaper
    reaper.start()

    job_runner.start()
    logger.info(f"🔧 Worker pool: {job_runner.max_workers} workers ready")

    # Phase 33: builds do not live forever. One thread, sweeping once a day,
    # sharing its logic with the admin route so a dry run there says what this
    # actually does.
    from api_platform import retention
    retention.start_scheduler()

    # Show which Groq keys are loaded
    from llm_client import get_key_status
    ks = get_key_status()
    logger.info(f"🔑 Groq keys loaded: {ks['total_keys']} total")

    logger.info("✅ Platform ready")

    yield

    # ── Shutdown ──────────────────────────────────────────
    logger.info("⏳ Shutting down worker pool…")
    retention.stop_scheduler()
    reaper.stop()
    job_runner.shutdown(wait=True)
    logger.info("✅ Platform shutdown complete")


# Phase 34: read once, at import, so the values the app was built with are the
# values a test can assert on. Both default to today's behaviour when nothing
# is set in the environment.
from api_platform import deployment as _deployment          # noqa: E402

_CORS_ORIGINS = _deployment.cors_origins()
_DOCS_URL, _REDOC_URL = _deployment.docs_urls()

app = FastAPI(
    title="AI App Builder Platform",
    description=(
        "Build full-stack applications from a single prompt.\n\n"
        "Every build is verified by executing it, and ships a report of what "
        "was and was not checked.\n\n"
        "ZIP downloads · WebSocket progress · Stats · Rebuild · Cleanup"
    ),
    version=__version__,
    lifespan=lifespan,
    # Phase 34: off under ENV=production. The schema browser lists every
    # route, parameter and model to anyone who asks.
    docs_url=_DOCS_URL,
    redoc_url=_REDOC_URL,
)

# ── CORS ──────────────────────────────────────────────────────────────────────
app.add_middleware(
    CORSMiddleware,
    # Phase 34: `CORS_ORIGINS` (comma-separated) REPLACES this list, because in
    # production the localhost entries are exactly what must not be there.
    # Unset, it returns today's three unchanged — `127.0.0.1` is a different
    # origin from `localhost` as far as the browser is concerned, and Vite
    # hands out whichever the user typed.
    #
    # The SPA reaches the API through Vercel rewrites, which make it
    # same-origin, so this list is for direct API use rather than the thing
    # the app depends on. It does NOT govern the WebSocket: CORSMiddleware
    # passes non-http scopes straight through, and the socket authenticates
    # with a bearer token in Sec-WebSocket-Protocol instead.
    allow_origins=_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Routers ───────────────────────────────────────────────────────────────────
# Order matters. `analytics_router` carries the literal path
# `DELETE /projects/cleanup`, while `projects.router` carries the parameterised
# `DELETE /projects/{build_id}`. FastAPI matches in registration order, so with
# projects first the literal route was unreachable — "cleanup" was swallowed as
# a build_id and the endpoint 404'd on a build that does not exist.
#
# Nothing else collides: analytics' other paths are `/stats`, `/stats/daily` and
# `POST /projects/{build_id}/rebuild` and `GET /projects/{build_id}/failure-brief`,
# none of which shadow a projects route.
app.include_router(auth_router)
app.include_router(groq_key_router)
app.include_router(analytics_router)
app.include_router(projects.router)
app.include_router(jobs.router)
app.include_router(downloads_router)
app.include_router(ws_router)
# Phase 30. Its own prefix (`/admin`), so it collides with nothing above; the
# two older admin endpoints stay on `app` where they already were, because
# moving a working route is a change the console does not need.
app.include_router(admin_router)
# Phase 32: the public gallery, its owner routes (`/projects/{id}/publish`, a
# two-segment path no projects route matches) and its admin routes (under
# `/admin/gallery`, after `admin_router`, whose paths do not overlap).
app.include_router(gallery.router)
app.include_router(gallery.owner_router)
app.include_router(gallery.admin_router)
# Phase 35: a build's own report, to its owner and, once published, to anyone.
app.include_router(reports.owner_router)
app.include_router(reports.public_router)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded)


# ── Root ──────────────────────────────────────────────────────────────────────

@app.get("/", tags=["info"])
async def root():
    """
    What this service is. Public, so it says nothing about the operator's keys,
    quota or queue — those moved to the admin-only GET /admin/health (Phase 28).
    """
    return {
        "service": "AI App Builder Platform",
        "version": __version__,
        "status":  "running",
        "timestamp": utcnow().isoformat(),
        "endpoints": {"docs": "/docs", "health": "/health", "auth": "/auth"},
    }


# ── Health ────────────────────────────────────────────────────────────────────

def _llm_status(ks: dict, rl: dict, provider: str) -> str:
    if rl["any_daily_limited"]:
        return "quota_limited"
    if rl["max_cooldown_seconds"] > 0:
        return "rate_limited"
    if ks["available_keys"] == 0:
        return "missing_groq_keys" if provider == "groq" else "ollama_only"
    if ks["exhausted_keys"] > 0:
        return "degraded"
    return "healthy"


@app.get("/health", tags=["info"])
async def health():
    """
    Liveness, for anyone: up, which version, and one word for the LLM.

    Until Phase 28 this also returned every operator key's suffix and status,
    the rate-limit table and the day's token usage — to anyone who asked.
    That detail is now GET /admin/health.
    """
    from llm_client import get_key_status, get_rate_limit_status
    provider = getattr(config, "LLM_PROVIDER", "groq")
    return {
        "status": "healthy",
        "version": __version__,
        "timestamp": utcnow().isoformat(),
        "llm": {"status": _llm_status(get_key_status(), get_rate_limit_status(), provider)},
    }


@app.get("/admin/health", tags=["admin"])
async def admin_health(_admin: dict = Depends(require_admin)):
    """Everything /health used to say publicly: keys, rate limits, quota, pool."""
    from llm_client import get_key_status, get_rate_limit_status, get_daily_usage
    pool = job_runner.get_pool_status()
    ks   = get_key_status()
    rl   = get_rate_limit_status()
    provider = getattr(config, "LLM_PROVIDER", "groq")

    from tools import sandbox
    return {
        "status": "healthy",
        "version": __version__,
        "timestamp": utcnow().isoformat(),
        "worker_pool": pool,
        # Which isolation generated code runs under. `local` means none.
        "sandbox": {"backend": sandbox.backend(), "image": sandbox.IMAGE},
        "llm": {
            "status":          _llm_status(ks, rl, provider),
            "provider":        provider,
            "groq_keys_total":     ks["total_keys"],
            "groq_keys_available": ks["available_keys"],
            "groq_keys_exhausted": ks["exhausted_keys"],
            "exhausted_70b":       ks["exhausted_70b"],
            "exhausted_8b":        ks["exhausted_8b"],
            "fully_exhausted":     ks["fully_exhausted"],
            "rate_limits":         rl,
            # Phase 23: Groq reports the per-model tokens-per-day limit only in
            # the 429 that enforces it. This is the locally-kept count, so the
            # budget can be seen before it runs out rather than after.
            "daily_usage":         get_daily_usage(),
            "keys": ks["keys"],   # [{suffix: "...abc123", status: "available"}, ...]
        },
        "features": {
            "concurrent_builds":  True,
            "job_cancellation":   True,
            "zip_download":       True,
            "websocket_progress": True,
            "statistics":         True,
            "project_rebuild":    True,
            "auto_cleanup":       True,
            "multi_key_rotation": ks["total_keys"] > 1,
        },
    }


# ── Key management ────────────────────────────────────────────────────────────

@app.post("/admin/reset-keys", tags=["admin"])
async def reset_keys(_admin: dict = Depends(require_admin)):
    """
    Reset all exhausted Groq keys. Admin only — until Phase 28 anyone could.
    Call this after midnight when daily limits have refreshed,
    or after adding a new API key to .env and restarting.
    """
    from llm_client import _reset_exhausted, get_key_status
    _reset_exhausted()
    ks = get_key_status()
    return {
        "message": "All Groq keys reset to available",
        "keys_available": ks["available_keys"],
        "keys": ks["keys"],
    }


# ── SPA mount ─────────────────────────────────────────────────────────────────
# Serves the built frontend from this same origin, so one command runs the whole
# product: no second port, no CORS, no proxy.
#
# Registered LAST, and only if `frontend/dist` exists. Every API route above is
# already bound by the time this runs, so nothing here can shadow one; with no
# build present the whole block is a no-op and the app behaves exactly as it did
# before.

FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"

# Client-side routes that collide with a real API path. `GET /projects/{id}`
# returns JSON to the app and must keep doing so, but the *same* URL typed into
# the address bar is a page the SPA owns. The two are told apart by `Accept`:
# a browser navigation asks for text/html, `fetch` does not.
_SPA_ROUTE_PREFIXES = ("/dashboard", "/build", "/projects", "/stats",
                       # Phase 32: the public gallery's pages. Not `/gallery`,
                       # which is the API the pages read.
                       "/explore")

# …except where a path under one of those prefixes is an API endpoint that a
# browser is *supposed* to navigate to. `GET /projects/{id}/download` is one:
# the Download ZIP button calls `window.open`, which is an HTML navigation, so
# the rule above handed it the app shell and the browser saved — or rather did
# not save — 1.5KB of HTML instead of the archive. Nothing errored; the click
# simply did nothing.
_SPA_NAVIGATION_EXEMPT_SUFFIXES = ("/download",)


def _wants_html(request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _shell_response(index) -> FileResponse:
    """
    The app shell, marked so a browser cannot reuse it as the API's answer.

    The paths above serve TWO bodies from ONE URL, chosen by `Accept`. The
    shell used to go out with an ETag and Last-Modified but no Cache-Control
    and no Vary, so Chromium cached it heuristically under the bare URL — and
    the page's own `fetch` of that same URL was then answered from the cache
    with HTML. A reloaded, bookmarked or shared `/projects/<id>` said "Build
    not found" and a reloaded `/stats` said "No builds recorded yet"; only one
    request in three reached the server (critique F1, 2026-12-13).

    `Vary: Accept` keys the cache entry on what was asked for, and `no-cache`
    makes every reuse revalidate, which also means a new deploy's shell (with
    its new hashed asset names) is picked up on the next visit.
    """
    response = FileResponse(index)
    response.headers["Cache-Control"] = "no-cache"
    response.headers.add_vary_header("Accept")
    return response


def _is_spa_navigation_path(path: str) -> bool:
    """Is this a path the SPA owns, rather than one the API answers?"""
    if path.endswith(_SPA_NAVIGATION_EXEMPT_SUFFIXES):
        return False
    if path == "/":
        # Both the API's info endpoint and the product's landing page.
        return True
    return any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in _SPA_ROUTE_PREFIXES
    )


if FRONTEND_DIST.is_dir():

    app.mount(
        "/assets",
        StaticFiles(directory=FRONTEND_DIST / "assets"),
        name="spa-assets",
    )

    @app.middleware("http")
    async def spa_navigation(request, call_next):
        """
        Hand browser *navigations* to the SPA before routing sees them.

        Without this, opening `/projects/{id}` directly — a deep link, a
        refresh, a bookmark — renders the API's JSON in the browser instead of
        the build report, because that path really is an API route. Only GETs
        that explicitly ask for HTML are diverted, so every programmatic call
        still reaches its endpoint untouched.
        """
        path = request.url.path
        shared_url = request.method == "GET" and _is_spa_navigation_path(path)
        if shared_url and _wants_html(request):
            index = FRONTEND_DIST / "index.html"
            if index.is_file():
                return _shell_response(index)
        response = await call_next(request)
        if shared_url:
            # The API's answer on a URL that is also a page: say it depends on
            # `Accept` too, so neither body can be cached as the other.
            response.headers.add_vary_header("Accept")
        return response

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa_fallback(request: Request, full_path: str):
        """
        History fallback for every other client-side route.

        A request for a file that genuinely exists in dist (favicon, manifest)
        is served as itself; a browser *navigation* gets the shell and React
        Router takes it from there.

        Anything else gets a 404. Without that, this route answered every
        unmatched GET with the shell and HTTP 200 — so a mistyped API path read
        as success to a non-browser client, and a script downloading a build
        from the wrong URL saved an HTML page as its .zip and only found out
        when the archive would not open. A programmatic caller asking for a path
        that does not exist deserves to be told so.
        """
        candidate = (FRONTEND_DIST / full_path).resolve()
        # Containment check: a crafted path must not escape the dist directory.
        if full_path and candidate.is_file() and candidate.is_relative_to(FRONTEND_DIST):
            return FileResponse(candidate)

        index = FRONTEND_DIST / "index.html"
        if not index.is_file():
            raise HTTPException(status_code=404, detail="Frontend build not found")
        # The root is the app's entry point and stays reachable to anything.
        if full_path.strip("/") and not _wants_html(request):
            raise HTTPException(
                status_code=404, detail=f"Not found: /{full_path}"
            )
        return _shell_response(index)

    logger.info(f"🖥️  Serving SPA from {FRONTEND_DIST}")

else:
    logger.info(
        "🖥️  No frontend/dist — API only "
        "(run `npm run build` in frontend/ to serve the SPA too)"
    )
