"""FastAPI application factory."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from aegis_kb import __version__
from aegis_kb.api.guard import RequestGuard
from aegis_kb.api.routes import documents, hooks, ops, search, sources
from aegis_kb.api.schemas import Problem
from aegis_kb.config import Settings, get_settings
from aegis_kb.errors import AegisError
from aegis_kb.observability import (
    configure_logging,
    current_trace_id,
    make_traceparent,
    new_trace_id,
    parse_traceparent,
    trace_context,
)
from aegis_kb.services import Services, build_services

log = logging.getLogger("aegis_kb.api")


def _problem(
    status: int, code: str, title: str, detail: str, errors: list[dict[str, object]] | None = None
) -> JSONResponse:
    body = Problem(
        type=f"https://aegis.rite.digital/problems/{code}",
        title=title,
        status=status,
        code=code,
        detail=detail,
        trace_id=current_trace_id(),
        errors=errors,
    )
    return JSONResponse(
        body.model_dump(exclude_none=True), status_code=status, media_type="application/problem+json"
    )


def create_app(services: Services | None = None, settings: Settings | None = None) -> FastAPI:
    """Pass `services` in tests; in production they are built from settings on start-up."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owned = services is None
        svc = services or await build_services(settings or get_settings())
        app.state.services = svc
        try:
            yield
        finally:
            if owned:
                await svc.aclose()

    app = FastAPI(
        title="Aegis knowledge service",
        version=__version__,
        description="RAG ingestion and hybrid retrieval for Aegis (aegis-kb).",
        lifespan=lifespan,
    )
    if services is not None:
        app.state.services = services  # available without running the lifespan (e.g. ASGI test clients)

    # Size and token checks before any body is read; added first, so it runs inside the
    # tracing middleware below and its refusals are logged and traced too.
    app.add_middleware(RequestGuard)

    @app.middleware("http")
    async def trace_and_log(request: Request, call_next):  # type: ignore[no-untyped-def]
        tid = parse_traceparent(request.headers.get("traceparent")) or new_trace_id()
        started = time.monotonic()
        with trace_context(tid):
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled error", extra={"path": request.url.path})
                response = _problem(500, "internal_error", "Internal error", "an unexpected error occurred")
            response.headers["traceparent"] = make_traceparent(tid)
            log.info(
                "request",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "ms": round((time.monotonic() - started) * 1000, 1),
                },
            )
            return response

    @app.exception_handler(AegisError)
    async def aegis_error(_: Request, exc: AegisError) -> JSONResponse:
        if exc.status >= 500:
            log.warning("request failed", extra={"code": exc.code, "detail": exc.detail})
        return _problem(exc.status, exc.code, exc.title, exc.detail)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [
            {"loc": [str(p) for p in e["loc"]], "msg": e["msg"], "type": e["type"]} for e in exc.errors()
        ]
        return _problem(422, "validation_failed", "Validation failed", "the request is not valid", errors)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed", 413: "payload_too_large"}
        return _problem(
            exc.status_code, codes.get(exc.status_code, "http_error"), "Request failed", str(exc.detail)
        )

    for r in (ops.router, sources.router, documents.router, search.router, hooks.router):
        app.include_router(r)
    return app


def create_app_from_env() -> FastAPI:
    """Entry point for uvicorn: `uvicorn aegis_kb.api.app:create_app_from_env --factory`."""
    s = get_settings()
    configure_logging(s.log_level)
    return create_app(settings=s)
