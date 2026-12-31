"""The signal event envelope (TRD 8.1, "Event envelope (CloudEvents 1.0 based)").

A connector turns whatever its source gives it into ``SignalEvent`` objects and publishes them raw to
``signals.raw.<product>``. ``aegis-ingest`` normalises and redacts them afterwards.

Event ids are ULIDs, as the TRD asks, but *deterministic*: the same source record always produces the same
id. That makes re-reads harmless, because a consumer can drop an id it has already seen. A connector that
re-reads an overlap window to catch late-arriving records relies on this.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ULID_PATTERN = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$"
_TRACEPARENT_PATTERN = r"^[0-9a-f]{2}-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$"
_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
_TOPIC_PRODUCT = re.compile(r"^[a-z0-9][a-z0-9_-]*$")

SCHEMA_VERSION = "1"


def _unix_ms(moment: datetime) -> int:
    """Whole milliseconds since the Unix epoch, computed in integers so there is no float rounding."""
    delta = moment.astimezone(UTC) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000


def deterministic_ulid(moment: datetime, key: str) -> str:
    """A valid ULID whose time part is ``moment`` and whose random part is derived from ``key``.

    The same ``(moment, key)`` always gives the same id; ids sort by time like any ULID.
    """
    if moment.tzinfo is None:
        raise ValueError("moment must be timezone-aware")
    millis = _unix_ms(moment)
    if not 0 <= millis < 2**48:
        raise ValueError("moment is outside the range a ULID can hold")
    randomness = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:10], "big")  # 80 bits
    value = (millis << 80) | randomness
    chars = ["0"] * 26
    for position in range(26):
        chars[25 - position] = _CROCKFORD[(value >> (5 * position)) & 31]
    return "".join(chars)


class EventType(StrEnum):
    """What kind of signal this is; used for routing."""

    LOG = "aegis.signal.log"
    METRIC = "aegis.signal.metric"
    STATE = "aegis.signal.state"
    PROBE = "aegis.signal.probe"
    HEARTBEAT = "aegis.signal.heartbeat"


class SignalEvent(BaseModel):
    """One signal, in the TRD's envelope. Immutable: use ``model_copy(update=...)`` to change one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    specversion: str = Field(default="1.0", pattern=r"^1\.0$")
    id: str = Field(pattern=_ULID_PATTERN, description="ULID; the dedupe key")
    type: EventType
    source: str = Field(
        pattern=r"^connector/[A-Za-z0-9][A-Za-z0-9._-]*$", description="connector/<instance id>"
    )
    time: AwareDatetime = Field(description="When it happened at the source, UTC")
    product: str = Field(min_length=1)
    environment: str = Field(min_length=1)
    component_instance_id: str | None = None
    entity_id: str | None = None
    level: str | None = None
    request_id: str | None = None
    data: dict[str, JsonValue]
    redaction_version: str | None = Field(default=None, description="Set once the event has been redacted")
    schema_version: str = SCHEMA_VERSION
    traceparent: str | None = Field(default=None, pattern=_TRACEPARENT_PATTERN)

    @property
    def partition_key(self) -> str:
        """Kafka key for ``signals.raw.<product>``: ``environment:component`` (TRD 8.1)."""
        return f"{self.environment}:{self.component_instance_id or '-'}"

    def to_json(self) -> str:
        """Compact JSON, without unset optional fields."""
        return self.model_dump_json(exclude_none=True)


def raw_topic(product: str) -> str:
    """The raw-signal topic for a product: ``signals.raw.<product>``, lower-cased (TRD 8.1)."""
    name = product.lower()
    if not _TOPIC_PRODUCT.match(name):
        raise ValueError(f"product {product!r} cannot be used in a topic name (use letters, digits, - and _)")
    return f"signals.raw.{name}"


@dataclass(frozen=True, slots=True)
class InstanceIdentity:
    """Who a connector instance is, and which product and environment it speaks for."""

    id: str
    product: str
    environment: str
    component_instance_id: str | None = None

    @property
    def source(self) -> str:
        return f"connector/{self.id}"


class EventFactory:
    """Builds events for one instance, so every event carries the right identity and a stable id.

    ``key`` must identify the source record: the same record must always give the same key, and two
    different records must never share one. A log line from Loki, for example, uses its stream, its
    nanosecond timestamp and its text.
    """

    def __init__(self, identity: InstanceIdentity) -> None:
        self._identity = identity

    @property
    def identity(self) -> InstanceIdentity:
        return self._identity

    def make(
        self,
        *,
        event_type: EventType,
        time: datetime,
        key: str,
        data: Mapping[str, JsonValue],
        level: str | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        traceparent: str | None = None,
    ) -> SignalEvent:
        identity = self._identity
        return SignalEvent(
            id=deterministic_ulid(time, f"{identity.id}|{event_type.value}|{key}"),
            type=event_type,
            source=identity.source,
            time=time,
            product=identity.product,
            environment=identity.environment,
            component_instance_id=identity.component_instance_id,
            entity_id=entity_id,
            level=level,
            request_id=request_id,
            data=dict(data),
            traceparent=traceparent,
        )

    def log(
        self,
        *,
        time: datetime,
        key: str,
        message: str,
        level: str | None = None,
        labels: Mapping[str, str] | None = None,
        entity_id: str | None = None,
        request_id: str | None = None,
        traceparent: str | None = None,
    ) -> SignalEvent:
        """A log line. ``labels`` are the source's own tags for it (for Loki, the stream labels)."""
        data: dict[str, JsonValue] = {"message": message}
        if labels:
            data["labels"] = dict(labels)
        return self.make(
            event_type=EventType.LOG,
            time=time,
            key=key,
            data=data,
            level=level,
            entity_id=entity_id,
            request_id=request_id,
            traceparent=traceparent,
        )
