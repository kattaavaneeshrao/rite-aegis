"""Redaction at the connector, before anything reaches Kafka (decision G3).

Lines read from a product's own Loki never passed through Aegis's Alloy redaction, so the
connector runner cleans every event with this adapter before publishing it. It plugs Aegis's one
redaction library (`aegis_redaction`) into the connector SDK's `Redactor` hook; the runner then
stamps `redaction_version`, and ingest refuses any event without it.
"""

from aegis_connector.events import SignalEvent
from aegis_redaction import Redactor


class SignalRedactor:
    """Masks secrets and personal data in an event's data: the line and the stream labels."""

    def __init__(self, redactor: Redactor | None = None) -> None:
        self._redactor = redactor or Redactor()

    @property
    def version(self) -> str:
        return self._redactor.version

    def redact(self, event: SignalEvent) -> SignalEvent:
        data = self._redactor.redact_json(event.data)
        if data == event.data:
            return event
        return event.model_copy(update={"data": data})
