from __future__ import annotations

import asyncio
import logging
import random
from datetime import UTC, datetime
from typing import Any

import pytest

from aegis_connector import (
    AuthError,
    ConfigError,
    ConnectorRunner,
    ContractViolationError,
    EventFactory,
    InstanceIdentity,
    MemoryCursorStore,
    MemorySink,
    PollResult,
    RateLimitedError,
    RunnerState,
    SignalEvent,
    SinkError,
    SourceUnavailableError,
)
from aegis_connector.runner import backoff_delay
from aegis_connector.testing import StaticLogConnector

from .support import (
    IDENTITY,
    RecordingCursors,
    RecordingSink,
    ScriptedConnector,
    WaitRecorder,
    make_instance,
)

MOMENT = datetime(2026, 10, 12, 9, 0, 0, tzinfo=UTC)


def events(count: int, *, start: int = 0, identity: InstanceIdentity = IDENTITY) -> list[SignalEvent]:
    factory = EventFactory(identity)
    return [factory.log(time=MOMENT, key=f"k{start + i}", message=f"m{start + i}") for i in range(count)]


def result(count: int, cursor: str | None = "c", *, start: int = 0, has_more: bool = False) -> PollResult:
    return PollResult(events=events(count, start=start), next_cursor=cursor, has_more=has_more)


def runner_for(
    connector: StaticLogConnector,
    *,
    sink: Any = None,
    cursors: Any = None,
    schedule: dict[str, Any] | None = None,
    **kwargs: Any,
) -> ConnectorRunner:
    return ConnectorRunner(
        connector,
        make_instance(schedule=schedule),
        sink=sink if sink is not None else MemorySink(),
        cursors=cursors if cursors is not None else MemoryCursorStore(),
        backoff_base=1.0,
        rng=random.Random(7),  # noqa: S311
        **kwargs,
    )


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> WaitRecorder:
    """Make every wait instant, and record how long the runner asked to wait."""
    recorder = WaitRecorder()
    monkeypatch.setattr(ConnectorRunner, "_wait", staticmethod(recorder))
    return recorder


