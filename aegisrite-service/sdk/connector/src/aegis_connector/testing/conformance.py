"""The conformance suite: the rules every connector must pass (TRD 9.9, "contract tests against the SDK").

Subclass it in a connector package's tests and point it at a source that has some data:

```python
class TestLokiConformance(ConformanceSuite):
    connector_class = LokiTailConnector
    valid_config = {"url": "...", "selector": '{app="x"}'}
```

pytest collects the ``test_*`` methods it inherits. If the source needs a fake server, start it in an
(autouse) fixture on your subclass and override ``get_config`` to return its address.

Switches for connectors that legitimately differ: ``requires_egress``, ``static_source`` and
``allows_overlap`` (a connector that re-reads an overlap window on purpose, relying on event ids to dedupe).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, ClassVar, TypeVar

from aegis_connector.base import Connector
from aegis_connector.errors import ConfigError, ConnectorError
from aegis_connector.events import InstanceIdentity, SignalEvent
from aegis_connector.instance import validate_config, with_defaults
from aegis_connector.manifest import Capability, Manifest, resolve_egress
from aegis_connector.results import HealthReport, PollResult

T = TypeVar("T")


@contextmanager
def _expect(error_type: type[Exception], what: str) -> Iterator[None]:
    try:
        yield
    except error_type:
        return
    except Exception as error:
        raise AssertionError(
            f"expected {error_type.__name__} {what}, but got {type(error).__name__}: {error}"
        ) from error
    raise AssertionError(f"expected {error_type.__name__} {what}, but nothing was raised")


def _overridden(connector_class: type[Connector], name: str) -> bool:
    return getattr(connector_class, name) is not getattr(Connector, name)


class ConformanceSuite:
    connector_class: ClassVar[type[Connector]]
    valid_config: ClassVar[Mapping[str, Any]]
    secrets: ClassVar[Mapping[str, str]] = {}
    identity: ClassVar[InstanceIdentity] = InstanceIdentity(
        id="conformance", product="conformance", environment="TEST"
    )
    requires_egress: ClassVar[bool] = True
    static_source: ClassVar[bool] = True
    allows_overlap: ClassVar[bool] = False

    # --- hooks -------------------------------------------------------------------------------------

    def get_config(self) -> Mapping[str, Any]:
        return self.valid_config

    def get_secrets(self) -> Mapping[str, str]:
        return self.secrets

    def new_connector(self) -> Connector:
        return self.connector_class()

    # --- helpers -----------------------------------------------------------------------------------

    @staticmethod
    def _run(coroutine: Awaitable[T]) -> T:
        async def wrapper() -> T:
            return await coroutine

        return asyncio.run(wrapper())

    @property
    def _manifest(self) -> Manifest:
        return self.connector_class.describe()

    async def _configured(self) -> Connector:
        connector = self.new_connector()
        config = with_defaults(self._manifest, self.get_config())
        await connector.configure(config, dict(self.get_secrets()), self.identity)
        return connector

    def _produces_signals(self) -> bool:
        capabilities = set(self._manifest.capabilities)
        return bool(capabilities & {Capability.LOGS, Capability.METRICS, Capability.STATE})

    def _check_event(self, event: SignalEvent) -> None:
        if not isinstance(event, SignalEvent):
            raise AssertionError(f"poll returned {type(event).__name__}, not a SignalEvent")
        if event.source != self.identity.source:
            raise AssertionError(f"event source is {event.source!r}, expected {self.identity.source!r}")
        if (event.product, event.environment) != (self.identity.product, self.identity.environment):
            raise AssertionError(
                "an event carries another product or environment than the instance it came from"
            )
        event.to_json()  # must serialise

    # --- the manifest ------------------------------------------------------------------------------

    def test_manifest_is_valid_and_stable(self) -> None:
        manifest = self.connector_class.describe()
        if not isinstance(manifest, Manifest):
            raise AssertionError(f"describe() returned {type(manifest).__name__}, not a Manifest")
        if self.new_connector().describe() != manifest:
            raise AssertionError("describe() must give the same manifest every time")

    def test_config_schema_rejects_unknown_fields(self) -> None:
        schema = self._manifest.config_schema
        if schema.get("additionalProperties") is not False:
            raise AssertionError(
                "configSchema must set additionalProperties: false, or a typo in an instance file is ignored"
            )

    def test_valid_config_passes_the_schema(self) -> None:
        validate_config(self._manifest, with_defaults(self._manifest, self.get_config()))

    def test_empty_config_is_rejected_when_fields_are_required(self) -> None:
        if not self._manifest.config_schema.get("required"):
            return
        with _expect(ConfigError, "for an empty configuration"):
            validate_config(self._manifest, {})

    def test_egress_is_declared_and_resolves(self) -> None:
        manifest = self._manifest
        if self.requires_egress and not manifest.egress:
            raise AssertionError("the manifest lists no egress; declare the hosts this connector reaches")
        resolve_egress(manifest, with_defaults(manifest, self.get_config()))

    def test_capabilities_match_the_implemented_methods(self) -> None:
        capabilities = set(self._manifest.capabilities)
        cls = self.connector_class
        reads = _overridden(cls, "poll") or _overridden(cls, "stream")
        if capabilities & {Capability.LOGS, Capability.METRICS} and not reads:
            raise AssertionError("declares logs or metrics but implements neither poll nor stream")
        if Capability.CHECKS in capabilities and not _overridden(cls, "run_check"):
            raise AssertionError("declares checks but does not implement run_check")
        if Capability.STATE in capabilities and not _overridden(cls, "read_state"):
            raise AssertionError("declares state but does not implement read_state")

    # --- configuration and secrets -----------------------------------------------------------------

    def test_required_secrets_are_enforced(self) -> None:
        required = [slot.name for slot in self._manifest.secrets if slot.required]
        if not required:
            return

        async def attempt() -> None:
            connector = self.new_connector()
            config = with_defaults(self._manifest, self.get_config())
            await connector.configure(config, {}, self.identity)

        with _expect(ConfigError, f"when the required secret(s) {required} are missing"):
            self._run(attempt())

    # --- behaviour ---------------------------------------------------------------------------------

    def test_connection_test_reports_every_step(self) -> None:
        async def scenario() -> None:
            connector = await self._configured()
            report = await connector.test()
            names = [step.name for step in report.steps]
            if not names:
                raise AssertionError("test() returned no steps")
            if not all(names):
                raise AssertionError("every step needs a name")
            if len(names) != len(set(names)):
                raise AssertionError("step names must be unique")
            failure = report.first_failure
            if not report.ok:
                raise AssertionError(
                    f"test() failed against the valid config: {failure.name if failure else '?'}: "
                    + (failure.detail if failure else "")
                )
            await connector.aclose()

        self._run(scenario())

    def test_health_reports_a_state(self) -> None:
        async def scenario() -> None:
            connector = await self._configured()
            if not isinstance(await connector.health(), HealthReport):
                raise AssertionError("health() did not return a HealthReport")
            await connector.aclose()

        self._run(scenario())

    def test_poll_before_configure_raises_a_connector_error(self) -> None:
        if not self._produces_signals():
            return

        async def attempt() -> None:
            await self.new_connector().poll(None)

        with _expect(ConnectorError, "when poll() is called before configure()"):
            self._run(attempt())

    def test_poll_emits_valid_events_for_this_instance(self) -> None:
        if not self._produces_signals():
            return

        async def scenario() -> None:
            connector = await self._configured()
            result = await connector.poll(None)
            if not isinstance(result, PollResult):
                raise AssertionError(f"poll() returned {type(result).__name__}, not a PollResult")
            ids = [event.id for event in result.events]
            if len(ids) != len(set(ids)):
                raise AssertionError("a single poll returned the same event id twice")
            for event in result.events:
                self._check_event(event)
            await connector.aclose()

        self._run(scenario())

    def test_event_ids_are_deterministic(self) -> None:
        if not self._produces_signals() or not self.static_source:
            return

        async def scenario() -> None:
            first = await (await self._configured()).poll(None)
            second = await (await self._configured()).poll(None)
            if [e.id for e in first.events] != [e.id for e in second.events]:
                raise AssertionError(
                    "reading the same records twice gave different ids; derive ids with EventFactory"
                )

        self._run(scenario())

    def test_cursor_makes_progress_without_repeats(self) -> None:
        if not self._produces_signals():
            return

        async def scenario() -> None:
            connector = await self._configured()
            seen: set[str] = set()
            cursor: str | None = None
            for _ in range(10_000):
                result = await connector.poll(cursor)
                ids = [event.id for event in result.events]
                if not self.allows_overlap:
                    repeated = seen.intersection(ids)
                    if repeated:
                        raise AssertionError(
                            f"poll(cursor) sent {len(repeated)} event(s) it had already sent"
                        )
                seen.update(ids)
                if result.next_cursor is not None:
                    cursor = result.next_cursor
                if not result.has_more:
                    break
            else:
                raise AssertionError("poll reported has_more forever")
            if not seen:
                raise AssertionError(
                    "the valid config's source produced no events, so this run proves nothing; give it data"
                )
            if self.static_source:
                after = await connector.poll(cursor)
                fresh = [event.id for event in after.events if event.id not in seen]
                if fresh:
                    raise AssertionError(
                        "events appeared after the last cursor although the source did not change"
                    )
                if not self.allows_overlap and after.events:
                    raise AssertionError("poll(last cursor) returned events although nothing is new")
            await connector.aclose()

        self._run(scenario())

    def test_secrets_never_appear_in_output(self) -> None:
        secrets = [value for value in self.get_secrets().values() if len(value) >= 4]
        if not secrets:
            return

        async def scenario() -> None:
            connector = await self._configured()
            texts = [(await connector.test()).model_dump_json(), (await connector.health()).model_dump_json()]
            if self._produces_signals():
                texts.extend(event.to_json() for event in (await connector.poll(None)).events)
            blob = "\n".join(texts)
            for secret in secrets:
                if secret in blob:
                    raise AssertionError(
                        "a secret value appeared in an event, a test report or the health report"
                    )
            await connector.aclose()

        self._run(scenario())

    def test_aclose_can_be_called_twice(self) -> None:
        async def scenario() -> None:
            connector = await self._configured()
            await connector.aclose()
            await connector.aclose()

        self._run(scenario())
