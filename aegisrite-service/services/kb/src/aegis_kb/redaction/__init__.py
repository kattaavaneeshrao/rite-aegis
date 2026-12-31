"""Redaction for the knowledge service, from Aegis's one shared library (decision G3).

The pattern library moved to `sdk/redaction` (package `aegis-redaction`) unchanged, so the
signals service and the LLM gateway use exactly the same rules. This module keeps kb's imports
working: `from aegis_kb.redaction import Redactor`, `... import validators`.
"""

from aegis_redaction import REDACTION_LABEL, RedactionResult, Redactor, Severity, sanitize, validators

__all__ = ["REDACTION_LABEL", "RedactionResult", "Redactor", "Severity", "sanitize", "validators"]
