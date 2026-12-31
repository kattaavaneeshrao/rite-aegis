"""Ingest: raw signals in, normalised signals or dead letters out (story 03, detection plan 5).

For each message on `signals.raw.<product>` it:
1. parses it as a signal envelope;
2. refuses it unless it was redacted at the connector (decision G3);
3. refuses a product or environment that isn't a listed signal source;
4. drops an id it has already seen recently (the connector re-reads an overlap window);
5. applies the product's signal mapping (decision G4).

A refusal becomes a dead letter with the reason; it never stops the stream. This module does no
I/O, so the Kafka loop in `app.signals.service` stays thin and this stays testable.
"""

import json
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from aegis_connector.events import SignalEvent
from pydantic import ValidationError

from app.schemas.signals import DeadLetter
from app.signals.mapping import SignalMapping

MAX_REASON_CHARS = 500


@dataclass(frozen=True, slots=True)
class Normalised:
    event: SignalEvent


@dataclass(frozen=True, slots=True)
class Rejected:
    # A short, bounded reason for metrics: not_json, not_envelope, not_redacted, unknown_source,
    # no_mapping. The dead letter carries the full reason.
    code: str
    dead_letter: DeadLetter


@dataclass(frozen=True, slots=True)
class Duplicate:
    event_id: str


Outcome = Normalised | Rejected | Duplicate


class SeenIds:
    """Signal ids seen in the last `ttl_seconds`, oldest first, so pruning is cheap."""

    def __init__(self, ttl_seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._seen: OrderedDict[str, float] = OrderedDict()

    def check_and_add(self, event_id: str) -> bool:
        """True if the id was already seen within the window; records it either way."""
        now = self._clock()
        while self._seen:
            oldest, at = next(iter(self._seen.items()))
            if now - at < self._ttl:
                break
            del self._seen[oldest]
        seen = event_id in self._seen
        self._seen[event_id] = now
        self._seen.move_to_end(event_id)
        return seen

    def __len__(self) -> int:
        return len(self._seen)


class Ingest:
    def __init__(
        self,
        mappings: Mapping[str, SignalMapping],
        sources: set[tuple[str, str]],
        seen: SeenIds,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._mappings = mappings
        self._sources = sources
        self._seen = seen
        self._now = now

    def set_sources(self, sources: set[tuple[str, str]]) -> None:
        """The product environments read now: a map saved with a new Loki adds one (M-04)."""
        self._sources = sources

    def process(self, raw: bytes | None, *, topic: str, partition: int, offset: int) -> Outcome:
        def reject(code: str, reason: str, event: object) -> Rejected:
            return Rejected(
                code,
                DeadLetter(
                    stage="ingest",
                    reason=reason[:MAX_REASON_CHARS],
                    source_topic=topic,
                    partition=partition,
                    offset=offset,
                    event=event,  # type: ignore[arg-type]
                    at=self._now(),
                ),
            )

        text = raw.decode("utf-8", errors="replace") if raw is not None else ""
        try:
            document = json.loads(text)
        except ValueError:
            return reject("not_json", "not JSON", text[:2000])
        try:
            event = SignalEvent.model_validate(document)
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first["loc"]) or "event"
            reason = f"not a signal envelope: {where}: {first['msg']}"
            return reject("not_envelope", reason, document)
        if not event.redaction_version:
            reason = "not redacted at the connector (no redaction_version)"
            return reject("not_redacted", reason, document)
        if (event.product, event.environment) not in self._sources:
            return reject(
                "unknown_source",
                f"{event.product}/{event.environment} is not a listed signal source",
                document,
            )
        mapping = self._mappings.get(event.product)
        if mapping is None:
            return reject("no_mapping", f"{event.product} has no signal mapping", document)
        if self._seen.check_and_add(event.id):
            return Duplicate(event.id)
        return Normalised(mapping.apply(event))