class TestBackoffDelay:
    def delay(self, attempt: int, *, jitter: float = 0.0, cap: float = 60.0, base: float = 1.0) -> float:
        return backoff_delay(attempt, base=base, cap=cap, jitter=jitter, rng=random.Random(1))  # noqa: S311

    def test_doubles_each_attempt(self) -> None:
        assert [self.delay(n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]

    def test_never_exceeds_the_cap(self) -> None:
        assert self.delay(20, cap=60.0) == 60.0

    def test_a_huge_attempt_number_does_not_overflow(self) -> None:
        assert self.delay(100_000, cap=30.0) == 30.0

    @pytest.mark.parametrize("attempt", [0, -3])
    def test_attempts_below_one_count_as_the_first(self, attempt: int) -> None:
        assert self.delay(attempt) == 1.0

    def test_jitter_only_shortens_the_delay_within_its_fraction(self) -> None:
        rng = random.Random(3)  # noqa: S311
        samples = [backoff_delay(3, base=1.0, cap=60.0, jitter=0.2, rng=rng) for _ in range(500)]
        assert all(3.2 <= s <= 4.0 for s in samples)
        assert len(set(samples)) > 1

    def test_the_cap_holds_with_jitter_too(self) -> None:
        assert self.delay(30, jitter=0.5, cap=10.0) <= 10.0


class TestSetup:
    async def test_a_type_mismatch_is_a_config_error_naming_both_types(self) -> None:
        runner = ConnectorRunner(
            StaticLogConnector(),
            make_instance(type_="loki-tail"),
            sink=MemorySink(),
            cursors=MemoryCursorStore(),
        )
        with pytest.raises(ConfigError) as caught:
            await runner.setup()
        assert "loki-tail" in caught.value.message
        assert "static-log" in caught.value.message

    async def test_an_invalid_config_is_rejected_before_the_connector_runs(self) -> None:
        connector = StaticLogConnector()
        runner = ConnectorRunner(
            connector, make_instance(config={"lines": "nope"}), sink=MemorySink(), cursors=MemoryCursorStore()
        )
        with pytest.raises(ConfigError, match="not valid"):
            await runner.setup()
        assert connector._factory is None

    async def test_an_unknown_secret_slot_is_rejected(self) -> None:
        runner = ConnectorRunner(
            StaticLogConnector(),
            make_instance(secrets={"nope": "env://X"}),
            sink=MemorySink(),
            cursors=MemoryCursorStore(),
        )
        with pytest.raises(ConfigError, match="no secret slot"):
            await runner.setup()

    async def test_schema_defaults_reach_the_connector(self) -> None:
        connector = StaticLogConnector()
        await runner_for(connector).setup()
        assert connector._batch_limit == 100

    async def test_setup_runs_once(self) -> None:
        calls: list[int] = []

        class Counting(StaticLogConnector):
            async def configure(self, config: Any, secrets: Any, identity: Any) -> None:
                calls.append(1)
                await super().configure(config, secrets, identity)

        runner = runner_for(Counting())
        await runner.setup()
        await runner.setup()
        assert len(calls) == 1


class TestPollOnce:
    async def test_publishes_before_it_saves_the_cursor(self) -> None:
        order: list[str] = []
        runner = runner_for(
            ScriptedConnector([result(2, "5")]), sink=RecordingSink(order), cursors=RecordingCursors(order)
        )
        await runner.poll_once()
        assert order == ["publish", "save"]

    async def test_the_cursor_is_passed_back_on_the_next_poll(self) -> None:
        connector = ScriptedConnector([result(1, "5"), result(1, "9", start=1)])
        runner = runner_for(connector)
        await runner.poll_once()
        await runner.poll_once()
        assert connector.cursors_seen == [None, "5"]

    async def test_no_new_cursor_keeps_the_old_one_and_an_empty_poll_publishes_nothing(self) -> None:
        sink = RecordingSink()
        cursors = RecordingCursors()
        cursors.values["demo-local"] = "kept"
        runner = runner_for(ScriptedConnector([PollResult(events=[])]), sink=sink, cursors=cursors)
        outcome = await runner.poll_once()
        assert outcome.events_published == 0
        assert sink.batches == []
        assert cursors.values["demo-local"] == "kept"

    async def test_a_sink_failure_does_not_advance_the_cursor(self) -> None:
        sink = RecordingSink(fail_times=1)
        cursors = RecordingCursors()
        batch = events(3)
        runner = runner_for(
            ScriptedConnector(
                [PollResult(events=batch, next_cursor="3"), PollResult(events=batch, next_cursor="3")]
            ),
            sink=sink,
            cursors=cursors,
        )
        with pytest.raises(SinkError):
            await runner.poll_once()
        assert cursors.values == {}
        await runner.poll_once()  # the same events are offered again and now delivered
        assert [e.id for e in sink.events] == [e.id for e in batch]
        assert cursors.values == {"demo-local": "3"}

    @pytest.mark.parametrize(
        "foreign",
        [
            InstanceIdentity(id="demo-local", product="other", environment="LOCAL_STACK"),
            InstanceIdentity(id="demo-local", product="demo", environment="STALLION_PROD"),
            InstanceIdentity(id="someone-else", product="demo", environment="LOCAL_STACK"),
        ],
    )
    async def test_an_event_for_another_identity_is_refused_and_nothing_is_published(
        self, foreign: InstanceIdentity
    ) -> None:
        sink = RecordingSink()
        cursors = RecordingCursors()
        mixed = [*events(1), *events(1, start=5, identity=foreign)]
        runner = runner_for(
            ScriptedConnector([PollResult(events=mixed, next_cursor="x")]), sink=sink, cursors=cursors
        )
        with pytest.raises(ContractViolationError) as caught:
            await runner.poll_once()
        assert caught.value.hint is not None
        assert sink.batches == []
        assert cursors.values == {}

    async def test_a_redactor_is_applied_and_its_version_stamped(self) -> None:
        class Masking:
            version = "r2"

            def redact(self, event: SignalEvent) -> SignalEvent:
                return event.model_copy(update={"data": {"message": "[MASKED]"}})

        sink = RecordingSink()
        runner = runner_for(ScriptedConnector([result(2)]), sink=sink, redactor=Masking())
        await runner.poll_once()
        assert [e.data for e in sink.events] == [{"message": "[MASKED]"}] * 2
        assert {e.redaction_version for e in sink.events} == {"r2"}

    async def test_a_redactor_that_stamps_its_own_version_is_left_alone(self) -> None:
        class Stamping:
            version = "r9"

            def redact(self, event: SignalEvent) -> SignalEvent:
                return event.model_copy(update={"redaction_version": "r9"})

        sink = RecordingSink()
        await runner_for(ScriptedConnector([result(1)]), sink=sink, redactor=Stamping()).poll_once()
        assert sink.events[0].redaction_version == "r9"

    async def test_the_status_counts_polls_and_events(self) -> None:
        runner = runner_for(ScriptedConnector([result(3), result(2, start=3)]))
        await runner.poll_once()
        await runner.poll_once()
        status = runner.status
        assert (status.polls, status.events_published) == (2, 5)
        assert status.last_success_at is not None


class TestRun:
    async def test_transient_failures_back_off_then_recover(self, waits: WaitRecorder) -> None:
        stop = asyncio.Event()
        runner: ConnectorRunner

        def during_recovery() -> PollResult:
            assert runner.status.state is RunnerState.DEGRADED
            assert runner.status.consecutive_failures == 2
            assert runner.status.last_error == "could not reach the source"
            return result(2)

        connector = ScriptedConnector(
            [
                SourceUnavailableError("could not reach the source"),
                SourceUnavailableError("could not reach the source"),
                during_recovery,
            ],
            on_exhausted=stop.set,
        )
        sink = RecordingSink()
        runner = runner_for(connector, sink=sink)
        await runner.run(stop)

        first, second, after_success = waits.delays[:3]
        assert 0.8 <= first <= 1.0
        assert 1.6 <= second <= 2.0
        assert after_success == 5.0  # back to the normal interval
        assert len(sink.events) == 2
        assert runner.status.state is RunnerState.STOPPED
        assert runner.status.consecutive_failures == 0

    async def test_the_backoff_restarts_after_a_success(self, waits: WaitRecorder) -> None:
        stop = asyncio.Event()
        connector = ScriptedConnector(
            [SourceUnavailableError("x"), result(1), SourceUnavailableError("x")], on_exhausted=stop.set
        )
        await runner_for(connector).run(stop)
        assert waits.delays[0] <= 1.0
        assert waits.delays[2] <= 1.0  # a fresh first failure, not the second in a row

    async def test_a_permanent_error_stops_the_instance_and_says_why(self, waits: WaitRecorder) -> None:
        connector = ScriptedConnector([AuthError("the token was rejected", hint="rotate it"), result(1)])
        runner = runner_for(connector)
        await runner.run(asyncio.Event())
        assert runner.status.state is RunnerState.FAILED
        assert runner.status.last_error == "the token was rejected"
        assert len(connector.cursors_seen) == 1  # it did not try again
        assert waits.delays == []

    async def test_a_setup_failure_marks_the_instance_failed_without_raising(self) -> None:
        runner = ConnectorRunner(
            StaticLogConnector(),
            make_instance(config={"lines": "nope"}),
            sink=MemorySink(),
            cursors=MemoryCursorStore(),
        )
        await runner.run(asyncio.Event())
        assert runner.status.state is RunnerState.FAILED
        assert runner.status.last_error is not None
        assert "not valid" in runner.status.last_error

    async def test_an_unexpected_exception_is_retried_and_logged(
        self, waits: WaitRecorder, caplog: pytest.LogCaptureFixture
    ) -> None:
        stop = asyncio.Event()
        connector = ScriptedConnector([RuntimeError("weird"), result(1)], on_exhausted=stop.set)
        sink = RecordingSink()
        with caplog.at_level(logging.WARNING, logger="aegis_connector.runner"):
            await runner_for(connector, sink=sink).run(stop)
        assert len(sink.events) == 1
        assert any("unexpected error" in record.message for record in caplog.records)

    async def test_a_rate_limit_is_waited_out(self, waits: WaitRecorder) -> None:
        stop = asyncio.Event()
        connector = ScriptedConnector([RateLimitedError("slow down", retry_after=7.0)], on_exhausted=stop.set)
        await runner_for(connector).run(stop)
        assert waits.delays[0] == 7.0

    async def test_a_rate_limit_wait_is_capped_by_max_backoff(self, waits: WaitRecorder) -> None:
        stop = asyncio.Event()
        connector = ScriptedConnector(
            [RateLimitedError("slow down", retry_after=100.0)], on_exhausted=stop.set
        )
        await runner_for(connector, schedule={"maxBackoff": "10s"}).run(stop)
        assert waits.delays[0] == 10.0

    async def test_a_backlog_is_drained_without_waiting(self, waits: WaitRecorder) -> None:
        stop = asyncio.Event()
        connector = ScriptedConnector(
            [result(2, "a", has_more=True), result(2, "b", start=2, has_more=True), result(1, "c", start=4)],
            on_exhausted=stop.set,
        )
        sink = RecordingSink()
        await runner_for(connector, sink=sink, schedule={"interval": "3s"}).run(stop)
        assert waits.delays[:3] == [0.0, 0.0, 3.0]
        assert len(sink.events) == 5

    async def test_a_stop_request_interrupts_the_wait(self) -> None:
        stop = asyncio.Event()
        connector = ScriptedConnector([result(1)] * 3)
        runner = runner_for(connector, schedule={"interval": "30s"})
        asyncio.get_running_loop().call_later(0.05, stop.set)
        await asyncio.wait_for(runner.run(stop), timeout=3)
        assert runner.status.state is RunnerState.STOPPED
        assert runner.status.polls == 1

    async def test_cancellation_propagates(self) -> None:
        runner = runner_for(ScriptedConnector([result(1)] * 3), schedule={"interval": "30s"})
        task = asyncio.create_task(runner.run(asyncio.Event()))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


class TestTestConnectionAndClose:
    async def test_the_connection_test_runs_the_connectors_steps(self) -> None:
        report = await runner_for(StaticLogConnector()).test_connection()
        assert report.ok
        assert [s.name for s in report.steps] == ["configuration is loaded", "lines can be read"]

    async def test_a_bad_config_raises_before_the_test_runs(self) -> None:
        runner = ConnectorRunner(
            StaticLogConnector(),
            make_instance(config={"lines": 5}),
            sink=MemorySink(),
            cursors=MemoryCursorStore(),
        )
        with pytest.raises(ConfigError):
            await runner.test_connection()

    async def test_close_closes_the_connector_and_the_sink(self) -> None:
        connector = StaticLogConnector()
        sink = RecordingSink()
        await runner_for(connector, sink=sink).aclose()
        assert (connector.close_calls, sink.closed) == (1, 1)

    async def test_the_sink_is_closed_even_if_the_connector_fails_to_close(self) -> None:
        class BadClose(StaticLogConnector):
            async def aclose(self) -> None:
                raise RuntimeError("cannot close")

        sink = RecordingSink()
        with pytest.raises(RuntimeError, match="cannot close"):
            await runner_for(BadClose(), sink=sink).aclose()
        assert sink.closed == 1
