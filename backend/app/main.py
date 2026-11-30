"""Application factory: middleware, routers, lifecycle and the compiled dashboard."""

from __future__ import annotations

import asyncio
import hmac
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text

from app.api import admin, chaos_api, gateway, usage
from app.bootstrap import bootstrap
from app.config import get_settings
from app.db import create_all, dispose_engine, get_engine, get_session_factory
from app.errors import GatewayError, RateLimitExceeded
from app.logging_setup import configure_logging, log_extra
from app.metrics import HTTP_ACTIVE, render_metrics
from app.providers.config import log_provider_configuration, provider_configuration
from app.queue_service import get_worker
from app.redis_state import get_store
from app.telemetry import configure_telemetry
from app.timing import clear_phases, mark, server_timing_header, snapshot, snapshot_cpu, start_phases

log = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


async def _prepare_database() -> None:
    """SQLite and test runs create tables directly; production relies on Alembic."""
    settings = get_settings()
    if settings.environment == "test" or settings.database_url.startswith("sqlite"):
        await create_all()
        return
    required = ("providers", "requests", "provider_attempts", "feature_budgets", "budget_holds")
    async with get_engine().connect() as conn:
        present = [
            table
            for table in required
            if await conn.scalar(text("SELECT to_regclass(CAST(:name AS text))"), {"name": table}) is not None
        ]
    if len(present) != len(required):
        message = (
            "database schema is missing or out of date; run `alembic upgrade head` "
            "before starting the gateway"
        )
        log.error(message)
        raise RuntimeError(message)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging()
    log.info("gateway starting", extra=log_extra(environment=settings.environment, version=settings.version))
    await _prepare_database()
    await bootstrap()
    async with get_session_factory()() as session:
        await log_provider_configuration(session)
    worker = get_worker()
    if settings.queue_enabled:
        await worker.start()
    app.state.started_at = time.time()
    yield
    await worker.stop()
    with suppress(Exception):
        await get_store().close()
    await dispose_engine()
    log.info("gateway stopped")


_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


