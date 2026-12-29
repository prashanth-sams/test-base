"""The FastAPI application: wiring, security headers, error mapping, static assets.

Three things happen here that are worth reading before changing anything.

**Errors are mapped once.** Every route raises
:class:`~test_base.errors.TestBaseError` subclasses and never builds an HTTP
response by hand, so the JSON shape of a failure — ``{error, message, detail}`` —
is guaranteed identical across the API and matches what the CLI prints.

**Security headers are applied to everything**, including the static dashboard and
the OpenAPI docs. The CSP is restrictive by default (``default-src 'none'``),
which is only possible because the frontend ships no inline scripts, no inline
styles and no remote origins — see ADR-0001 D7. If you ever find yourself
loosening the CSP to make a feature work, the feature is wrong, not the policy.

**The dashboard is served from the wheel.** ``test_base/web`` is packaged, mounted
read-only, and served with an ETag; there is no separate web server to run and no
build step to forget.

**Every response carries ``X-Request-ID``** (ADR-0006 D4): the proxy's, when it
sent a plausible one, otherwise a new one. The audit log records it, so an entry
can be matched against the proxy's own log line for the same request.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import exc as sa_exc
from starlette.concurrency import run_in_threadpool
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from test_base.api.proxies import ProxyTrust
from test_base.api.routes import (
    access,
    audit,
    failures,
    gates,
    health,
    imports,
    queries,
    retention,
    runs,
    server,
    stream,
    tokens,
)
from test_base.config import Settings, get_settings
from test_base.errors import StorageBusyError, TestBaseError
from test_base.logging import configure_logging, get_logger
from test_base.service.access import Authenticator, enable_auth_if_tokens_stored
from test_base.service.runtime import AppContext, create_context
from test_base.storage.db import is_contention
from test_base.version import __version__

__all__ = ["create_app", "web_root"]

logger = get_logger(__name__)

API_PREFIX = "/api/v1"

#: How often the server writes the stored tokens' last use (ADR-0006 D2).
USAGE_FLUSH_SECONDS = 60.0

#: What a forwarded request id may look like. Anything else is replaced, because
#: the value is echoed in a header and kept in the audit log.
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:\-]{1,64}")

DESCRIPTION = """
One live dashboard for every test run — any team, any framework, any CI.

Test Base accepts test results from any language and any framework over plain
HTTP. There is no required client library: `curl` is a first-class publisher.

* **Import a report file** — `POST /api/v1/imports` with a JUnit XML or Test Base
  canonical JSON file and the metadata that describes the run.
* **Publish live** — `POST /api/v1/runs` to open a run, then stream
  `POST /api/v1/runs/{run_id}/events` as tests finish, then
  `POST /api/v1/runs/{run_id}/finish`.
* **Watch** — `GET /api/v1/events/stream` is Server-Sent Events with heartbeats
  and `Last-Event-ID` replay.
* **Gate** — `GET /api/v1/runs/{run_id}/gate` judges a run by its project's
  quality gate: `passed`, `failed`, or `pending` while it is still going.

