import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from prometheus_client import make_asgi_app

from app.api import wellknown
from app.api.v1 import (
    act,
    agents,
    ai_feedback,
    ai_models,
    app_settings,
    approvals,
    ask,
    audit,
    auth,
    catalog,
    code_fix,
    detection,
    fault_suggestions,
    fix_records,
    health,
    inbox,
    incidents,
    kb_backfill,
    killswitch,
    knowledge_docs,
    maps,
    network,
    notification_email,
    notifications,
    oversight,
    people,
    platform,
    products,
    reports,
    retention,
    sdlc,
    search,
    security,
)
from app.core.config import settings
from app.core.errors import register_error_handlers
from app.core.logging import (
    correlation_id_ctx,
    setup_logging,
    warn_if_database_unencrypted,
)
from app.core.telemetry import setup_tracing


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Set up logging and tracing for the life of the app. Detections arriving over the
    event bus are consumed by the worker, not the API."""
    setup_logging()
    setup_tracing("api")
    warn_if_database_unencrypted()
    yield


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    debug=settings.debug,
    lifespan=lifespan,
)
# Patterns are searched in the whole URL: anchored, so /api/v1/health/... is still traced.
FastAPIInstrumentor.instrument_app(app, excluded_urls="/health$,/metrics")

# Prometheus metrics. Not proxied by the console's nginx, so reachable only on the backend port.
app.mount("/metrics", make_asgi_app())

# CORS for a console served from another origin (e.g. `npm run dev`); origins come from .env.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Error handling
register_error_handlers(app)


# Correlation ID Middleware
@app.middleware("http")
async def correlation_id_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    correlation_id = request.headers.get("X-Correlation-ID") or str(uuid.uuid4())
    token = correlation_id_ctx.set(correlation_id)
    try:
        response: Response = await call_next(request)
        response.headers["X-Correlation-ID"] = correlation_id
        return response
    finally:
        correlation_id_ctx.reset(token)


# API v1 Router
api_v1_router = APIRouter(prefix=settings.api_v1_prefix)
api_v1_router.include_router(auth.router)
api_v1_router.include_router(people.router)
api_v1_router.include_router(audit.router)
api_v1_router.include_router(incidents.router)
api_v1_router.include_router(code_fix.router)
api_v1_router.include_router(ai_feedback.router)
api_v1_router.include_router(sdlc.router)
api_v1_router.include_router(products.router)
api_v1_router.include_router(catalog.router)
api_v1_router.include_router(knowledge_docs.router)
api_v1_router.include_router(kb_backfill.router)
api_v1_router.include_router(agents.router)
api_v1_router.include_router(ai_models.router)
api_v1_router.include_router(ask.router)
api_v1_router.include_router(reports.router)
api_v1_router.include_router(retention.router)
api_v1_router.include_router(app_settings.router)
api_v1_router.include_router(killswitch.router)
api_v1_router.include_router(approvals.router)
api_v1_router.include_router(act.router)
api_v1_router.include_router(fix_records.router)
api_v1_router.include_router(fault_suggestions.router)
api_v1_router.include_router(detection.router)
api_v1_router.include_router(health.router)
api_v1_router.include_router(maps.router)
api_v1_router.include_router(network.router)
api_v1_router.include_router(platform.router)
api_v1_router.include_router(notifications.router)
api_v1_router.include_router(notification_email.router)
api_v1_router.include_router(oversight.router)
api_v1_router.include_router(security.router)
api_v1_router.include_router(inbox.router)
api_v1_router.include_router(search.router)

app.include_router(api_v1_router)
app.include_router(wellknown.router)


@app.get("/health", tags=["health"])
async def health_check() -> dict[str, str]:
    """Service liveness and health probe."""
    return {
        "status": "healthy",
        "service": settings.app_name,
        "environment": settings.app_env,
    }
