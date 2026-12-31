import json
import logging
import uuid
from typing import Any

from app.core.logging import JSONFormatter, correlation_id_ctx


def format_record(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    record = logging.getLogger("tests.logging").makeRecord(
        "tests.logging",
        logging.WARNING,
        __file__,
        1,
        "Application error: %s",
        ("boom",),
        None,
        extra=extra,
    )
    result: dict[str, Any] = json.loads(JSONFormatter().format(record))
    return result


def test_context_passed_with_extra_is_logged() -> None:
    incident_id = uuid.uuid4()
    entry = format_record(
        {"path": "/api/v1/incidents/events", "details": {"incident": incident_id}}
    )
    assert entry["message"] == "Application error: boom"
    assert entry["level"] == "WARNING"
    assert entry["extra"] == {
        "path": "/api/v1/incidents/events",
        "details": {"incident": str(incident_id)},
    }


def test_sensitive_context_is_redacted() -> None:
    entry = format_record({"details": {"password": "hunter2", "header": "Bearer abc"}})
    assert entry["extra"]["details"] == {
        "password": "[REDACTED]",
        "header": "Bearer [REDACTED]",
    }


def test_record_without_context_has_no_extra() -> None:
    assert "extra" not in format_record()


def test_correlation_id_comes_from_the_request_context() -> None:
    token = correlation_id_ctx.set("req-123")
    try:
        entry = format_record()
    finally:
        correlation_id_ctx.reset(token)
    assert entry["correlation_id"] == "req-123"
