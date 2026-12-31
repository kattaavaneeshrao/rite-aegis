"""The loki-tail connector.

It reads log lines from a product's existing Loki through Loki's HTTP API (``/loki/api/v1/query_range``) and
emits them as ``aegis.signal.log`` events. One connector serves every product: what differs between products
is only the instance configuration (address, credentials, selector).

Each event carries the line as ``data.message``, the stream's Loki labels as ``data.labels`` and the exact
nanosecond timestamp as ``data.ts_ns``. Mapping those to level, entity and so on is the job of
``aegis-ingest`` and the product's signal mapping, not of the connector.

Delivery: see ``cursor.py``. The connector is at-least-once; event ids are deterministic, so a repeat is
recognisable.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from aegis_connector import (
    ConfigError,
    ConnectionTestReport,
    Connector,
    ConnectorError,
    EventFactory,
    HealthReport,
    HealthState,
    InstanceIdentity,
    Manifest,
    PollResult,
    SignalEvent,
    Step,
    StepOutcome,
    run_steps,
)
from aegis_connector.events import EventType

from aegis_connector_loki.client import LogEntry, LokiClient
from aegis_connector_loki.config import (
    CONFIG_SCHEMA,
    MAX_BATCH_LIMIT,
    SECRET_SLOTS,
    LokiConfig,
    parse_config,
)
from aegis_connector_loki.cursor import Cursor, advance, plan_window
from aegis_connector_loki.reader import ReadResult, read_window

log = logging.getLogger("aegis_connector_loki")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_NS = 1_000_000_000

_MANIFEST = Manifest.model_validate(
    {
        "id": "loki-tail",
        "version": "0.1.0",
        "publisher": "rite-platform",
        "description": "Reads log lines from a product's existing Loki through its HTTP API.",
        "capabilities": ["logs"],
        "configSchema": CONFIG_SCHEMA,
        "secrets": SECRET_SLOTS,
        "egress": [{"url": "{{config.url}}"}],
        # TRD NFR-08: 1,000 log lines per second per environment.
        "resources": {"cpu": "250m", "memory": "256Mi", "maxEventsPerSecond": 1000},
    }
)


def _ns_to_datetime(ts_ns: int) -> datetime:
    return _EPOCH + timedelta(microseconds=ts_ns // 1000)


def _stream_key(labels: Mapping[str, str]) -> str:
    return json.dumps(labels, sort_keys=True, separators=(",", ":"))


def _age(seconds: float) -> str:
    seconds = max(seconds, 0)
    if seconds < 90:
        return f"{seconds:.0f} s"
    if seconds < 5400:
        return f"{seconds / 60:.0f} min"
    if seconds < 172_800:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86_400:.1f} days"


class LokiTailConnector(Connector):
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        """``transport`` and ``clock`` exist so tests can supply a fake Loki and a fixed time."""
        self._transport = transport
        self._clock = clock
        self._config: LokiConfig | None = None
        self._client: LokiClient | None = None
        self._events: EventFactory | None = None
        self._labels: list[str] = []
        self._newest_ns: int | None = None
        self._failures = 0
        self._last_error = ""
        self._warned_overlap = False

    @classmethod
    def describe(cls) -> Manifest:
        return _MANIFEST

    async def configure(
        self,
        config: Mapping[str, Any],
        secrets: Mapping[str, str],
        identity: InstanceIdentity,
    ) -> None:
        parsed = parse_config(config, secrets)
        self._config = parsed
        self._events = EventFactory(identity)
        self._client = LokiClient(parsed, secrets, transport=self._transport)

    def _ready(self) -> tuple[LokiConfig, LokiClient, EventFactory]:
        if self._config is None or self._client is None or self._events is None:
            raise ConfigError("the connector has not been configured", hint="call configure() first")
        return self._config, self._client, self._events

    # --- polling -----------------------------------------------------------------------------------

    async def poll(self, cursor: str | None) -> PollResult:
        config, client, factory = self._ready()
        previous = Cursor.decode(cursor) if cursor else None
        overlap_ns = int(config.overlap_s * _NS)
        window = plan_window(
            previous,
            now_ns=self._clock(),
            lag_ns=int(config.lag_s * _NS),
            overlap_ns=overlap_ns,
            lookback_ns=int(config.first_run_lookback_s * _NS),
        )
        if window is None:
            return PollResult(events=[])
        try:
            read = await read_window(
                client,
                window,
                limit=config.batch_limit,
                max_limit=MAX_BATCH_LIMIT,
                max_queries=config.max_queries_per_poll,
            )
        except Exception as error:
            self._failures += 1
            self._last_error = getattr(error, "message", str(error))
            raise
        self._failures = 0
        self._last_error = ""
        self._report(read, config)

        read.entries.sort(key=lambda entry: (entry.ts_ns, _stream_key(entry.labels), entry.line))
        items = [(entry.ts_ns, self._event(factory, entry)) for entry in read.entries]
        step = advance(
            previous,
            covered_end=read.covered_end,
            reached_end=read.reached_end,
            span=read.span,
            items=items,
            overlap_ns=overlap_ns,
        )
        return PollResult(
            events=[event for _, event in step.new],
            next_cursor=step.cursor.encode(),
            has_more=not step.cursor.caught_up,
        )

    def _report(self, read: ReadResult, config: LokiConfig) -> None:
        """Say so, once, when the read was not as good as it should be."""
        if read.overlap_skipped:
            if not self._warned_overlap:
                log.warning(
                    "more than %d lines fall inside the %g s overlap, so late-arriving lines may be missed; "
                    "raise batchLimit (up to %d) or lower overlap",
                    config.batch_limit,
                    config.overlap_s,
                    MAX_BATCH_LIMIT,
                )
            self._warned_overlap = True
        else:
            self._warned_overlap = False
        if read.incomplete:
            log.warning(
                "a window of about a millisecond still held more than %d lines; some may have been lost",
                MAX_BATCH_LIMIT,
            )
        if read.stalled:
            log.warning(
                "no window could be completed within %d queries; trying a smaller one next poll",
                config.max_queries_per_poll,
            )

    @staticmethod
    def _event(factory: EventFactory, entry: LogEntry) -> SignalEvent:
        return factory.make(
            event_type=EventType.LOG,
            time=_ns_to_datetime(entry.ts_ns),
            key=f"{_stream_key(entry.labels)}|{entry.ts_ns}|{entry.line}",
            data={"message": entry.line, "labels": dict(entry.labels), "ts_ns": str(entry.ts_ns)},
        )

    # --- the connection test -----------------------------------------------------------------------

    async def test(self) -> ConnectionTestReport:
        config, _, _ = self._ready()
        self._labels = []
        self._newest_ns = None
        # Only Loki's query API is used, never /ready: a gateway in front of Loki often serves only
        # /loki/api/* and sends anything else to a login page. The first call reaches the server and
        # logs in with the configured credentials at once; wrong ones fail on Loki's 401/403.
        return await run_steps(
            [
                Step(
                    "reach Loki and log in",
                    self._credentials,
                    hint=(
                        "check the url, that Aegis's network can reach it, the token or password "
                        "and the tenant"
                    ),
                ),
                Step(
                    "selector matches logs",
                    self._selector,
                    hint=f"check the selector {config.selector!r} against the labels Loki knows",
                ),
                Step("logs are recent", self._fresh, required=False),
            ]
        )

    async def _credentials(self) -> str | StepOutcome:
        config, client, _ = self._ready()
        now = self._clock()
        self._labels = await client.label_names(now - 3600 * _NS, now)
        who = {"none": "no credentials", "bearer": "bearer token", "basic": "user and password"}[config.auth]
        tenant = f", tenant {config.tenant}" if config.tenant else ""
        detail = f"{config.host} accepted ({who}{tenant}); Loki knows {len(self._labels)} label(s)"
        if config.base_url.startswith("https") and not config.tls_verify:
            return StepOutcome(detail + "; TLS verification is OFF", warn=True)
        return detail

    async def _selector(self) -> str | StepOutcome:
        config, client, _ = self._ready()
        now = self._clock()
        newest = await client.query_range(
            start_ns=now - int(config.first_run_lookback_s * _NS),
            end_ns=now,
            limit=1,
            direction="backward",
        )
        if not newest:
            known = ", ".join(self._labels[:15]) or "none"
            return StepOutcome(
                f"no lines matched in the last {_age(config.first_run_lookback_s)}; "
                f"labels Loki knows: {known}",
                warn=True,
            )
        self._newest_ns = newest[0].ts_ns
        return f"found lines; the newest has labels {dict(newest[0].labels)}"

    async def _fresh(self) -> str | StepOutcome:
        config, _, _ = self._ready()
        if self._newest_ns is None:
            return "not checked: no lines matched"
        age = (self._clock() - self._newest_ns) / _NS
        if age > config.stale_after_s:
            return StepOutcome(
                f"the newest line is {_age(age)} old; is the log shipper running?",
                warn=True,
            )
        return f"the newest line is {_age(age)} old"

    # --- health ------------------------------------------------------------------------------------

    async def health(self) -> HealthReport:
        """Asks Loki's query API for its label names with the configured credentials. /ready is not
        used: behind a gateway it is often missing, which said nothing about whether logs can be read."""
        if self._client is None:
            return HealthReport(state=HealthState.DOWN, detail="not configured")
        try:
            now = self._clock()
            await self._client.label_names(now - 3600 * _NS, now)
        except ConnectorError as error:
            return HealthReport(state=HealthState.DOWN, detail=error.message)
        if self._failures:
            return HealthReport(
                state=HealthState.DEGRADED,
                detail=f"the last {self._failures} poll(s) failed: {self._last_error}",
            )
        return HealthReport(state=HealthState.HEALTHY, detail="Loki answers and accepts the credentials")

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
