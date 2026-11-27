import asyncio
import logging
import logging.handlers
import os
import sys
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path


def _install_file_logging() -> None:
    """If BACKEND_LOG_FILE is set, mirror everything (uvicorn access + app
    logs + uncaught exceptions) to that file with line-buffered flush.

    Windows note: Start-Process -RedirectStandardOutput buffers writes inside
    the child process, so uvicorn.err.log stays at 0 bytes for minutes — we
    can't debug what we can't see. Python's RotatingFileHandler flushes on
    every emit, so logs appear immediately.

    Called BEFORE the heavy app imports below so the file appears even while
    pandas/sklearn are still loading (Windows AV can stretch first-import to
    a minute+ — invisible without this)."""
    path = os.environ.get("BACKEND_LOG_FILE")
    if not path:
        return
    log_path = Path(path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    handler = logging.handlers.RotatingFileHandler(
        log_path, maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-5s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    ))
    handler.setLevel(logging.INFO)

    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    # uvicorn's default config disables propagation on these loggers, so we
    # have to attach the handler directly. They DO propagate when we re-enable
    # it — but that'd double-log via root. Keep propagate=False.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"):
        lg = logging.getLogger(name)
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
        lg.propagate = False

    def _hook(exc_type, exc, tb):
        logging.getLogger("unhandled").error(
            "uncaught %s: %s", exc_type.__name__, exc, exc_info=(exc_type, exc, tb)
        )
    sys.excepthook = _hook

    logging.getLogger("boot").info("file logging installed -> %s", log_path)


_install_file_logging()
logger = logging.getLogger(__name__)
_boot_t0 = time.monotonic()
logger.info("importing fastapi + heavy deps…")

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .core.config import get_settings
from .db.base import bootstrap_admin, init_db
from .version import APP_VERSION, about_payload

logger.info("light imports done in %.2fs", time.monotonic() - _boot_t0)

settings = get_settings()

# ── Background warmup ────────────────────────────────────────────────────────
# The heavy, slow imports (pandas/scipy/sklearn pulled in transitively by the
# routers + algorithm registry) are DEFERRED to a background thread, so the
# server binds the port and answers /api/health in ~2 s even when Windows
# Defender cold-scans those packages on first read (which can take many minutes).
#
# This is the real fix for the start-up trap: previously every restart paid the
# full cold-import BEFORE binding, so overlapping launches all cold-imported in
# parallel and then raced to bind (Errno 10048). Now the socket is up instantly;
# data routes answer 503 "warming up" until the thread finishes mounting them.
_WARM: dict = {"ready": False, "error": None, "t0": time.monotonic()}


def _warmup(app: "FastAPI") -> None:
    try:
        t0 = time.monotonic()
        logger.info("warmup: importing routers + heavy deps…")
        from .algorithms import bootstrap as _algo_bootstrap  # noqa: F401  (triggers registration)
        from .api import algorithms as algorithms_api
        from .api import artifacts as artifacts_api
        from .api import auth as auth_api
        from .api import chat as chat_api
        from .api import datasets as datasets_api
        from .api import feedback as feedback_api
        from .api import home as home_api
        from .api import mappings as mappings_api
        from .api import oidc as oidc_api
        from .api import skills as skills_api
        from .api import templates as templates_api

        app.include_router(auth_api.router, prefix="/api")
        # OIDC routes are always mounted (cheap); they self-404 when disabled, and
        # /auth/oidc/config stays reachable so the login page can probe SSO state.
        app.include_router(oidc_api.router, prefix="/api")
        if settings.oidc_enabled:
            from .core.oidc import init_oidc
            init_oidc()
        app.include_router(datasets_api.router, prefix="/api")
        app.include_router(artifacts_api.router, prefix="/api")
        app.include_router(algorithms_api.router, prefix="/api")
        app.include_router(chat_api.router, prefix="/api")
        app.include_router(templates_api.router, prefix="/api")
        app.include_router(feedback_api.router, prefix="/api")
        app.include_router(mappings_api.router, prefix="/api")
        app.include_router(skills_api.router, prefix="/api")
        app.include_router(home_api.router, prefix="/api")
        # A2A (Agent2Agent): other agents call this one. Routes self-404 while the
        # admin switch (设置 → A2A 对外访问) is off.
        from .a2a import router as a2a_router
        app.include_router(a2a_router.public_router)
        app.include_router(a2a_router.admin_router, prefix="/api")
        app.openapi_schema = None  # invalidate cache so the new routes appear in /openapi.json

        # Touch sklearn/scipy too while we're paying the cold-scan cost, so the
        # first PCA / AI-codegen call isn't the one that waits on it.
        try:
            import sklearn.linear_model  # noqa: F401
            import sklearn.metrics  # noqa: F401
            import sklearn.preprocessing  # noqa: F401
            import scipy.optimize  # noqa: F401
            import scipy.signal  # noqa: F401
            import scipy.stats  # noqa: F401
        except Exception as e:  # noqa: BLE001
            logger.warning("warmup: sklearn/scipy prewarm skipped (%s: %s)", type(e).__name__, e)

        _WARM["ready"] = True
        logger.info("warmup: routers ready in %.2fs", time.monotonic() - t0)
    except Exception as e:  # noqa: BLE001
        _WARM["error"] = f"{type(e).__name__}: {e}"
        logger.exception("warmup FAILED")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # init_db is light (no pandas) and the async sqlite engine is loop-bound, so
    # it must run on THIS event loop — keep it here. The slow router imports go to
    # a daemon thread that does pure imports + sync include_router (no loop use),
    # so there's no cross-loop hazard.
    await init_db()
    try:
        from .services.storage import startup_housekeeping
        hk = startup_housekeeping()
        if any(hk.values()):
            logger.info("storage housekeeping: %s", hk)
    except Exception:  # noqa: BLE001
        logger.exception("storage housekeeping failed; continuing")
    # Legacy /save inserted one row per version; fold those into one live row +
    # version history so slug lookups are unambiguous. Light (no pandas).
    try:
        from .services.algo_store import dedupe_algorithms
        folded = await dedupe_algorithms()
        if folded:
            logger.info("folded %d duplicate algorithm rows into version history", folded)
    except Exception:  # noqa: BLE001
        logger.exception("algorithm dedupe failed; continuing")
    # First-run admin seed (no-op when unconfigured or already present). On the
    # event loop because it touches the loop-bound sqlite engine, like init_db.
    # Never let a bootstrap failure brick startup — degrade to manual signup.
    try:
        await bootstrap_admin()
    except Exception:  # noqa: BLE001
        logger.exception("bootstrap_admin failed; starting without a seeded admin")
    threading.Thread(target=_warmup, args=(app,), daemon=True, name="warmup").start()
    # 改进清单-3 · R1: retention sweep — once now (catch-up after downtime), then daily.
    import asyncio as _asyncio
    retention_task = None
    try:
        from .services.retention import daily_loop
        retention_task = _asyncio.create_task(daily_loop())
    except Exception:  # noqa: BLE001
        logger.exception("could not start the retention job")
    # A2A: re-queue tasks a restart interrupted, once the routers are mounted.
    a2a_recover = None
    try:
        from .a2a.runner import recover_when_ready
        a2a_recover = _asyncio.create_task(recover_when_ready(_WARM))
    except Exception:  # noqa: BLE001
        logger.exception("could not schedule A2A recovery")
    yield
    if retention_task is not None:
        retention_task.cancel()
    if a2a_recover is not None:
        a2a_recover.cancel()


