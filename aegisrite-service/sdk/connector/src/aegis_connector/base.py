"""The connector interface (TRD 9.6, "Connector SDK").

A connector is a small adapter that reads one kind of source (Loki, a SQL database, an SFTP host...) and
turns what it finds into ``SignalEvent`` objects. It is configured per product and environment, so the same
code serves every product: onboarding a product means writing an instance file, not new code.

Write a connector by subclassing ``Connector``:

* ``describe`` is a class method so the manifest can be read without constructing or configuring anything.
* ``configure`` receives settings that already passed the manifest's JSON Schema (defaults filled in) and
  the secrets already resolved. Keep it cheap and offline: connect lazily, not here.
* ``test`` must never raise; it reports every step so a failure says exactly what to fix.
* ``poll`` must be safe to call again with the same cursor, and must derive each event's id from the source
  record (see ``EventFactory``) so that a repeated read yields the same ids.

All I/O methods are async. A blocking client library can be wrapped with ``asyncio.to_thread``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from typing import Any

from pydantic import JsonValue

from aegis_connector.errors import NotSupportedError
from aegis_connector.events import InstanceIdentity, SignalEvent
from aegis_connector.manifest import Manifest
from aegis_connector.results import CheckResult, ConnectionTestReport, HealthReport, PollResult


class Connector(ABC):
    @classmethod
    @abstractmethod
    def describe(cls) -> Manifest:
        """The manifest: identity, capabilities, config schema, secret slots, checks, egress, resources."""

    @abstractmethod
    async def configure(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, str],
        identity: InstanceIdentity,
    ) -> None:
        """Accept validated settings and resolved secrets. Raise ``ConfigError`` if they cannot work."""

    @abstractmethod
    async def test(self) -> ConnectionTestReport:
        """Step-by-step connection check with readable errors. Never raises. Build it with ``run_steps``."""

    @abstractmethod
    async def health(self) -> HealthReport:
        """The connector's own health, shown on the Sources screen."""

    async def poll(self, cursor: str | None) -> PollResult:
        """Read what is new since ``cursor`` (``None`` on the first run); return it with the next cursor."""
        raise NotSupportedError(f"{self.describe().id} does not support poll")

    def stream(self) -> AsyncIterator[SignalEvent]:
        """Push-style alternative to ``poll`` for sources that can stream. Optional."""
        raise NotSupportedError(f"{self.describe().id} does not support stream")

    async def run_check(self, check_id: str, params: Mapping[str, Any]) -> CheckResult:
        """Run one of the manifest's named checks. Needed when the manifest declares checks."""
        raise NotSupportedError(f"{self.describe().id} does not support run_check")

    async def read_state(self, query_id: str) -> dict[str, JsonValue]:
        """A read-only snapshot of the source's state (for example control-table rows). Optional."""
        raise NotSupportedError(f"{self.describe().id} does not support read_state")

    async def aclose(self) -> None:
        """Release clients and connections. Must be safe to call more than once."""
        return None
