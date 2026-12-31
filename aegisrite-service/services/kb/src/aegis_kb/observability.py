"""Tracing context, structured logging and Prometheus metrics (TRD P10: observable by default)."""

from __future__ import annotations

import contextvars
import json
import logging
import re
import secrets
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

# ------------------------------------------------------------------------------- trace context

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_trace_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)


def new_trace_id() -> str:
    return secrets.token_hex(16)


def parse_traceparent(header: str | None) -> str | None:
    """Trace id from a W3C `traceparent` header, or None when absent/malformed/all-zero."""
    if not header:
        return None
    m = _TRACEPARENT.match(header.strip().lower())
    if not m or set(m.group(1)) == {"0"}:
        return None
    return m.group(1)


def make_traceparent(trace_id: str) -> str:
    return f"00-{trace_id}-{secrets.token_hex(8)}-01"


def current_trace_id() -> str | None:
    return _trace_id.get()


@contextmanager
def trace_context(trace_id: str | None = None) -> Iterator[str]:
    tid = trace_id or new_trace_id()
    token = _trace_id.set(tid)
    try:
        yield tid
    finally:
        _trace_id.reset(token)


def outbound_headers() -> dict[str, str]:
    """Headers to propagate the current trace to the model servers and other services."""
    tid = current_trace_id()
    return {"traceparent": make_traceparent(tid)} if tid else {}


# ------------------------------------------------------------------------------- logging


class JsonFormatter(logging.Formatter):
    _SKIP = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if (tid := current_trace_id()) is not None:
            payload["trace_id"] = tid
        for k, v in record.__dict__.items():
            if k not in self._SKIP:
                payload[k] = v
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO", *, json_logs: bool = True) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        JsonFormatter() if json_logs else logging.Formatter("%(levelname)s %(name)s %(message)s")
    )
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


# ------------------------------------------------------------------------------- metrics

REGISTRY = CollectorRegistry()

INGEST_DOCS = Counter(
    "aegis_kb_ingest_documents_total", "Documents processed by outcome", ["outcome"], registry=REGISTRY
)
INGEST_CHUNKS = Counter("aegis_kb_ingest_chunks_total", "Chunks indexed", registry=REGISTRY)
INGEST_SECONDS = Histogram(
    "aegis_kb_ingest_document_seconds",
    "Time to ingest one document",
    buckets=(0.05, 0.25, 1, 5, 15, 60, 300),
    registry=REGISTRY,
)
REDACTIONS = Counter("aegis_kb_redactions_total", "Values redacted by kind", ["kind"], registry=REGISTRY)
SYNC_RUNS = Counter("aegis_kb_sync_runs_total", "Sync runs by final status", ["status"], registry=REGISTRY)
SEARCHES = Counter("aegis_kb_searches_total", "Searches by result", ["result"], registry=REGISTRY)
SEARCH_SECONDS = Histogram(
    "aegis_kb_search_seconds",
    "End-to-end search latency",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 10),
    registry=REGISTRY,
)
SEARCH_STAGE_SECONDS = Histogram(
    "aegis_kb_search_stage_seconds",
    "Search latency by stage",
    ["stage"],
    buckets=(0.01, 0.05, 0.15, 0.5, 2),
    registry=REGISTRY,
)
DEGRADED = Counter("aegis_kb_degraded_total", "Degraded-mode events", ["what"], registry=REGISTRY)
QUEUE_DEPTH = Gauge(
    "aegis_kb_sync_queue_depth", "Queued sync runs (sampled by the worker)", registry=REGISTRY
)
