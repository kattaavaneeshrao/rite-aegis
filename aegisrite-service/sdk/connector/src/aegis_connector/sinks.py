"""Where a connector's events go.

The production sink publishes to Kafka ``signals.raw.<product>`` and is added with the Kafka work. The sinks
here are for development and tests: a connector can be built and exercised without a broker.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

from aegis_connector.events import SignalEvent


class Sink(Protocol):
    async def publish(self, events: Sequence[SignalEvent]) -> None:
        """Deliver the events or raise ``SinkError``. Delivery is at-least-once."""

    async def aclose(self) -> None: ...


class MemorySink:
    """Keeps events in a list."""

    def __init__(self) -> None:
        self.events: list[SignalEvent] = []

    async def publish(self, events: Sequence[SignalEvent]) -> None:
        self.events.extend(events)

    async def aclose(self) -> None:
        return None


class StdoutSink:
    """One JSON object per line on standard output."""

    async def publish(self, events: Sequence[SignalEvent]) -> None:
        for event in events:
            sys.stdout.write(event.to_json() + "\n")
        sys.stdout.flush()

    async def aclose(self) -> None:
        return None


class JsonlSink:
    """Appends one JSON object per line to a file."""

    def __init__(self, path: Path) -> None:
        self._path = path

    async def publish(self, events: Sequence[SignalEvent]) -> None:
        await asyncio.to_thread(self._append, [event.to_json() for event in events])

    def _append(self, lines: list[str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            handle.writelines(line + "\n" for line in lines)

    async def aclose(self) -> None:
        return None
