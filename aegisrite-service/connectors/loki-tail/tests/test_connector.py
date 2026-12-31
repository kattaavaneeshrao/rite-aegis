from __future__ import annotations

import logging
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from aegis_connector import (
    AuthError,
    ConfigError,
    ConnectorRunner,
    FileCursorStore,
    HealthState,
    InstanceIdentity,
    MemoryCursorStore,
    MemorySink,
    SourceUnavailableError,
    StepStatus,
    with_defaults,
)
from aegis_connector.events import EventType
from aegis_connector.instance import parse_instance

from aegis_connector_loki import LokiTailConnector
from aegis_connector_loki import connector as connector_module
from aegis_connector_loki.client import LogEntry
from aegis_connector_loki.cursor import Cursor

from .fake_loki import NOW, NS, FakeLoki

MANIFEST = LokiTailConnector.describe()
IDENTITY = InstanceIdentity(id="ritesync-loki", product="ritesync", environment="LOCAL_STACK")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class Clock:
    def __init__(self, now: int = NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += int(seconds * NS)


async def connect(
    fake: FakeLoki,
    clock: Clock | None = None,
    secrets: dict[str, str] | None = None,
    **config: Any,
) -> LokiTailConnector:
    connector = LokiTailConnector(transport=fake.transport(), clock=clock or Clock())
    document = with_defaults(MANIFEST, {"url": "http://loki.test", "selector": '{app="demo"}', **config})
    await connector.configure(document, secrets or {}, IDENTITY)
    return connector


def messages(events: Any) -> list[str]:
    return [str(event.data["message"]) for event in events]


class TestConfigure:
    async def test_a_bad_credential_combination_is_a_config_error(self) -> None:
        connector = LokiTailConnector(transport=FakeLoki().transport())
        document = with_defaults(MANIFEST, {"url": "http://loki.test", "selector": "{}", "auth": "bearer"})
        with pytest.raises(ConfigError, match="token"):
            await connector.configure(document, {}, IDENTITY)

    async def test_polling_before_configure_is_a_config_error(self) -> None:
        with pytest.raises(ConfigError, match="not been configured"):
            await LokiTailConnector().poll(None)

    async def test_close_can_be_called_twice_and_before_configure(self) -> None:
        connector = await connect(FakeLoki())
        await connector.aclose()
        await connector.aclose()
        await LokiTailConnector().aclose()


class TestFirstPoll:
    async def test_it_asks_for_the_lookback_window_ending_a_little_before_now(self) -> None:
        fake = FakeLoki()
        connector = await connect(fake)
        await connector.poll(None)
        params = fake.query_requests()[0].url.params
        end = NOW - 3 * NS
        assert params["end"] == str(end)
        assert params["start"] == str(end - 300 * NS)
        assert params["limit"] == "1000"
        assert params["direction"] == "forward"
        assert params["query"] == '{app="demo"}'

    async def test_a_line_becomes_a_log_event_for_the_instance(self) -> None:
        fake = FakeLoki()
        ts = NOW - 60 * NS + 123_456_789
        fake.add(ts, "extraction failed", app="demo", env="LOCAL_STACK")
        result = await (await connect(fake)).poll(None)
        (event,) = result.events
        assert event.type is EventType.LOG
        assert (event.source, event.product, event.environment) == (
            "connector/ritesync-loki",
            "ritesync",
            "LOCAL_STACK",
        )
        assert event.data == {
            "message": "extraction failed",
            "labels": {"app": "demo", "env": "LOCAL_STACK"},
            "ts_ns": str(ts),
        }
        assert event.time == EPOCH + timedelta(microseconds=ts // 1000)

    async def test_the_same_record_gives_the_same_id_from_another_connector(self) -> None:
        def build() -> FakeLoki:
            fake = FakeLoki()
            fake.add(NOW - 60 * NS, "same line")
            return fake

        first = await (await connect(build())).poll(None)
        second = await (await connect(build())).poll(None)
        assert [e.id for e in first.events] == [e.id for e in second.events]

    async def test_different_streams_with_the_same_text_and_time_get_different_ids(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 60 * NS, "same", app="demo", env="a")
        fake.add(NOW - 60 * NS, "same", app="demo", env="b")
        result = await (await connect(fake)).poll(None)
        assert len({e.id for e in result.events}) == 2

    async def test_streams_are_merged_in_time_order_with_a_stable_tiebreak(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 50 * NS, "late", app="demo", env="a")
        fake.add(NOW - 60 * NS, "tie-b", app="demo", env="b")
        fake.add(NOW - 60 * NS, "tie-a", app="demo", env="a")
        result = await (await connect(fake)).poll(None)
        assert messages(result.events) == ["tie-a", "tie-b", "late"]

    async def test_the_cursor_moves_to_the_end_of_the_window_when_everything_was_read(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 60 * NS, "x")
        result = await (await connect(fake)).poll(None)
        assert result.has_more is False
        assert result.next_cursor is not None
        decoded = Cursor.decode(result.next_cursor)
        assert (decoded.read_to, decoded.caught_up) == (NOW - 3 * NS, True)

    async def test_a_quiet_source_still_moves_the_cursor_forward(self) -> None:
        clock = Clock()
        connector = await connect(FakeLoki(), clock)
        first = await connector.poll(None)
        clock.advance(600)
        second = await connector.poll(first.next_cursor)
        assert first.events == [] == second.events
        assert second.next_cursor is not None
        assert Cursor.decode(second.next_cursor).read_to == clock.now - 3 * NS

    async def test_lines_outside_the_selector_are_not_returned(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 60 * NS, "mine", app="demo")
        fake.add(NOW - 60 * NS, "theirs", app="other")
        assert messages((await (await connect(fake)).poll(None)).events) == ["mine"]


class TestFollowing:
    async def test_the_next_poll_rereads_only_the_overlap_and_repeats_nothing(self) -> None:
        clock = Clock()
        fake = FakeLoki()
        fake.add(NOW - 20 * NS, "one")
        connector = await connect(fake, clock)
        first = await connector.poll(None)
        clock.advance(5)
        fake.add(NOW + 1 * NS, "two")
        second = await connector.poll(first.next_cursor)
        assert messages(first.events) == ["one"]
        assert messages(second.events) == ["two"]
        params = fake.query_requests()[1].url.params
        assert params["start"] == str((NOW - 3 * NS) - 10 * NS)  # the previous end minus the overlap

    async def test_a_line_that_reaches_loki_late_but_within_the_overlap_is_delivered_once(self) -> None:
        clock = Clock()
        fake = FakeLoki()
        fake.add(NOW - 5 * NS, "on time")
        connector = await connect(fake, clock)
        first = await connector.poll(None)
        clock.advance(2)
        fake.add(NOW - 4 * NS, "late")  # stamped earlier than what we already read, arrived afterwards
        second = await connector.poll(first.next_cursor)
        third = await connector.poll(second.next_cursor)
        assert messages(first.events) == ["on time"]
        assert messages(second.events) == ["late"]
        assert third.events == []

    async def test_a_line_later_than_the_overlap_is_missed_which_is_the_documented_limit(self) -> None:
        clock = Clock()
        fake = FakeLoki()
        fake.add(NOW - 5 * NS, "on time")
        connector = await connect(fake, clock)
        first = await connector.poll(None)
        clock.advance(2)
        fake.add(NOW - 20 * NS, "far too late")  # 17 s before the end of what we read, overlap is 10 s
        second = await connector.poll(first.next_cursor)
        assert second.events == []

    async def test_a_restart_with_the_saved_cursor_repeats_nothing(self) -> None:
        clock = Clock()
        fake = FakeLoki()
        fake.add(NOW - 30 * NS, "a")
        fake.add(NOW - 20 * NS, "b")
        first = await (await connect(fake, clock)).poll(None)
        clock.advance(4)
        restarted = await connect(fake, clock)  # a brand-new connector object, as after a restart
        second = await restarted.poll(first.next_cursor)
        assert messages(first.events) == ["a", "b"]
        assert second.events == []

    async def test_nothing_is_requested_when_the_cursor_is_ahead_of_the_clock(self) -> None:
        fake = FakeLoki()
        connector = await connect(fake)
        ahead = Cursor(read_to=NOW + 100 * NS, caught_up=False, span=0, seen=()).encode()
        result = await connector.poll(ahead)
        assert result.events == []
        assert result.next_cursor is None
        assert fake.query_requests() == []

    @pytest.mark.parametrize("bad", ["garbage", "{}", '{"v":9,"r":1,"c":true,"p":0,"s":[]}'])
    async def test_an_unreadable_cursor_is_a_config_error(self, bad: str) -> None:
        with pytest.raises(ConfigError, match="cursor"):
            await (await connect(FakeLoki())).poll(bad)


class TestWorkingOffABacklog:
    @pytest.mark.parametrize("quirk", ["strict", "stream-priority"])
    async def test_a_backlog_is_read_over_several_polls_without_loss_or_repeats(self, quirk: str) -> None:
        fake = FakeLoki(quirk=quirk)  # type: ignore[arg-type]
        for i in range(60):
            fake.add(NOW - (200 - i) * NS, f"line {i:02d}", app="demo", stream="busy" if i % 5 else "quiet")
        connector = await connect(fake, batchLimit=5, maxQueriesPerPoll=3)
        delivered: list[str] = []
        flags: list[bool] = []
        cursor: str | None = None
        for _ in range(200):
            before = len(fake.query_requests())
            result = await connector.poll(cursor)
            assert len(fake.query_requests()) - before <= 3, "a poll must stay within its query budget"
            delivered += messages(result.events)
            flags.append(result.has_more)
            cursor = result.next_cursor or cursor
            if not result.has_more:
                break
        assert sorted(delivered) == [f"line {i:02d}" for i in range(60)]
        assert len(flags) > 3  # it really took several polls
        assert flags[-1] is False
        assert all(flags[:-1])

    async def test_each_poll_returns_an_unbroken_stretch_of_time_in_order(self) -> None:
        fake = FakeLoki()
        for i in range(40):
            fake.add(NOW - (100 - i) * NS, f"line {i:02d}", app="demo")
        connector = await connect(fake, batchLimit=4, maxQueriesPerPoll=3)
        cursor: str | None = None
        last_seen = -1
        for _ in range(100):
            result = await connector.poll(cursor)
            numbers = [int(m.split()[1]) for m in messages(result.events)]
            assert numbers == sorted(numbers)
            assert all(n > last_seen for n in numbers), "a later poll must not return earlier lines"
            last_seen = max(numbers, default=last_seen)
            cursor = result.next_cursor or cursor
            if not result.has_more:
                break
        assert last_seen == 39

    async def test_the_cursor_remembers_how_big_a_stretch_worked_so_the_next_poll_starts_there(self) -> None:
        fake = FakeLoki()
        for i in range(60):
            fake.add(NOW - (200 - i) * NS, f"line {i}", app="demo")
        connector = await connect(fake, batchLimit=5, maxQueriesPerPoll=3)
        first = await connector.poll(None)
        assert first.next_cursor is not None
        saved = Cursor.decode(first.next_cursor)
        assert (saved.caught_up, saved.span > 0) == (False, True)
        queries_before = len(fake.query_requests())
        await connector.poll(first.next_cursor)
        first_query_of_second_poll = fake.query_requests()[queries_before]
        assert int(first_query_of_second_poll.url.params["start"]) == saved.read_to
        assert int(first_query_of_second_poll.url.params["end"]) <= saved.read_to + saved.span

    @pytest.mark.parametrize("quirk", ["strict", "stream-priority"])
    async def test_the_busy_stream_and_the_quiet_one_are_both_delivered_in_full(self, quirk: str) -> None:
        """The failure seen on a real Loki: a full page skipped older lines of the busy stream."""
        fake = FakeLoki(quirk=quirk)  # type: ignore[arg-type]
        for i in range(90):
            fake.add(NOW - (250 - i) * NS, f"busy {i}", app="demo", stream="busy")
        for i in range(4):
            fake.add(NOW - (20 + i) * NS, f"quiet {i}", app="demo", stream="quiet")
        connector = await connect(fake, batchLimit=12)
        delivered: list[str] = []
        cursor: str | None = None
        for _ in range(100):
            result = await connector.poll(cursor)
            delivered += messages(result.events)
            cursor = result.next_cursor or cursor
            if not result.has_more:
                break
        assert sorted(delivered) == sorted(
            [f"busy {i}" for i in range(90)] + [f"quiet {i}" for i in range(4)]
        )


class TestManyLinesOnOneTimestamp:
    async def test_more_lines_than_the_limit_on_one_timestamp_are_all_delivered(self) -> None:
        """Apps with one-second timestamp resolution can put thousands of lines on one timestamp."""
        fake = FakeLoki()
        for i in range(25):
            fake.add(NOW - 30 * NS, f"same second {i:02d}", app="demo", seq=str(i))
        connector = await connect(fake, batchLimit=4)
        result = await connector.poll(None)
        assert sorted(messages(result.events)) == [f"same second {i:02d}" for i in range(25)]
        assert result.has_more is False
        assert {4, 8, 16, 32} <= {int(r.url.params["limit"]) for r in fake.query_requests()}

    async def test_more_than_the_largest_allowed_limit_is_delivered_up_to_that_limit_with_a_warning(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(connector_module, "MAX_BATCH_LIMIT", 8)
        fake = FakeLoki()
        for i in range(20):
            fake.add(NOW - 30 * NS, f"same second {i:02d}", app="demo", seq=str(i))
        connector = await connect(fake, batchLimit=2)
        with caplog.at_level(logging.WARNING, logger="aegis_connector_loki"):
            result = await connector.poll(None)
        assert len(result.events) == 8
        assert result.has_more is False  # it moves on instead of looping forever
        assert any("may have been lost" in record.message for record in caplog.records)

    async def test_a_loki_that_refuses_the_bigger_limit_is_handled_the_same_way(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake = FakeLoki(max_limit=4)
        for i in range(10):
            fake.add(NOW - 30 * NS, f"same second {i}", app="demo", seq=str(i))
        connector = await connect(fake, batchLimit=2)
        with caplog.at_level(logging.WARNING, logger="aegis_connector_loki"):
            result = await connector.poll(None)
        assert len(result.events) == 4
        assert any("may have been lost" in record.message for record in caplog.records)


class TestDenseOverlap:
    async def test_a_late_line_is_still_caught_when_the_overlap_holds_more_than_one_batch(self) -> None:
        clock = Clock()
        fake = FakeLoki()
        for i in range(30):  # far more than batchLimit inside the 10 s overlap
            fake.add(NOW - 12 * NS + i * 100_000_000, f"dense {i}", app="demo")
        connector = await connect(fake, clock, batchLimit=5)
        first = await connector.poll(None)
        assert len(first.events) == 30
        clock.advance(4)
        fake.add(NOW - 6 * NS + 1, "late", app="demo")  # stamped inside the overlap, arrives afterwards
        second = await connector.poll(first.next_cursor)
        assert messages(second.events) == ["late"]

    async def test_when_the_budget_cannot_cover_the_overlap_it_warns_once_and_carries_on(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        clock = Clock()
        fake = FakeLoki()
        for i in range(200):
            fake.add(NOW - 12 * NS + i * 40_000_000, f"dense {i}", app="demo")
        connector = await connect(fake, clock, batchLimit=3, maxQueriesPerPoll=4)
        cursor: str | None = None
        for _ in range(200):
            result = await connector.poll(cursor)
            cursor = result.next_cursor or cursor
            if not result.has_more:
                break
        clock.advance(4)
        with caplog.at_level(logging.WARNING, logger="aegis_connector_loki"):
            await connector.poll(cursor)
            await connector.poll(cursor)
        warnings = [r for r in caplog.records if "overlap" in r.message]
        assert len(warnings) == 1  # said once, not on every poll


class TestFailures:
    async def test_a_server_error_is_raised_for_the_runner_to_retry_and_counted_for_health(self) -> None:
        fake = FakeLoki()
        connector = await connect(fake)
        fake.script.append(httpx.Response(503, text="overloaded"))
        with pytest.raises(SourceUnavailableError):
            await connector.poll(None)
        health = await connector.health()
        assert health.state is HealthState.DEGRADED
        assert "503" in health.detail
        await connector.poll(None)
        assert (await connector.health()).state is HealthState.HEALTHY

    async def test_a_cursor_is_not_advanced_by_a_failed_poll(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 30 * NS, "x")
        connector = await connect(fake)
        fake.script.append(httpx.ConnectError("refused"))
        with pytest.raises(SourceUnavailableError):
            await connector.poll(None)
        again = await connector.poll(None)
        assert messages(again.events) == ["x"]


class TestConnectionTest:
    async def run(
        self,
        fake: FakeLoki,
        clock: Clock | None = None,
        secrets: dict[str, str] | None = None,
        **config: Any,
    ) -> Any:
        return await (await connect(fake, clock, secrets, **config)).test()

    def statuses(self, report: Any) -> list[StepStatus]:
        return [step.status for step in report.steps]

    async def test_a_healthy_source_passes_every_step(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 30 * NS, "x", app="demo", env="a")
        report = await self.run(fake)
        assert report.ok
        assert self.statuses(report) == [StepStatus.OK] * 3
        assert [s.name for s in report.steps] == [
            "reach Loki and log in",
            "selector matches logs",
            "logs are recent",
        ]
        assert "Loki knows 2 label(s)" in report.steps[0].detail

    async def test_an_unreachable_server_fails_the_first_step_and_skips_the_rest(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.ConnectError("refused"))
        report = await self.run(fake)
        assert not report.ok
        assert self.statuses(report)[0] is StepStatus.FAIL
        assert set(self.statuses(report)[1:]) == {StepStatus.SKIPPED}
        assert report.steps[0].hint is not None

    async def test_ready_is_never_called_so_a_gateway_without_it_passes(self) -> None:
        fake = FakeLoki()  # like a gateway: anything but /loki/api/* is a 404
        fake.add(NOW - 30 * NS, "x")
        report = await self.run(fake)
        assert report.ok
        assert self.statuses(report) == [StepStatus.OK] * 3
        assert {r.url.path for r in fake.requests} == {"/loki/api/v1/labels", "/loki/api/v1/query_range"}

    async def test_wrong_credentials_fail_with_a_hint_about_the_tenant(self) -> None:
        report = await self.run(FakeLoki(tenant="ritesync"))
        assert not report.ok
        step = report.first_failure
        assert step is not None
        assert step.name == "reach Loki and log in"
        assert step.hint is not None
        assert "tenant" in step.hint

    async def test_a_wrong_password_fails_on_lokis_401(self) -> None:
        fake = FakeLoki(basic=("aegis", "right"))
        fake.add(NOW - 30 * NS, "x")
        wrong = await self.run(fake, secrets={"username": "aegis", "password": "wrong"}, auth="basic")
        step = wrong.first_failure
        assert step is not None
        assert step.name == "reach Loki and log in"
        assert "HTTP 401" in step.detail
        right = await self.run(fake, secrets={"username": "aegis", "password": "right"}, auth="basic")
        assert right.ok

    async def test_the_right_tenant_passes(self) -> None:
        fake = FakeLoki(tenant="ritesync")
        fake.add(NOW - 30 * NS, "x")
        assert (await self.run(fake, tenant="ritesync")).ok

    async def test_a_selector_lokis_parser_rejects_fails_with_lokis_message(self) -> None:
        fake = FakeLoki()
        fake.script += [
            httpx.Response(200, json={"status": "success", "data": ["app"]}),
            httpx.Response(400, text="parse error at line 1, col 6: unexpected IDENTIFIER"),
        ]
        report = await self.run(fake)
        step = report.first_failure
        assert step is not None
        assert step.name == "selector matches logs"
        assert "parse error at line 1" in step.detail

    async def test_a_selector_matching_nothing_warns_and_lists_the_labels_loki_knows(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 30 * NS, "x", app="other", env="prod")
        report = await self.run(fake)
        assert report.ok
        step = report.steps[1]
        assert step.status is StepStatus.WARN
        assert "no lines matched" in step.detail
        assert "app, env" in step.detail
        assert report.steps[2].detail == "not checked: no lines matched"

    async def test_old_lines_warn_that_the_log_shipper_may_have_stopped(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 200 * NS, "old")
        report = await self.run(fake, firstRunLookback="1h", staleAfter="2m")
        step = report.steps[2]
        assert step.status is StepStatus.WARN
        assert "3 min old" in step.detail
        assert "shipper" in step.detail

    async def test_recent_lines_are_reported_with_their_age(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 20 * NS, "fresh")
        assert "20 s old" in (await self.run(fake)).steps[2].detail

    async def test_turning_tls_verification_off_is_flagged(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 20 * NS, "x")
        report = await self.run(fake, url="https://loki.test", tls={"verify": False})
        assert report.steps[0].status is StepStatus.WARN
        assert "TLS verification is OFF" in report.steps[0].detail

    async def test_the_test_runs_again_from_scratch(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 20 * NS, "x")
        connector = await connect(fake)
        first = await connector.test()
        second = await connector.test()
        assert first.model_dump(exclude={"steps": {"__all__": {"duration_ms"}}}) == second.model_dump(
            exclude={"steps": {"__all__": {"duration_ms"}}}
        )


class TestHealth:
    async def test_an_unconfigured_connector_is_down(self) -> None:
        assert (await LokiTailConnector().health()).state is HealthState.DOWN

    async def test_a_loki_that_answers_its_api_is_healthy_without_ready(self) -> None:
        fake = FakeLoki()
        health = await (await connect(fake)).health()
        assert health.state is HealthState.HEALTHY
        assert [r.url.path for r in fake.requests] == ["/loki/api/v1/labels"]

    async def test_refused_credentials_are_down(self) -> None:
        health = await (await connect(FakeLoki(token="right"))).health()
        assert health.state is HealthState.DOWN
        assert "401" in health.detail

    async def test_an_unreachable_server_is_down(self) -> None:
        fake = FakeLoki()
        connector = await connect(fake)
        fake.script.append(httpx.ConnectError("refused"))
        health = await connector.health()
        assert health.state is HealthState.DOWN
        assert "could not connect" in health.detail


class TestWithTheRunner:
    """The connector driven by the SDK runner, as it will run in production."""

    def instance(self) -> Any:
        return parse_instance(
            {
                "apiVersion": "aegis/v1",
                "kind": "ConnectorInstance",
                "metadata": {"id": "ritesync-loki", "product": "ritesync", "environment": "LOCAL_STACK"},
                "spec": {
                    "type": "loki-tail",
                    "config": {"url": "http://loki.test", "selector": '{app="demo"}'},
                },
            }
        )

    async def test_a_restart_with_a_file_cursor_resumes_without_duplicates(self, tmp_path: Path) -> None:
        fake = FakeLoki()
        clock = Clock()
        for i in range(30):
            fake.add(NOW - (60 - i) * NS, f"line {i}")
        sink = MemorySink()
        store = FileCursorStore(tmp_path)

        async def run_once(runner: ConnectorRunner) -> None:
            while (await runner.poll_once()).has_more:
                pass

        first = ConnectorRunner(
            LokiTailConnector(transport=fake.transport(), clock=clock),
            self.instance(),
            sink=sink,
            cursors=store,
        )
        await run_once(first)
        assert len(sink.events) == 30

        clock.advance(10)
        for i in range(5):
            fake.add(NOW + i * NS, f"new {i}")
        await run_once(first)
        assert len(sink.events) == 35

        restarted = ConnectorRunner(
            LokiTailConnector(transport=fake.transport(), clock=clock),
            self.instance(),
            sink=sink,
            cursors=store,
        )
        await run_once(restarted)
        assert len(sink.events) == 35  # nothing repeated after the restart

        fake.add(NOW + 6 * NS, "after restart")
        clock.advance(5)
        await run_once(restarted)
        assert len(sink.events) == 36
        assert len({e.id for e in sink.events}) == 36

    async def test_events_pass_the_runners_identity_check(self) -> None:
        fake = FakeLoki()
        fake.add(NOW - 30 * NS, "x")
        sink = MemorySink()
        runner = ConnectorRunner(
            LokiTailConnector(transport=fake.transport(), clock=Clock()),
            self.instance(),
            sink=sink,
            cursors=MemoryCursorStore(),
        )
        await runner.poll_once()
        assert [e.product for e in sink.events] == ["ritesync"]

    async def test_a_wrong_credential_stops_the_instance_instead_of_retrying_forever(self) -> None:
        import asyncio

        fake = FakeLoki(tenant="ritesync")
        runner = ConnectorRunner(
            LokiTailConnector(transport=fake.transport(), clock=Clock()),
            self.instance(),
            sink=MemorySink(),
            cursors=MemoryCursorStore(),
        )
        await runner.run(asyncio.Event())
        assert runner.status.state.value == "failed"
        assert runner.status.last_error is not None
        assert "rejected" in runner.status.last_error

    async def test_auth_errors_are_permanent(self) -> None:
        with pytest.raises(AuthError):
            await (await connect(FakeLoki(tenant="ritesync"))).poll(None)


class TestEveryLineExactlyOnce:
    """Seeded simulations: random lines on coarse timestamps across streams, some arriving late, tiny batches.

    Run against both a tidy Loki and one that truncates the way a real product Loki was seen to.
    """

    async def _simulate(self, seed: int, quirk: str, *, late: bool, budget: int) -> None:
        rng = random.Random(seed)  # noqa: S311 - a reproducible test, not security
        clock = Clock()
        fake = FakeLoki(quirk=quirk)  # type: ignore[arg-type]
        connector = await connect(fake, clock, batchLimit=rng.choice([2, 3, 5, 8]), maxQueriesPerPoll=budget)
        delivered: list[str] = []
        cursor: str | None = None
        counter = 0

        async def drain() -> None:
            nonlocal cursor
            for _ in range(2000):
                result = await connector.poll(cursor)
                delivered.extend(event.id for event in result.events)
                if result.next_cursor is not None:
                    cursor = result.next_cursor
                if not result.has_more:
                    return
            raise AssertionError("never finished draining")

        previous_end = clock.now - 3 * NS
        for _ in range(rng.randint(5, 20)):
            clock.advance(rng.uniform(1, 6))
            end = clock.now - 3 * NS
            for _ in range(rng.randint(0, 12)):
                counter += 1
                is_late = late and rng.random() < 0.25
                low = previous_end - 5 * NS if is_late else previous_end
                ts = rng.randint(max(low, 1), end - 1)
                if rng.random() < 0.7:
                    rounded = (ts // NS) * NS  # coarse, one-second timestamps: many lines share one
                    if rounded >= max(low, 1):  # never round a new line back before the cursor
                        ts = rounded
                fake.add(ts, f"line {counter}", app="demo", stream=str(rng.randint(0, 2)))
            previous_end = end
            await drain()

        clock.advance(30)
        await drain()

        expected = {
            connector_module.LokiTailConnector._event(
                connector._events,  # type: ignore[arg-type]
                LogEntry(ts, line, labels),
            ).id
            for ts, line, labels in fake.entries
        }
        assert len(delivered) == len(set(delivered)), "no line may be delivered twice"
        assert set(delivered) == expected, "no line may be missed"

    @pytest.mark.parametrize("quirk", ["strict", "stream-priority"])
    @pytest.mark.parametrize("seed", range(15))
    async def test_lines_arriving_late_inside_the_overlap_are_still_delivered_once(
        self, seed: int, quirk: str
    ) -> None:
        await self._simulate(seed, quirk, late=True, budget=500)

    @pytest.mark.parametrize("quirk", ["strict", "stream-priority"])
    @pytest.mark.parametrize("seed", range(15))
    async def test_a_tiny_query_budget_slows_things_down_but_loses_nothing(
        self, seed: int, quirk: str
    ) -> None:
        await self._simulate(seed, quirk, late=False, budget=3)
