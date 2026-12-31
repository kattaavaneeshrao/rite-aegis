"""Lines are redacted at the connector, before Kafka (story 02, decision G3)."""

from datetime import UTC, datetime

from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent
from aegis_connector.redaction import Redactor as RedactorProtocol

from app.signals.redaction import SignalRedactor

FACTORY = EventFactory(InstanceIdentity("ritesync-dev-loki", "RITESYNC", "DEV"))
T0 = datetime(2026, 10, 14, 8, 24, 46, tzinfo=UTC)
# The observability sample app's start-up canaries (docker/observability/sample-app/app.py).
# Joined here, so this file holds no line that looks like a real credential.
MASKED = (
    "hunter2-canary",
    "abcdef0123456789" + "canary",
    "p4ssw0rd-canary",
    "jane.doe@example.com",
)
CANARIES = (
    f"config dump password={MASKED[0]} token={MASKED[1]} "
    f"url=postgres://svc:{MASKED[2]}@db.internal/app contact={MASKED[3]}"
)


def event(message: str, labels: dict[str, str] | None = None) -> SignalEvent:
    return FACTORY.log(time=T0, key=message, message=message, labels=labels or {"job": "rite-sync"})


def test_it_implements_the_connector_sdk_hook() -> None:
    redactor: RedactorProtocol = SignalRedactor()
    assert redactor.version.startswith("r1-")


def test_no_canary_survives_in_the_line() -> None:
    clean = SignalRedactor().redact(event(CANARIES))
    text = str(clean.data["message"])
    for secret in MASKED:
        assert secret not in text


def test_label_values_are_redacted_too() -> None:
    clean = SignalRedactor().redact(
        event("login failed", {"job": "rite-sync", "userId": "jane.doe@example.com"})
    )
    labels = clean.data["labels"]
    assert isinstance(labels, dict)
    assert labels["job"] == "rite-sync"
    assert "jane.doe@example.com" not in str(labels["userId"])


def test_a_clean_event_is_returned_unchanged() -> None:
    original = event("loaded 812 rows into table INV_SUPPLY in 342 ms")
    assert SignalRedactor().redact(original) is original


def test_identity_and_ids_are_kept() -> None:
    original = event(CANARIES)
    clean = SignalRedactor().redact(original)
    assert (clean.id, clean.time, clean.source, clean.product) == (
        original.id,
        original.time,
        original.source,
        original.product,
    )
