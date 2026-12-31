"""Log lines are JSON with their context, so a log store can search them."""

from __future__ import annotations

import json
import logging

from aegis_sdlc.core.logs import JsonFormatter, TextFormatter, log_context


def _record(message: str, **context: object) -> logging.LogRecord:
    record = logging.LogRecord("aegis_sdlc.graph.runner", logging.WARNING, __file__, 1, message, None, None)
    record.context = context
    return record


def test_a_json_line_holds_the_message_the_context_and_the_bound_fields() -> None:
    with log_context(work_item_id="w-1", stage_run_id="r-1"):
        line = JsonFormatter().format(_record("graph paused", why="no model"))
    doc = json.loads(line)
    assert (doc["message"], doc["level"], doc["logger"]) == (
        "graph paused",
        "WARNING",
        "aegis_sdlc.graph.runner",
    )
    assert (doc["why"], doc["work_item_id"], doc["stage_run_id"]) == ("no model", "w-1", "r-1")


def test_bound_fields_end_with_their_block() -> None:
    with log_context(request_id="abc"):
        pass
    assert "request_id" not in json.loads(JsonFormatter().format(_record("x")))


def test_the_text_format_keeps_the_context_too() -> None:
    line = TextFormatter().format(_record("signal kept", signal="ci"))
    assert "signal kept" in line and "signal=ci" in line
