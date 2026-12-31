"""The runner: runs one connector instance on a schedule and keeps the delivery guarantees.

For every poll it does, in this order:

1. load the cursor,
2. ask the connector for what is new,
3. check every event really belongs to this instance's product and environment (isolation, NFR-21),
4. redact (if a redactor was given) and publish to the sink,
5. **only then** save the new cursor.

A crash between 4 and 5 causes a repeat read, never a gap. The events carry deterministic ids, so a
consumer drops the repeats.

Failures are handled by class (see ``errors``): transient ones back off exponentially and retry, permanent
ones stop the instance and say why.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from aegis_connector.base import Connector
from aegis_connector.errors import (
    ConfigError,
    ConnectorError,
    ContractViolationError,
    PermanentError,
    RateLimitedError,
    TransientError,
)
from aegis_connector.events import SignalEvent
from aegis_connector.instance import ConnectorInstance, validate_config, with_defaults
from aegis_connector.manifest import resolve_egress
from aegis_connector.redaction import Redactor
from aegis_connector.results import ConnectionTestReport
from aegis_connector.secrets import SchemeSecretResolver, SecretResolver, resolve_secrets
from aegis_connector.sinks import Sink
from aegis_connector.state import CursorStore

log = logging.getLogger("aegis_connector.runner")


class RunnerState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    DEGRADED = "degraded"  # the last poll failed transiently; still retrying
    FAILED = "failed"  # a permanent error; a person has to act
    STOPPED = "stopped"


@dataclass
class RunnerStatus:
    """What the Sources screen shows for an instance."""

    state: RunnerState = RunnerState.STARTING
    polls: int = 0
    events_published: int = 0
    consecutive_failures: int = 0
    last_success_at: datetime | None = None
    last_error: str | None = None


@dataclass(frozen=True, slots=True)
class PollOutcome:
    events_published: int
    has_more: bool


def backoff_delay(attempt: int, *, base: float, cap: float, jitter: float, rng: random.Random) -> float:
    """Exponential delay for the ``attempt``-th consecutive failure (1 = first), never above ``cap``.

    Jitter only shortens the delay (by up to ``jitter``, a fraction), so a crowd of instances that failed
    together does not retry together.
    """
    exponent = min(max(attempt, 1) - 1, 30)
    delay = min(cap, base * 2.0**exponent)
    return delay * rng.uniform(1.0 - jitter, 1.0)


def _error_text(error: Exception) -> str:
    return error.message if isinstance(error, ConnectorError) else f"{type(error).__name__}: {error}"


class ConnectorRunner:
    def __init__(
        self,
        connector: Connector,
        instance: ConnectorInstance,
        *,
        sink: Sink,
        cursors: CursorStore,
        resolver: SecretResolver | None = None,
        redactor: Redactor | None = None,
        backoff_base: float = 1.0,
        rng: random.Random | None = None,
    ) -> None:
        self._connector = connector
        self._instance = instance
        self._sink = sink
        self._cursors = cursors
        self._resolver = resolver if resolver is not None else SchemeSecretResolver()
        self._redactor = redactor
        self._backoff_base = backoff_base
        self._rng = rng if rng is not None else random.Random()  # noqa: S311 - jitter, not security
        self._configured = False
        self._status = RunnerStatus()

    @property
    def status(self) -> RunnerStatus:
        return self._status

    async def setup(self) -> None:
        """Validate the instance against the connector's manifest, resolve secrets and configure it."""
        if self._configured:
            return
        manifest = self._connector.describe()
        spec = self._instance.spec
        if manifest.id != spec.type:
            raise ConfigError(
                f"the instance asks for type '{spec.type}' but this connector is '{manifest.id}'"
            )
        config = with_defaults(manifest, spec.config)
        validate_config(manifest, config)
        endpoints = resolve_egress(manifest, config)
        secrets = resolve_secrets(manifest, spec.secrets, self._resolver)
        await self._connector.configure(config, secrets, self._instance.identity)
        self._configured = True
        log.info(
            "instance %s configured; it will reach: %s",
            self._instance.metadata.id,
            ", ".join(str(endpoint) for endpoint in endpoints) or "nothing",
        )

    async def test_connection(self) -> ConnectionTestReport:
        """Configure the connector and run its step-by-step connection test."""
        await self.setup()
        return await self._connector.test()

    def _prepare(self, event: SignalEvent) -> SignalEvent:
        identity = self._instance.identity
        if (event.source, event.product, event.environment) != (
            identity.source,
            identity.product,
            identity.environment,
        ):
            raise ContractViolationError(
                f"the connector produced an event for {event.product}/{event.environment} ({event.source}), "
                f"but this instance is {identity.product}/{identity.environment} ({identity.source})",
                hint="a connector must only emit events for the instance it runs as; use EventFactory",
            )
        if self._redactor is not None:
            event = self._redactor.redact(event)
            if event.redaction_version != self._redactor.version:
                event = event.model_copy(update={"redaction_version": self._redactor.version})
        return event

    async def poll_once(self) -> PollOutcome:
        """One poll: read, publish, then save the cursor."""
        await self.setup()
        instance_id = self._instance.metadata.id
        cursor = await self._cursors.load(instance_id)
        result = await self._connector.poll(cursor)
        events = [self._prepare(event) for event in result.events]
        if events:
            await self._sink.publish(events)
        if result.next_cursor is not None:
            await self._cursors.save(instance_id, result.next_cursor)
        status = self._status
        status.polls += 1
        status.events_published += len(events)
        status.last_success_at = datetime.now(UTC)
        return PollOutcome(events_published=len(events), has_more=result.has_more)

    async def run(self, stop: asyncio.Event) -> None:
        """Poll until ``stop`` is set, or until a permanent error. Never raises on a connector failure."""
        status = self._status
        try:
            await self.setup()
        except PermanentError as error:
            self._fail(error)
            return
        status.state = RunnerState.RUNNING
        schedule = self._instance.spec.schedule
        attempt = 0
        while not stop.is_set():
            try:
                outcome = await self.poll_once()
            except PermanentError as error:
                self._fail(error)
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                if not isinstance(error, TransientError):
                    log.exception("instance %s: unexpected error", self._instance.metadata.id)
                attempt += 1
                delay = backoff_delay(
                    attempt, base=self._backoff_base, cap=schedule.max_backoff, jitter=0.2, rng=self._rng
                )
                if isinstance(error, RateLimitedError) and error.retry_after:
                    delay = min(schedule.max_backoff, max(delay, error.retry_after))
                self._degrade(error, attempt)
            else:
                if attempt:
                    log.info("instance %s recovered", self._instance.metadata.id)
                attempt = 0
                status.consecutive_failures = 0
                status.state = RunnerState.RUNNING
                delay = 0.0 if outcome.has_more else schedule.interval
            await self._wait(stop, delay)
        status.state = RunnerState.STOPPED

    def _fail(self, error: ConnectorError) -> None:
        self._status.state = RunnerState.FAILED
        self._status.last_error = _error_text(error)
        log.error("instance %s stopped: %s", self._instance.metadata.id, self._status.last_error)

    def _degrade(self, error: Exception, attempt: int) -> None:
        status = self._status
        status.state = RunnerState.DEGRADED
        status.consecutive_failures = attempt
        status.last_error = _error_text(error)
        log.warning(
            "instance %s: poll failed (attempt %d): %s",
            self._instance.metadata.id,
            attempt,
            status.last_error,
        )

    @staticmethod
    async def _wait(stop: asyncio.Event, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)  # give other tasks a turn while draining a backlog
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=seconds)

    async def aclose(self) -> None:
        """Close the connector and the sink, even if the first one fails."""
        try:
            await self._connector.aclose()
        finally:
            await self._sink.aclose()