Every write is idempotent. Reposting an event, a batch or a whole report never
duplicates a test or moves a count.
"""


def web_root() -> Path:
    """Where the packaged dashboard lives.

    Uses ``importlib.resources`` so it resolves correctly from an installed
    wheel, a zipapp or a source checkout, rather than assuming a path relative
    to this file.
    """
    return Path(str(files("test_base").joinpath("web")))


class _SecurityHeadersMiddleware:
    """Adds the headers that make an XSS in stored test output non-exploitable,
    and the one that stops a browser running last release's dashboard.

    Written as raw ASGI rather than ``BaseHTTPMiddleware`` because the latter
    buffers responses, which would defeat the whole point of the SSE endpoint.

    **The cache header is not a performance tweak.** ``StaticFiles`` sends an
    ``ETag`` and a ``Last-Modified`` but no ``Cache-Control``, and a response
    with a validator and no freshness directive is one a browser may cache
    *heuristically* — commonly a tenth of the file's age — serving it for hours
    without ever asking whether it changed. The dashboard is a dozen plain
    ``.js`` files at stable paths, so the symptom of that is an upgraded Test Base
    running the previous version's JavaScript against the current version's
    markup: no error, no console message, just a feature that silently is not
    there. ``no-cache`` does not mean "do not store" — it means "revalidate
    first", so the browser still gets a 304 and the bytes still come from disk
    cache. The cost is one conditional request per asset per load; the thing it
    buys is that shipping a fix actually ships it.
    """

    def __init__(self, app: Any, settings: Settings) -> None:
        self.app = app
        self.headers: list[tuple[bytes, bytes]] = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"cross-origin-opener-policy", b"same-origin"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()"),
        ]
        #: Sent for the dashboard only. The API sets its own caching where it
        #: wants any, and SSE must never be cached at all.
        self.revalidate: tuple[bytes, bytes] = (b"cache-control", b"no-cache")
        if settings.csp:
            self.headers.append((b"content-security-policy", settings.csp.encode("latin-1")))

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_dashboard = path == "/" or path.startswith("/assets/")

        async def send_with_headers(message: Any) -> None:
            if message["type"] == "http.response.start":
                existing = {key.lower() for key, _ in message.get("headers", [])}
                message.setdefault("headers", [])
                for key, value in self.headers:
                    if key not in existing:
                        message["headers"].append((key, value))
                if is_dashboard and self.revalidate[0] not in existing:
                    message["headers"].append(self.revalidate)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _RequestIdMiddleware:
    """Gives every request an id, and every response an ``X-Request-ID`` header.

    Raw ASGI for the same reason as the security headers: ``BaseHTTPMiddleware``
    buffers responses, and the SSE endpoint must not be buffered.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = ""
        for key, value in scope.get("headers", []):
            if key == b"x-request-id":
                incoming = value.decode("latin-1").strip()
                break
        request_id = incoming if _REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        scope.setdefault("state", {})["request_id"] = request_id
        header = (b"x-request-id", request_id.encode("latin-1"))

        async def send_with_id(message: Any) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                message["headers"].append(header)
            await send(message)

        await self.app(scope, receive, send_with_id)


async def _flush_usage_forever(authenticator: Authenticator) -> None:
    while True:
        await asyncio.sleep(USAGE_FLUSH_SECONDS)
        await run_in_threadpool(authenticator.flush_usage)


