"""The FastAPI application: health, readiness, the public key set, and the error envelope."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import sqlalchemy as sa
from fastapi import Depends, FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from aegis_sdlc.api.deps import get_signer
from aegis_sdlc.api.envelope import APIResponse, ErrorDetail
from aegis_sdlc.api.v1 import github, host_webhooks, incidents, repositories, work_items
from aegis_sdlc.core.config import Settings, get_settings
from aegis_sdlc.core.database import create_engine, create_session_factory, get_session
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.core.logs import configure_logging, log_context
from aegis_sdlc.security.jwks_cache import JwksCache
from aegis_sdlc.security.keys import LocalKeySigner, Signer, public_jwks
from aegis_sdlc.services import usage
from aegis_sdlc.tasks.dispatch import CeleryDispatcher, TaskDispatcher

logger = logging.getLogger(__name__)
# a caller's request id is kept only when it is short and plain (it goes into logs and a response header)
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")


def _error_response(status_code: int, code: str, message: str, details: dict[str, JsonValue]) -> JSONResponse:
    body = APIResponse[None](success=False, error=ErrorDetail(code=code, message=message, details=details))
    return JSONResponse(status_code=status_code, content=body.model_dump(mode="json"))


def register_error_handlers(app: FastAPI) -> None:
    """Render `AppError`, validation failures and anything unexpected as the error envelope."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return _error_response(exc.status_code, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # only where and why each field failed; the submitted values may be sensitive
        fields: list[JsonValue] = [
            {"location": [str(part) for part in error["loc"]], "message": str(error["msg"])}
            for error in exc.errors()
        ]
        return _error_response(
            422,  # the constant was renamed between Starlette releases
            "validation_error",
            "The request is not valid",
            {"fields": fields},
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return _error_response(exc.status_code, f"http_{exc.status_code}", str(exc.detail), {})

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.error("unhandled error", extra={"context": {"path": request.url.path}}, exc_info=exc)
        return _error_response(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "internal_error", "Something went wrong", {}
        )


def create_app(settings: Settings | None = None, dispatcher: TaskDispatcher | None = None) -> FastAPI:
    """Build the application.

    The signing key is loaded here, so a missing or wrong key stops the service at start-up.

    Args:
        settings: Settings to use; defaults to the environment's.
        dispatcher: Where background work is enqueued; defaults to Celery. Tests pass a recorder.

    Returns:
        The app, with `settings`, `signer`, `jwks_cache`, `engine` and `session_factory` on `app.state`.
    """
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.log_format)
    signer = LocalKeySigner.from_file(settings.signing_key_file, settings.signing_key_id, settings.app_env)
    engine = create_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    app = FastAPI(title="Aegis SDLC service", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.signer = signer
    app.state.engine = engine
    app.state.session_factory = create_session_factory(engine)
    app.state.jwks_cache = JwksCache(app_env=settings.app_env, ttl_seconds=settings.jwks_cache_seconds)
    app.state.dispatcher = dispatcher or CeleryDispatcher()
    register_error_handlers(app)

    @app.middleware("http")
    async def request_id(request: Request, call_next: Any) -> Any:
        """Every request has an id (the caller's `X-Request-ID`, or a new one): on its log lines and its response."""
        given = request.headers.get("x-request-id", "")
        rid = given if _REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
        with log_context(request_id=rid):
            response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        return response

    app.include_router(work_items.router)
    app.include_router(github.router)
    app.include_router(host_webhooks.router)
    app.include_router(incidents.router)
    app.include_router(repositories.router)

    @app.get("/healthz", response_model=APIResponse[dict[str, str]])
    async def healthz() -> APIResponse[dict[str, str]]:
        """Liveness: the process is up."""
        return APIResponse(success=True, data={"status": "ok"})

    @app.get("/readyz", response_model=APIResponse[dict[str, str]])
    async def readyz(session: Annotated[AsyncSession, Depends(get_session)]) -> APIResponse[dict[str, str]]:
        """Readiness: the database answers."""
        try:
            await session.execute(sa.text("SELECT 1"))
        except (SQLAlchemyError, OSError) as exc:
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="not_ready",
                message="The database is not reachable",
            ) from exc
        return APIResponse(success=True, data={"status": "ready"})

    @app.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
    async def metrics(session: Annotated[AsyncSession, Depends(get_session)]) -> PlainTextResponse:
        """Prometheus metrics, for the operators' scraper (not a client route: the gateway does not forward it)."""
        return PlainTextResponse(await usage.metrics_text(session), media_type="text/plain; version=0.0.4")

    @app.get("/.well-known/jwks.json", response_model=None)
    async def jwks(signer: Annotated[Signer, Depends(get_signer)]) -> dict[str, JsonValue]:
        """Our public key set, plain JWKS (not enveloped) as Aegis serves its own."""
        return public_jwks(signer)

    return app
