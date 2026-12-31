"""Shared test doubles and builders."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from aegis_connector import (
    ConnectorInstance,
    InstanceIdentity,
    PollResult,
    SignalEvent,
    SinkError,
)
from aegis_connector.instance import parse_instance
from aegis_connector.testing import StaticLogConnector

IDENTITY = InstanceIdentity(id="demo-local", product="demo", environment="LOCAL_STACK")


def lines(count: int, *, start: int = 1) -> list[dict[str, Any]]:
    """``count`` log lines with increasing nanosecond timestamps."""
    return [
        {"ts_ns": 1_760_000_000_000_000_000 + (start + index) * 1_000_000, "message": f"line {start + index}"}
        for index in range(count)
    ]


def instance_document(
    *,
    config: Mapping[str, Any] | None = None,
    secrets: Mapping[str, str] | None = None,
    schedule: Mapping[str, Any] | None = None,
    type_: str = "static-log",
    instance_id: str = "demo-local",
    product: str = "demo",
    environment: str = "LOCAL_STACK",
) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "type": type_,
        "config": dict(config) if config is not None else {"lines": lines(3)},
    }
    if secrets:
        spec["secrets"] = dict(secrets)
    if schedule:
        spec["schedule"] = dict(schedule)
    return {
        "apiVersion": "aegis/v1",
        "kind": "ConnectorInstance",
        "metadata": {"id": instance_id, "product": product, "environment": environment},
        "spec": spec,
    }


def make_instance(**kwargs: Any) -> ConnectorInstance:
    return parse_instance(instance_document(**kwargs))


class RecordingSink:
    """Records every publish, and can be told to fail the next ones."""

    def __init__(self, log: list[str] | None = None, *, fail_times: int = 0) -> None:
        self.batches: list[list[SignalEvent]] = []
        self.closed = 0
        self.fail_times = fail_times
        self._log = log if log is not None else []

    async def publish(self, events: Sequence[SignalEvent]) -> None:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise SinkError("the broker is down")
        self._log.append("publish")
        self.batches.append(list(events))

    async def aclose(self) -> None:
        self.closed += 1

    @property
    def events(self) -> list[SignalEvent]:
        return [event for batch in self.batches for event in batch]


class RecordingCursors:
    """An in-memory cursor store that logs when it saves, to prove the order of operations."""

    def __init__(self, log: list[str] | None = None) -> None:
        self.values: dict[str, str] = {}
        self._log = log if log is not None else []

    async def load(self, instance_id: str) -> str | None:
        return self.values.get(instance_id)

    async def save(self, instance_id: str, cursor: str) -> None:
        self._log.append("save")
        self.values[instance_id] = cursor


Step = PollResult | Exception | Callable[[], PollResult]


class ScriptedConnector(StaticLogConnector):
    """A StaticLogConnector whose ``poll`` plays a script: results to return, or errors to raise.

    When the script runs out it calls ``on_exhausted`` (typically ``stop.set``) and returns nothing.
    """

    def __init__(self, script: Sequence[Step], on_exhausted: Callable[[], None] | None = None) -> None:
        super().__init__()
        self._script = list(script)
        self._on_exhausted = on_exhausted
        self.cursors_seen: list[str | None] = []

    async def poll(self, cursor: str | None) -> PollResult:
        self.cursors_seen.append(cursor)
        if not self._script:
            if self._on_exhausted:
                self._on_exhausted()
            return PollResult(events=[])
        step = self._script.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return step()
        return step


class WaitRecorder:
    """Replaces ``ConnectorRunner._wait`` so tests run instantly and can see every delay requested."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, stop: asyncio.Event, seconds: float) -> None:
        self.delays.append(seconds)
        await asyncio.sleep(0)
