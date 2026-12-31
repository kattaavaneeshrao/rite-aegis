"""Tracing for the API and the worker (TRD P10, 18.1).

Every process sets up the same tracer provider, so requests, workflow activities, database
statements and decision-gate calls share one trace id, which also appears on every log line.
Spans are exported over OTLP only when OTEL_EXPORTER_OTLP_ENDPOINT is set.
"""

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from app.core.config import settings
from app.core.database import engine

_configured = False


def setup_tracing(component: str) -> None:
    """Configure tracing for this process once. `component` is "api" or "worker"."""
    global _configured
    if _configured:
        return

    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": f"{settings.otel_service_name}-{component}",
                "deployment.environment": settings.app_env,
            }
        )
    )
    endpoint = settings.otel_exporter_otlp_endpoint.strip()
    if endpoint:
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces"))
        )
    trace.set_tracer_provider(provider)

    HTTPXClientInstrumentor().instrument()
    SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)
    _configured = True
