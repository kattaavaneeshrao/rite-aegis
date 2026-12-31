from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from aegis_connector import (
    ConnectionTestReport,
    Connector,
    HealthReport,
    HealthState,
    InstanceIdentity,
    Manifest,
    NotSupportedError,
    PermanentError,
)

MANIFEST = Manifest.model_validate(
    {
        "id": "minimal",
        "version": "1.0.0",
        "publisher": "tests",
        "capabilities": ["logs"],
        "configSchema": {"type": "object"},
    }
)


class Minimal(Connector):
    """Implements only what is abstract, so every optional method keeps its default."""

    @classmethod
    def describe(cls) -> Manifest:
        return MANIFEST

    async def configure(
        self, config: Mapping[str, Any], secrets: Mapping[str, str], identity: InstanceIdentity
    ) -> None:
        return None

    async def test(self) -> ConnectionTestReport:
        return ConnectionTestReport(steps=[])

    async def health(self) -> HealthReport:
        return HealthReport(state=HealthState.HEALTHY)


class TestConnectorDefaults:
    def test_a_connector_cannot_be_built_without_the_required_methods(self) -> None:
        class Incomplete(Connector):
            pass

        with pytest.raises(TypeError, match="abstract"):
            Incomplete()  # type: ignore[abstract]

    async def test_poll_is_not_supported_by_default(self) -> None:
        with pytest.raises(NotSupportedError, match="minimal does not support poll"):
            await Minimal().poll(None)

    def test_stream_is_not_supported_by_default(self) -> None:
        with pytest.raises(NotSupportedError, match="stream"):
            Minimal().stream()

    async def test_run_check_is_not_supported_by_default(self) -> None:
        with pytest.raises(NotSupportedError, match="run_check"):
            await Minimal().run_check("ping", {})

    async def test_read_state_is_not_supported_by_default(self) -> None:
        with pytest.raises(NotSupportedError, match="read_state"):
            await Minimal().read_state("q")

    async def test_close_does_nothing_by_default_and_can_repeat(self) -> None:
        connector = Minimal()
        await connector.aclose()
        await connector.aclose()

    def test_not_supported_is_a_permanent_error(self) -> None:
        """So a runner never retries a method the connector simply does not have."""
        assert issubclass(NotSupportedError, PermanentError)
