from __future__ import annotations

import json
import logging

from aegis_kb.audit import AuditEvent, Event, LogAuditSink, MemoryAuditSink
from aegis_kb.observability import (
    JsonFormatter,
    current_trace_id,
    make_traceparent,
    new_trace_id,
    outbound_headers,
    parse_traceparent,
    trace_context,
)


def test_traceparent_parsing() -> None:
    tid = "0af7651916cd43dd8448eb211c80319c"
    assert parse_traceparent(f"00-{tid}-b7ad6b7169203331-01") == tid
    assert parse_traceparent(f"00-{tid.upper()}-b7ad6b7169203331-01") == tid  # case-insensitive
    for bad in (
        None,
        "",
        "garbage",
        f"01-{tid}-b7ad6b7169203331-01",
        f"00-{'0' * 32}-b7ad6b7169203331-01",
        f"00-{tid}-short-01",
    ):
        assert parse_traceparent(bad) is None
    assert parse_traceparent(make_traceparent(tid)) == tid and len(new_trace_id()) == 32


def test_trace_context_scopes_and_propagates() -> None:
    assert current_trace_id() is None and outbound_headers() == {}
    with trace_context("ab" * 16) as tid:
        assert current_trace_id() == tid == "ab" * 16
        assert parse_traceparent(outbound_headers()["traceparent"]) == tid
        with trace_context():
            assert current_trace_id() != tid  # nested contexts get their own trace
        assert current_trace_id() == tid
    assert current_trace_id() is None


def test_json_logs_carry_trace_and_extra_fields() -> None:
    record = logging.LogRecord("aegis_kb.test", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    record.document = "a.md"
    with trace_context("cd" * 16):
        line = json.loads(JsonFormatter().format(record))
    assert (
        line["msg"] == "hello world"
        and line["level"] == "INFO"
        and line["trace_id"] == "cd" * 16
        and line["document"] == "a.md"
    )
    assert line["ts"].endswith("Z")
    try:
        raise ValueError("x")
    except ValueError:
        import sys

        rec2 = logging.LogRecord("n", logging.ERROR, __file__, 1, "bad", (), sys.exc_info())
    assert "ValueError" in json.loads(JsonFormatter().format(rec2))["exc"]


def test_audit_sinks(caplog: object) -> None:
    sink = MemoryAuditSink()
    sink.emit(Event(AuditEvent.DOCUMENT_INDEXED, None, "alice", "doc-1", {"chunks": 3}))
    assert sink.names() == ["KB_DOCUMENT_INDEXED"] and sink.events[0].detail == {"chunks": 3}
    LogAuditSink().emit(Event(AuditEvent.SOURCE_CREATED, None, "alice"))  # must not raise
