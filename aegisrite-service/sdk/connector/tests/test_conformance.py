"""The conformance suite, tested two ways: the reference connector passes it, and connectors that break
each rule fail it. The second half matters: a suite that cannot fail proves nothing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest

from aegis_connector import (
    Capability,
    Connector,
    EventFactory,
    HealthReport,
    InstanceIdentity,
    Manifest,
    PollResult,
)
from aegis_connector.manifest import SecretSlot
from aegis_connector.testing import ConformanceSuite, StaticLogConnector

from .support import lines

MOMENT = datetime(2026, 10, 12, tzinfo=UTC)


class TestReferenceConnectorConforms(ConformanceSuite):
    """The suite run for real. pytest collects every inherited test_* method."""

    connector_class = StaticLogConnector
    valid_config: ClassVar[dict[str, Any]] = {"lines": lines(5), "batchLimit": 2}
    secrets: ClassVar[dict[str, str]] = {"token": "a-long-secret-value"}
    requires_egress = False


def run_rule(connector_class: type[Connector], rule: str, **settings: Any) -> None:
    """Run one rule of the suite against ``connector_class`` and let its assertion propagate."""
    attributes: dict[str, Any] = {
        "connector_class": connector_class,
        "valid_config": {"lines": lines(5), "batchLimit": 2},
        "secrets": {"token": "a-long-secret-value"},
        "requires_egress": False,
    }
    attributes.update(settings)
    suite = type("Suite", (ConformanceSuite,), attributes)()
    getattr(suite, rule)()


class Forgetful(StaticLogConnector):
    """Ignores the cursor, so every poll re-sends the first batch."""

    async def poll(self, cursor: str | None) -> PollResult:
        return await super().poll(None)


class Overlapping(StaticLogConnector):
    """Re-reads the last line of the previous batch on purpose (a safety window), then finishes normally."""

    async def poll(self, cursor: str | None) -> PollResult:
        if cursor is None:
            return await super().poll(None)
        return await super().poll(str(max(0, int(cursor) - 1)))


class RandomIds(StaticLogConnector):
    """Derives ids from a random key, so reading the same record twice gives different ids."""

    async def poll(self, cursor: str | None) -> PollResult:
        factory = self._require_configured()
        events = [
            factory.log(time=MOMENT, key=uuid.uuid4().hex, message=str(line["message"]))
            for line in self._lines
        ]
        return PollResult(events=events, next_cursor="done")


class WrongProduct(StaticLogConnector):
    """Emits events as another product."""

    async def poll(self, cursor: str | None) -> PollResult:
        self._require_configured()
        other = EventFactory(InstanceIdentity(id="conformance", product="someone-else", environment="TEST"))
        return PollResult(events=[other.log(time=MOMENT, key="k", message="m")], next_cursor="1")


class Leaky(StaticLogConnector):
    """Puts the secret into a log message."""

    _leak = ""

    async def configure(self, config: Any, secrets: Any, identity: InstanceIdentity) -> None:
        await super().configure(config, secrets, identity)
        self._leak = secrets["token"]

    async def poll(self, cursor: str | None) -> PollResult:
        factory = self._require_configured()
        event = factory.log(time=MOMENT, key="k", message=f"token is {self._leak}")
        return PollResult(events=[event], next_cursor="1")


class CrashesBeforeConfigure(StaticLogConnector):
    """Raises a plain AttributeError, not a ConnectorError, when polled before configure."""

    async def poll(self, cursor: str | None) -> PollResult:
        factory: Any = self._factory  # None until configured
        return PollResult(events=[factory.log(time=MOMENT, key="k", message="m")], next_cursor="1")


class OpenSchema(StaticLogConnector):
    """Its config schema would silently accept a typo."""

    @classmethod
    def describe(cls) -> Manifest:
        manifest = StaticLogConnector.describe()
        schema = {k: v for k, v in manifest.config_schema.items() if k != "additionalProperties"}
        return manifest.model_copy(update={"config_schema": schema})


class ClaimsChecks(StaticLogConnector):
    """Declares the 'checks' capability but does not implement run_check."""

    @classmethod
    def describe(cls) -> Manifest:
        manifest = StaticLogConnector.describe()
        return manifest.model_copy(update={"capabilities": [*manifest.capabilities, Capability.CHECKS]})


class IgnoresRequiredSecret(StaticLogConnector):
    """Declares a required secret but configures happily without it."""

    @classmethod
    def describe(cls) -> Manifest:
        manifest = StaticLogConnector.describe()
        return manifest.model_copy(update={"secrets": [SecretSlot(name="token", required=True)]})


class UnstableManifest(StaticLogConnector):
    """describe() gives a different answer every time."""

    calls = 0

    @classmethod
    def describe(cls) -> Manifest:
        cls.calls += 1
        return StaticLogConnector.describe().model_copy(update={"description": f"call {cls.calls}"})


class WrongHealthType(StaticLogConnector):
    async def health(self) -> HealthReport:
        return "fine"  # type: ignore[return-value]


BROKEN = [
    pytest.param(Forgetful, "test_cursor_makes_progress_without_repeats", {}, id="ignores-the-cursor"),
    pytest.param(
        Overlapping, "test_cursor_makes_progress_without_repeats", {}, id="overlap-without-saying-so"
    ),
    pytest.param(
        StaticLogConnector,
        "test_cursor_makes_progress_without_repeats",
        {"valid_config": {"lines": []}},
        id="source-with-no-data-proves-nothing",
    ),
    pytest.param(RandomIds, "test_event_ids_are_deterministic", {}, id="random-event-ids"),
    pytest.param(
        WrongProduct, "test_poll_emits_valid_events_for_this_instance", {}, id="events-for-another-product"
    ),
    pytest.param(Leaky, "test_secrets_never_appear_in_output", {}, id="secret-in-an-event"),
    pytest.param(OpenSchema, "test_config_schema_rejects_unknown_fields", {}, id="schema-allows-typos"),
    pytest.param(
        ClaimsChecks, "test_capabilities_match_the_implemented_methods", {}, id="checks-without-run_check"
    ),
    pytest.param(
        IgnoresRequiredSecret, "test_required_secrets_are_enforced", {}, id="ignores-a-required-secret"
    ),
    pytest.param(UnstableManifest, "test_manifest_is_valid_and_stable", {}, id="unstable-manifest"),
    pytest.param(
        CrashesBeforeConfigure,
        "test_poll_before_configure_raises_a_connector_error",
        {},
        id="plain-exception",
    ),
    pytest.param(WrongHealthType, "test_health_reports_a_state", {}, id="wrong-health-type"),
]


@pytest.mark.parametrize(("connector_class", "rule", "settings"), BROKEN)
def test_a_connector_that_breaks_a_rule_fails_the_suite(
    connector_class: type[Connector], rule: str, settings: dict[str, Any]
) -> None:
    with pytest.raises(AssertionError):
        run_rule(connector_class, rule, **settings)


def test_a_re_read_window_is_accepted_when_the_connector_declares_it() -> None:
    """Overlapping repeats events on purpose; it passes once it says so, because ids make repeats harmless."""
    run_rule(Overlapping, "test_cursor_makes_progress_without_repeats", allows_overlap=True)


def test_the_config_can_come_from_a_hook() -> None:
    """A connector tested against a fake server builds its config at run time by overriding get_config."""
    calls: list[bool] = []

    def get_config(self: ConformanceSuite) -> dict[str, Any]:
        calls.append(True)
        return {"lines": lines(2)}

    run_rule(StaticLogConnector, "test_valid_config_passes_the_schema", get_config=get_config)
    assert calls


def test_the_failure_message_names_the_broken_rule() -> None:
    with pytest.raises(AssertionError, match="additionalProperties"):
        run_rule(OpenSchema, "test_config_schema_rejects_unknown_fields")
    with pytest.raises(AssertionError, match="already sent"):
        run_rule(Forgetful, "test_cursor_makes_progress_without_repeats")
    with pytest.raises(AssertionError, match="AttributeError"):
        run_rule(CrashesBeforeConfigure, "test_poll_before_configure_raises_a_connector_error")
