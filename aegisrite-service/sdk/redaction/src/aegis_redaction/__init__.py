"""Aegis's one redaction library (decision G3).

Used by the knowledge service before anything is chunked or embedded, by the signals service
before a log line reaches Kafka, and by the LLM gateway before anything reaches a model. The
rules moved here from aegis-kb unchanged, so a redaction version stamped before the move still
means the same thing.

    from aegis_redaction import Redactor

    Redactor().redact_text("password=hunter2")   # "password=[REDACTED:SECRET]"
"""

from aegis_redaction import validators
from aegis_redaction.patterns import Severity
from aegis_redaction.redactor import (
    CONFIDENTIAL,
    INTERNAL,
    REDACTION_LABEL,
    RedactionResult,
    Redactor,
    sanitize,
)

__all__ = [
    "CONFIDENTIAL",
    "INTERNAL",
    "REDACTION_LABEL",
    "RedactionResult",
    "Redactor",
    "Severity",
    "sanitize",
    "validators",
]
