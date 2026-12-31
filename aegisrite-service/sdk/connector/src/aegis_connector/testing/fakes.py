"""A reference connector, small enough to read in one sitting and to copy as a starting point.

``StaticLogConnector`` serves log lines that are written into its own configuration, so it needs no network.
The SDK's own tests use it, and it shows the shape every connector has: a manifest, ``configure``, a
``test`` built from steps, a ``poll`` that returns events with deterministic ids and a cursor, and ``aclose``.

Its cursor is a position in the list. A real source has to do better: Loki, for instance, uses a
timestamp *plus* the ids already seen at that timestamp, because several lines can share one.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from aegis_connector.base import Connector
from aegis_connector.errors import ConfigError
from aegis_connector.events import EventFactory, InstanceIdentity
from aegis_connector.manifest import Manifest
from aegis_connector.results import (
    ConnectionTestReport,
    HealthReport,
    HealthState,
    PollResult,
    Step,
    run_steps,
)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_MANIFEST = Manifest.model_validate(
    {
        "id": "static-log",
        "version": "0.1.0",
        "publisher": "aegis",
        "description": "Reference connector: serves the log lines written in its own configuration.",
        "capabilities": ["logs"],
        "configSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["lines"],
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["ts_ns", "message"],
                        "properties": {
                            "ts_ns": {"type": "integer", "minimum": 0},
                            "message": {"type": "string"},
                            "level": {"type": "string"},
                        },
                    },
                },
                "batchLimit": {"type": "integer", "minimum": 1, "default": 100},
            },
        },
        "secrets": [
            {"name": "token", "description": "Unused; shows how a slot is declared", "required": False}
        ],
    }
)


class StaticLogConnector(Connector):
    def __init__(self) -> None:
        self._factory: EventFactory | None = None
        self._lines: list[Mapping[str, Any]] = []
        self._batch_limit = 100
        self.close_calls = 0

    @classmethod
    def describe(cls) -> Manifest:
        return _MANIFEST

    async def configure(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, str],
        identity: InstanceIdentity,
    ) -> None:
        self._factory = EventFactory(identity)
        self._lines = sorted(config["lines"], key=lambda line: int(line["ts_ns"]))
        self._batch_limit = int(config.get("batchLimit", 100))

    def _require_configured(self) -> EventFactory:
        if self._factory is None:
            raise ConfigError("the connector has not been configured", hint="call configure() first")
        return self._factory

    async def _configured(self) -> str:
        self._require_configured()
        return "configuration accepted"

    async def _readable(self) -> str:
        return f"{len(self._lines)} line(s) available"

    async def test(self) -> ConnectionTestReport:
        return await run_steps(
            [
                Step("configuration is loaded", self._configured, hint="call configure() first"),
                Step("lines can be read", self._readable),
            ]
        )

    async def health(self) -> HealthReport:
        return HealthReport(state=HealthState.HEALTHY if self._factory else HealthState.DOWN)

    async def poll(self, cursor: str | None) -> PollResult:
        factory = self._require_configured()
        start = int(cursor) if cursor is not None else 0
        batch = self._lines[start : start + self._batch_limit]
        events = [
            factory.log(
                time=_EPOCH + timedelta(microseconds=int(line["ts_ns"]) // 1000),
                key=f"{line['ts_ns']}|{line['message']}",
                message=str(line["message"]),
                level=line.get("level"),
            )
            for line in batch
        ]
        next_position = start + len(batch)
        return PollResult(
            events=events,
            next_cursor=str(next_position) if batch else None,
            has_more=next_position < len(self._lines),
        )

    async def aclose(self) -> None:
        self.close_calls += 1