def request_id_from_header(value: str | None) -> str:
    candidate = (value or "").strip()
    return candidate if _REQUEST_ID.fullmatch(candidate) else str(uuid4())


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=settings.version,
        description=(
            "A self-healing, multi-provider LLM gateway with circuit breakers, bounded retries, "
            "ordered failover, cost accounting and operator observability."
        ),
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request_id_from_header(request.headers.get("X-Request-Id"))
        request.state.request_id = request_id
        start_phases()
        counted_active = request.url.path != "/metrics"
        if counted_active:
            HTTP_ACTIVE.inc()
        started = mark()
        try:
            response = await call_next(request)
            duration_ms = (time.perf_counter() - started[0]) * 1000
            cpu_ms = (time.thread_time() - started[1]) * 1000
            response.headers["X-Request-Id"] = request_id
            if settings.node_name:
                response.headers["X-Gateway-Node"] = settings.node_name
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Frame-Options"] = "DENY"
            if settings.request_timing_enabled:
                phases = snapshot()
                phases["total"] = round(duration_ms, 3)
                cpu = snapshot_cpu()
                cpu["total"] = round(cpu_ms, 3)
                response.headers["Server-Timing"] = server_timing_header(phases, cpu)
            if request.url.path not in ("/metrics", "/healthz", "/readyz"):
                log.info(
                    "http request",
                    extra={
                        "request_id": request_id,
                        "method": request.method,
                        "path": request.url.path,
                        "status": response.status_code,
                        "extra_fields": {"duration_ms": round(duration_ms, 2)},
                    },
                )
            return response
        finally:
            if counted_active:
                HTTP_ACTIVE.dec()
            clear_phases()

    def too_large(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "error": {
                    "message": f"Request body exceeds the {settings.max_request_bytes} byte limit",
                    "type": "payload_too_large",
                    "code": "payload_too_large",
                    "class": "bad_request",
                    "retryable": False,
                    "request_id": getattr(request.state, "request_id", None),
                }
            },
            status_code=413,
        )

    @app.middleware("http")
    async def limit_body_size(request: Request, call_next):
        if request.method in ("POST", "PUT", "PATCH"):
            length = request.headers.get("content-length")
            if length and length.isdigit():
                if int(length) > settings.max_request_bytes:
                    return too_large(request)
            elif not length:
                # Chunked bodies have no Content-Length. Buffer up to the cap so the
                # ASGI app never receives an unbounded body.
                chunks: list[bytes] = []
                size = 0
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > settings.max_request_bytes:
                        return too_large(request)
                    chunks.append(chunk)
                request._body = b"".join(chunks)  # type: ignore[attr-defined]
        return await call_next(request)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-API-Key",
            "X-Admin-Key",
            "X-Chaos-Key",
            "Idempotency-Key",
            "X-Request-Id",
        ],
        expose_headers=[
            "X-Request-Id",
            "X-Gateway-Provider",
            "X-Gateway-Model",
            "X-Gateway-Attempts",
            "X-Gateway-Failovers",
            "X-Gateway-Cache",
            "X-Gateway-Cost-USD",
            "X-Gateway-Cost-Source",
            "X-Gateway-Feature",
            "X-Gateway-Request-Class",
            "X-Gateway-Routing-Reason",
            "X-RateLimit-Limit",
            "X-RateLimit-Remaining",
            "Idempotency-Replayed",
            "X-Deferred-Status",
        ],
    )

    @app.exception_handler(GatewayError)
    async def gateway_error_handler(request: Request, exc: GatewayError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        headers = {"X-Request-Id": request_id} if request_id else {}
        if isinstance(exc, RateLimitExceeded):
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(exc.to_envelope(request_id), status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        details = [
            {
                "location": list(error.get("loc", [])),
                "message": error.get("msg", ""),
                "type": error.get("type", ""),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            {
                "error": {
                    "message": "Request validation failed",
                    "type": "invalid_request",
                    "code": "invalid_request",
                    "class": "bad_request",
                    "retryable": False,
                    "request_id": request_id,
                    "details": {"errors": details},
                }
            },
            status_code=422,
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        request_id = getattr(request.state, "request_id", None)
        log.exception("unhandled gateway error", extra={"request_id": request_id})
        return JSONResponse(
            {
                "error": {
                    "message": "The gateway encountered an internal error",
                    "type": "internal_error",
                    "code": "internal_error",
                    "class": "internal",
                    "retryable": True,
                    "request_id": request_id,
                }
            },
            status_code=500,
        )

    app.include_router(gateway.router)
    app.include_router(usage.router)
    app.include_router(admin.router)
    app.include_router(chaos_api.router)

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, object]:
        return {
            "name": settings.app_name,
            "version": settings.version,
            "environment": settings.environment,
            "docs": "/docs",
            "dashboard": "/dashboard",
            "health": "/healthz",
            "metrics": "/metrics",
        }

    @app.get("/healthz", tags=["operations"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": settings.version}

    @app.get("/readyz", tags=["operations"])
    async def readyz() -> JSONResponse:
        checks: dict[str, bool] = {}

        # Readiness must fail fast. Without a deadline, a dead PostgreSQL host
        # leaves the probe blocked in the connection pool and the orchestrator
        # cannot distinguish "slow" from "unavailable".
        async def _database_check() -> list[dict[str, Any]]:
            async with get_session_factory()() as session:
                await session.execute(select(1))
                return await provider_configuration(session)

        try:
            reports = await asyncio.wait_for(_database_check(), timeout=2.0)
            checks["database"] = True
            enabled = [report for report in reports if report["enabled"]]
            checks["providers"] = bool(enabled) and all(report["configured"] for report in enabled)
        except Exception:
            checks["database"] = False
            checks["providers"] = False
        try:
            checks["redis"] = bool(await asyncio.wait_for(get_store().ping(), timeout=2.0))
        except Exception:
            checks["redis"] = False
        checks["worker"] = get_worker().running or not settings.queue_enabled
        ready = all(checks.values())
        return JSONResponse(
            {"status": "ready" if ready else "degraded", "checks": checks},
            status_code=200 if ready else 503,
        )

    @app.get("/metrics", tags=["operations"])
    async def metrics(
        authorization: str | None = Header(default=None),
        x_metrics_token: str | None = Header(default=None),
    ) -> Response:
        expected = settings.metrics_token
        if expected is not None:
            plain = expected.get_secret_value()
            scheme, _, credential = (authorization or "").partition(" ")
            bearer = credential.strip() if scheme.lower() == "bearer" else ""
            # Accept either credential; a stray X-Metrics-Token header must not
            # invalidate a correct Authorization header.
            provided = [value for value in (x_metrics_token, bearer) if value]
            if not any(hmac.compare_digest(value, plain) for value in provided):
                return Response(
                    content='{"error":{"code":"unauthorized","message":"metrics token required"}}',
                    media_type="application/json",
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        body, content_type = render_metrics()
        return Response(content=body, media_type=content_type)

    if (STATIC_DIR / "index.html").exists():
        assets = STATIC_DIR / "assets"
        if assets.is_dir():
            app.mount("/dashboard/assets", StaticFiles(directory=assets), name="dashboard-assets")

        @app.get("/dashboard", include_in_schema=False)
        @app.get("/dashboard/{path:path}", include_in_schema=False)
        async def dashboard(path: str = "") -> Response:
            candidate = (STATIC_DIR / path).resolve()
            if path and candidate.is_file() and STATIC_DIR.resolve() in candidate.parents:
                return FileResponse(candidate)
            return FileResponse(STATIC_DIR / "index.html")

    configure_telemetry(app)
    return app


app = create_app()
