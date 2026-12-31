"""The redaction hook.

The TRD has ``aegis-ingest`` redact signals, but a connector reading a product's own Loki receives lines
that never passed through Aegis's Alloy pipeline. A ``Redactor`` given to the runner cleans every event
*before* it is published, and the runner stamps ``redaction_version`` so downstream knows it was done.

The SDK ships no redaction patterns on purpose: there is one authoritative pattern library, `aegis-redaction`
(sdk/redaction, decision G3), shared with the knowledge service and the LLM gateway. The backend's signals
service adapts it to this protocol (`app.signals.redaction.SignalRedactor`).
"""

from __future__ import annotations

from typing import Protocol

from aegis_connector.events import SignalEvent


class Redactor(Protocol):
    @property
    def version(self) -> str:
        """Bump when the meaning of a rule changes (TRD 8.1 step 4 stamps this on every event)."""

    def redact(self, event: SignalEvent) -> SignalEvent:
        """Return the event with sensitive values masked. Do not mutate the original."""
