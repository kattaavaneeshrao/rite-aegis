"""Logging for the API, the Celery workers and the CLI: one JSON object per line on stderr.

Every module logs with `logger.info("what happened", extra={"context": {...}})`. The formatter here puts the message,
the level, the logger, the `context` fields and whatever is bound for the current request or task (`log_context`: the
work item, the stage run, the request id) into one JSON object, so a log store can search and join on them. Without
this setup Python's default handler prints the message alone and the context is lost.
"""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Literal

_BOUND: ContextVar[dict[str, str]] = ContextVar("aegis_sdlc_log_context", default={})  # noqa: B039 read-only default
_MARK = "_aegis_sdlc_handler"


@contextmanager
def log_context(**fields: object) -> Iterator[None]:
    """Bind fields (`work_item_id`, `stage_run_id`, `request_id`, ...) to every log line in this block."""
    token = _BOUND.set({**_BOUND.get(), **{k: str(v) for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _BOUND.reset(token)


def bound() -> dict[str, str]:
    """The fields bound for the current request or task."""
    return dict(_BOUND.get())


class JsonFormatter(logging.Formatter):
    """A log record as one JSON object: time, level, logger, message, bound fields and the record's `context`."""

    def format(self, record: logging.LogRecord) -> str:
        doc: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **_BOUND.get(),
        }
        context = getattr(record, "context", None)
        if isinstance(context, dict):
            doc.update({str(k): v for k, v in context.items()})
        if record.exc_info:
            doc["exception"] = self.formatException(record.exc_info)
        return json.dumps(doc, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """For a person at a terminal: the message, then the bound fields and the context as key=value."""

    def format(self, record: logging.LogRecord) -> str:
        fields = {**_BOUND.get()}
        context = getattr(record, "context", None)
        if isinstance(context, dict):
            fields.update({str(k): str(v) for k, v in context.items()})
        extra = " ".join(f"{k}={v}" for k, v in fields.items())
        line = f"{record.levelname:<7} {record.name}: {record.getMessage()}"
        if extra:
            line = f"{line}  {extra}"
        if record.exc_info:
            line = f"{line}\n{self.formatException(record.exc_info)}"
        return line


def configure_logging(level: str = "INFO", fmt: Literal["json", "text"] = "json") -> None:
    """Send every log record to stderr in this format (once per process; a second call changes the level only)."""
    root = logging.getLogger()
    root.setLevel(level.upper())
    if any(getattr(h, _MARK, False) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    setattr(handler, _MARK, True)
    root.addHandler(handler)
