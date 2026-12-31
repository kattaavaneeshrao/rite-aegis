import json
import logging
import sys
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

from app.core.config import settings
from app.core.redaction import redact_sensitive_data

# Context variable for request / correlation tracing
correlation_id_ctx: ContextVar[str] = ContextVar("correlation_id", default="system")

# Attributes every LogRecord has; anything else on a record came from `extra=`.
# uvicorn's `color_message` only repeats the message with terminal colour codes.
_STANDARD_RECORD_ATTRS = frozenset(
    vars(logging.LogRecord("", logging.INFO, "", 0, "", None, None))
) | {"message", "asctime", "color_message"}


def get_correlation_id() -> str:
    return correlation_id_ctx.get()


def set_correlation_id(correlation_id: str) -> None:
    correlation_id_ctx.set(correlation_id)


class JSONFormatter(logging.Formatter):
    """Formats log records into sanitized, structured JSON lines."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": getattr(record, "correlation_id", get_correlation_id()),
        }

        # The trace id ties this line to the request or workflow step that wrote it (TRD 18.1).
        span_context = trace.get_current_span().get_span_context()
        if span_context.is_valid:
            log_entry["trace_id"] = format(span_context.trace_id, "032x")

        # Include exception information if available
        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)

        # Context passed with `extra=` lands as attributes on the record.
        extra = {
            key: value
            for key, value in vars(record).items()
            if key not in _STANDARD_RECORD_ATTRS and key != "correlation_id"
        }
        if extra:
            log_entry["extra"] = extra

        # Redact the whole entry; values that aren't JSON types are logged as text.
        sanitized = redact_sensitive_data(log_entry)
        return json.dumps(sanitized, default=str)


def setup_logging() -> None:
    """Initialize structured application logging."""
    log_level = getattr(logging, settings.log_level.upper(), logging.INFO)
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Clear existing handlers
    root_logger.handlers.clear()

    handler = logging.StreamHandler(sys.stdout)
    if settings.log_format == "json":
        handler.setFormatter(JSONFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
        )

    root_logger.addHandler(handler)

    # Silence overly verbose third-party loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("aiokafka").setLevel(logging.WARNING)
    # httpx logs every request's full address at INFO, and a Teams webhook's address is a secret.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def warn_if_database_unencrypted() -> None:
    """At startup, say plainly when PostgreSQL is reached over the network without TLS. In
    production the app refuses to start instead (core/config.py)."""
    problem = settings.database_tls_problem
    if problem is not None:
        logging.getLogger("app.startup").warning("%s", problem)
