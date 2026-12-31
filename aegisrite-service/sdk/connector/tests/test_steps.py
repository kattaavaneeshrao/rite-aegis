from __future__ import annotations

import asyncio

import pytest

from aegis_connector import ConfigError, SourceUnavailableError, Step, StepOutcome, StepStatus, run_steps


async def ok() -> str:
    return "fine"


async def nothing() -> None:
    return None


async def boom() -> str:
    raise RuntimeError("kaboom")


async def unreachable() -> str:
    raise SourceUnavailableError("could not reach loki.example:3100", hint="check the firewall")


async def warns() -> StepOutcome:
    return StepOutcome("the newest line is 2 h old", warn=True)


async def fine_outcome() -> StepOutcome:
    return StepOutcome("3 streams")


class TestRunSteps:
    async def test_all_steps_passing(self) -> None:
        report = await run_steps([Step("reach", ok), Step("auth", nothing)])
        assert report.ok
        assert [s.status for s in report.steps] == [StepStatus.OK, StepStatus.OK]
        assert report.steps[0].detail == "fine"
        assert report.steps[1].detail == ""
        assert report.first_failure is None

    async def test_a_failure_stops_the_test_and_skips_the_rest(self) -> None:
        report = await run_steps(
            [Step("reach", ok), Step("auth", unreachable), Step("read", ok), Step("fresh", ok)]
        )
        assert not report.ok
        assert [s.status for s in report.steps] == [
            StepStatus.OK,
            StepStatus.FAIL,
            StepStatus.SKIPPED,
            StepStatus.SKIPPED,
        ]
        assert report.first_failure is not None
        assert report.first_failure.name == "auth"
        assert "earlier step failed" in report.steps[2].detail

    async def test_a_connector_error_gives_its_message_and_hint(self) -> None:
        report = await run_steps([Step("reach", unreachable, hint="default hint")])
        step = report.steps[0]
        assert step.detail == "could not reach loki.example:3100"
        assert step.hint == "check the firewall"

    async def test_the_steps_own_hint_is_used_when_the_error_has_none(self) -> None:
        report = await run_steps([Step("read", boom, hint="ask the product team")])
        assert report.steps[0].hint == "ask the product team"

    async def test_an_unexpected_exception_becomes_a_failure_with_its_type(self) -> None:
        report = await run_steps([Step("read", boom)])
        assert report.steps[0].status is StepStatus.FAIL
        assert report.steps[0].detail == "RuntimeError: kaboom"

    async def test_a_failing_optional_step_is_a_warning_and_the_test_continues(self) -> None:
        report = await run_steps([Step("tls", boom, required=False), Step("read", ok)])
        assert [s.status for s in report.steps] == [StepStatus.WARN, StepStatus.OK]
        assert report.ok

    async def test_a_warning_outcome_does_not_fail_the_test(self) -> None:
        report = await run_steps([Step("fresh", warns), Step("streams", fine_outcome)])
        assert [s.status for s in report.steps] == [StepStatus.WARN, StepStatus.OK]
        assert report.steps[0].detail == "the newest line is 2 h old"
        assert report.ok

    async def test_an_empty_step_list_is_an_ok_empty_report(self) -> None:
        report = await run_steps([])
        assert report.ok
        assert report.steps == []

    async def test_durations_are_recorded(self) -> None:
        async def slow() -> None:
            await asyncio.sleep(0.02)

        report = await run_steps([Step("slow", slow)])
        assert report.steps[0].duration_ms >= 15

    async def test_cancellation_is_not_swallowed(self) -> None:
        async def cancelled() -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await run_steps([Step("x", cancelled)])

    async def test_a_config_error_is_a_failure_like_any_other(self) -> None:
        async def bad() -> None:
            raise ConfigError("the selector is empty", hint="set spec.config.selector")

        report = await run_steps([Step("config", bad)])
        assert report.steps[0].hint == "set spec.config.selector"