def _install_error_handlers(app: FastAPI) -> None:
    """One place where an exception becomes an HTTP response."""

    @app.exception_handler(TestBaseError)
    async def _test_base_error(_: Request, exc: TestBaseError) -> JSONResponse:
        if isinstance(exc, StorageBusyError):
            # Expected under a burst of publishers, and answered with a retry.
            logger.warning("%s: %s", exc.code, exc.message)
        elif exc.http_status >= 500:
            logger.error("%s: %s", exc.code, exc.message)
        else:
            logger.debug("%s: %s", exc.code, exc.message)
        headers: dict[str, str] = {}
        if exc.http_status == 401:
            headers["WWW-Authenticate"] = "Bearer"
        if isinstance(exc, StorageBusyError):
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(exc.to_dict(), status_code=exc.http_status, headers=headers or None)

    @app.exception_handler(sa_exc.OperationalError)
    async def _database_error(_: Request, exc: sa_exc.OperationalError) -> JSONResponse:
        # Contention that SQLite reported itself — the writer queue in
        # storage/db.py keeps one process's writers in line, but a second
        # process (a `test-base ingest` beside the server) can still hold the
        # lock. Either way nothing was written and a retry succeeds; a
        # traceback and a dropped connection told the publisher neither.
        if is_contention(exc):
            busy = StorageBusyError("The database is busy with other writes. Retry shortly.")
            logger.warning("%s: %s", busy.code, exc.orig)
            return JSONResponse(
                busy.to_dict(),
                status_code=busy.http_status,
                headers={"Retry-After": str(busy.retry_after)},
            )
        logger.error("database error: %s", exc.orig)
        return JSONResponse(
            {"error": "storage_error", "message": "The database could not complete the request."},
            status_code=500,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default shape is `{"detail": [...]}`; ours is the same shape
        # as every other error so a client needs exactly one error parser.
        return JSONResponse(
            {
                "error": "validation_error",
                "message": "the request body did not match the expected schema",
                "detail": {"errors": _jsonable_errors(exc.errors())},
            },
            status_code=422,
        )


def _jsonable_errors(errors: Sequence[Any]) -> list[dict[str, Any]]:
    """Strip the non-serializable ``ctx`` Pydantic sometimes attaches."""
    cleaned: list[dict[str, Any]] = []
    for error in errors:
        item = {key: value for key, value in error.items() if key != "ctx"}
        item["loc"] = [str(part) for part in item.get("loc", ())]
        cleaned.append(item)
    return cleaned


def create_app(
    settings: Settings | None = None,
    *,
    context: AppContext | None = None,
) -> FastAPI:
    """Build the application.

    Pass ``context`` to reuse an already-built one — that is how the CLI avoids
    opening the database twice, and how tests bind the app to a temporary
    directory.
    """
    settings = settings or (context.settings if context else get_settings())
    configure_logging(settings)

    owns_context = context is None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.context = context or create_context(settings)
        # Writes happen on worker threads; the bus needs this loop to publish onto.
        app.state.context.bus.bind_loop()
        enable_auth_if_tokens_stored(app.state.context)
        authenticator = Authenticator(app.state.context)
        app.state.authenticator = authenticator
        app.state.proxies = ProxyTrust.from_settings(settings.trusted_proxies)
        app.state.settings = settings
        for warning in settings.check_bind_safety():
            logger.warning(warning)
        logger.info("Test Base %s ready — data in %s", __version__, settings.data_dir)
        flusher = asyncio.create_task(_flush_usage_forever(authenticator))
        try:
            yield
        finally:
            flusher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await flusher
            await run_in_threadpool(authenticator.flush_usage)
            if owns_context:
                app.state.context.close()

    app = FastAPI(
        title="Test Base",
        version=__version__,
        description=DESCRIPTION,
        summary="One live dashboard for every test run — any team, any framework, any CI.",
        license_info={"name": "Apache-2.0", "identifier": "Apache-2.0"},
        lifespan=lifespan,
        root_path=settings.root_path,
        docs_url="/api/docs",
        redoc_url="/api/redoc",
        openapi_url="/api/openapi.json",
    )

    _install_error_handlers(app)

    app.include_router(health.router)
    app.include_router(imports.router, prefix=API_PREFIX)
    app.include_router(runs.router, prefix=API_PREFIX)
    app.include_router(queries.router, prefix=API_PREFIX)
    app.include_router(failures.router, prefix=API_PREFIX)
    app.include_router(gates.router, prefix=API_PREFIX)
    app.include_router(stream.router, prefix=API_PREFIX)
    app.include_router(retention.router, prefix=API_PREFIX)
    app.include_router(server.router, prefix=API_PREFIX)
    app.include_router(tokens.router, prefix=API_PREFIX)
    app.include_router(access.router, prefix=API_PREFIX)
    app.include_router(audit.router, prefix=API_PREFIX)

    if settings.cors_allow_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allow_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=[
                "authorization",
                "content-type",
                "x-api-key",
                "x-idempotency-key",
                "x-request-id",
            ],
            expose_headers=["x-request-id"],
        )
    if settings.trusted_hosts:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
    app.add_middleware(_SecurityHeadersMiddleware, settings=settings)
    app.add_middleware(_RequestIdMiddleware)

    _mount_dashboard(app)
    return app


def _mount_dashboard(app: FastAPI) -> None:
    """Serve the packaged dashboard at ``/``.

    Mounted last so it cannot shadow an API route, and served through an
    explicit index handler so that ``/`` and any client-side route both resolve
    to the same file.
    """
    root = web_root()
    if not root.is_dir():  # pragma: no cover - only in a broken install
        logger.warning("dashboard assets are missing from %s; serving the API only", root)
        return

    assets = root / "assets"
    if assets.is_dir():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    index = root / "index.html"

    @app.get("/", include_in_schema=False)
    async def dashboard() -> Response:
        if not index.is_file():  # pragma: no cover
            return JSONResponse({"error": "not_found", "message": "dashboard not installed"}, 404)
        return FileResponse(index, media_type="text/html")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        icon = root / "assets" / "favicon.svg"
        if icon.is_file():
            return FileResponse(icon, media_type="image/svg+xml")
        return Response(status_code=204)