app = FastAPI(title="RLab Cortex Data Agent API", version=APP_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# OIDC (Authlib) stashes PKCE verifier / state / nonce in the request session
# between /login and /callback, so SessionMiddleware is required — but only when
# OIDC is enabled (signed-cookie session, keyed by the app secret).
if settings.oidc_enabled:
    from starlette.middleware.sessions import SessionMiddleware

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",  # allow the top-level GET redirect back from the auth center
        https_only=False,  # TLS is terminated at the reverse proxy; cookie still flows
    )
    logger.info("OIDC enabled — SessionMiddleware mounted (issuer=%s)", settings.oidc_issuer)

@app.exception_handler(FileNotFoundError)
async def _file_gone(request: Request, exc: FileNotFoundError):
    """A dataset whose data was cleaned up (or whose file went missing)."""
    return JSONResponse({"detail": "这份数据已被清理或文件已丢失，无法读取。", "gone": True}, status_code=410)


# Paths that must work before warmup finishes (no heavy deps needed).
_ALWAYS_OPEN = ("/api/health", "/api/ready", "/api/about", "/openapi.json", "/docs", "/redoc")


@app.middleware("http")
async def _no_server_paths(request: Request, call_next):
    """Safety net: no JSON response may leak a server filesystem path (upload
    root or sandbox temp dir). Endpoints scrub at the source; this catches any
    path that slips through (error texts, logs, nested results). Streaming
    responses (SSE) are scrubbed where they are produced (api/chat.py)."""
    response = await call_next(request)
    if not response.headers.get("content-type", "").startswith("application/json"):
        return response
    body = b"".join([chunk async for chunk in response.body_iterator])
    from .services.storage import scrub, upload_root
    markers = (str(upload_root()).encode(), upload_root().as_posix().encode(), b"da_sbox_")
    headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
    if any(m in body or m.replace(b"\\", b"\\\\") in body for m in markers):
        import json as _json
        try:
            body = _json.dumps(scrub(_json.loads(body)), ensure_ascii=False).encode("utf-8")
        except ValueError:
            pass
    from fastapi.responses import Response as _Resp
    return _Resp(content=body, status_code=response.status_code, headers=headers,
                 media_type=response.media_type)


@app.middleware("http")
async def _warm_gate(request: Request, call_next):
    """Until warmup mounts the routers, answer data routes with a clear, retryable
    503 instead of a 404 (route not mounted yet) or a hang."""
    path = request.url.path
    if _WARM["ready"] or path in _ALWAYS_OPEN:
        return await call_next(request)
    if _WARM["error"]:
        return JSONResponse({"detail": f"backend failed to start: {_WARM['error']}"}, status_code=500)
    return JSONResponse(
        {"detail": "后端正在启动(首次加载科学计算库可能较慢),请稍候重试。", "warming": True},
        status_code=503,
    )


@app.get("/api/health")
async def health():
    return {"ok": True, "service": "numetrix-api", "version": APP_VERSION, "ready": _WARM["ready"]}


@app.get("/api/about")
async def about():
    """Version, changelog and linked documents for the in-app「关于」panel.
    Stays open before warmup (static data, no DB / heavy deps)."""
    return about_payload()


@app.get("/api/ready")
async def ready():
    """Warmup progress — the frontend / launcher polls this to know when the
    data routes are live."""
    return {
        "ready": _WARM["ready"],
        "error": _WARM["error"],
        "elapsed_s": round(time.monotonic() - _WARM["t0"], 1),
    }


