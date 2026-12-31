from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from aegis_connector import ConfigError, EventFactory, InstanceIdentity, SignalEvent

from aegis_connector_loki.cursor import CURSOR_VERSION, Cursor, Window, advance, plan_window

NS = 1_000_000_000
FACTORY = EventFactory(InstanceIdentity(id="demo", product="demo", environment="LOCAL_STACK"))
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def event(ts_ns: int, text: str = "x") -> tuple[int, SignalEvent]:
    moment = EPOCH + timedelta(microseconds=ts_ns // 1000)
    return ts_ns, FACTORY.log(time=moment, key=f"{ts_ns}|{text}", message=text)


def cursor(
    read_to: int, *, caught_up: bool = True, span: int = 0, seen: tuple[tuple[int, str], ...] = ()
) -> Cursor:
    return Cursor(read_to=read_to, caught_up=caught_up, span=span, seen=seen)


class TestCursorEncoding:
    def test_round_trip(self) -> None:
        original = cursor(5 * NS, caught_up=False, span=3 * NS, seen=((4 * NS, "id-a"), (5 * NS, "id-b")))
        assert Cursor.decode(original.encode()) == original

    def test_the_encoding_is_compact_json_with_a_version(self) -> None:
        document = json.loads(cursor(7, caught_up=False, span=9, seen=((3, "a"),)).encode())
        assert document == {"v": CURSOR_VERSION, "r": 7, "c": False, "p": 9, "s": [[3, "a"]]}

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "not json",
            "[]",
            "{}",
            '{"v":2}',
            '{"v":2,"r":"x","c":true,"p":0,"s":[]}',
            '{"v":2,"r":1,"c":true,"p":0,"s":[1]}',
        ],
    )
    def test_an_unreadable_cursor_is_a_config_error_with_a_hint(self, text: str) -> None:
        with pytest.raises(ConfigError) as caught:
            Cursor.decode(text)
        assert caught.value.hint is not None
        assert "cursor file" in caught.value.hint

    @pytest.mark.parametrize("version", [1, 3, 9])
    def test_another_version_is_refused_rather_than_guessed(self, version: int) -> None:
        with pytest.raises(ConfigError, match=f"version {version}"):
            Cursor.decode(f'{{"v":{version},"r":1,"c":true,"p":0,"s":[]}}')


class TestPlanWindow:
    NOW = 1_000 * NS

    def plan(self, current: Cursor | None, **overrides: int) -> Window | None:
        settings = {"now_ns": self.NOW, "lag_ns": 3 * NS, "overlap_ns": 10 * NS, "lookback_ns": 300 * NS}
        settings.update(overrides)
        return plan_window(current, **settings)

    def test_the_first_run_looks_back_from_now_minus_lag(self) -> None:
        assert self.plan(None) == Window(start_ns=997 * NS - 300 * NS, end_ns=997 * NS)

    def test_when_caught_up_the_overlap_before_the_cursor_is_requested_too(self) -> None:
        window = self.plan(cursor(990 * NS, caught_up=True))
        assert window == Window(start_ns=990 * NS, end_ns=997 * NS, overlap_start_ns=980 * NS)

    def test_while_working_off_a_backlog_there_is_no_overlap_and_the_last_span_is_the_first_guess(
        self,
    ) -> None:
        window = self.plan(cursor(900 * NS, caught_up=False, span=40 * NS))
        assert window == Window(
            start_ns=900 * NS, end_ns=997 * NS, overlap_start_ns=None, span_hint_ns=40 * NS
        )

    def test_a_zero_span_is_not_a_hint(self) -> None:
        window = self.plan(cursor(900 * NS, caught_up=False, span=0))
        assert window is not None
        assert window.span_hint_ns is None

    def test_a_caught_up_cursor_ignores_the_span_hint(self) -> None:
        window = self.plan(cursor(990 * NS, caught_up=True, span=40 * NS))
        assert window is not None
        assert window.span_hint_ns is None

    def test_there_is_nothing_to_read_when_the_start_is_not_before_the_end(self) -> None:
        assert self.plan(cursor(997 * NS)) is None
        assert self.plan(cursor(2_000 * NS, caught_up=False)) is None  # a line dated in the future

    def test_the_first_run_with_a_zero_lookback_has_nothing_to_read(self) -> None:
        assert self.plan(None, lookback_ns=0) is None

    def test_the_start_never_goes_below_zero(self) -> None:
        window = self.plan(None, now_ns=100 * NS, lookback_ns=10_000 * NS)
        assert window is not None
        assert window.start_ns == 0

    def test_an_overlap_larger_than_the_cursor_is_clamped_to_zero(self) -> None:
        window = self.plan(cursor(5 * NS), overlap_ns=10 * NS)
        assert window is not None
        assert window.overlap_start_ns == 0

    def test_no_overlap_is_requested_when_it_is_configured_to_zero(self) -> None:
        window = self.plan(cursor(990 * NS), overlap_ns=0)
        assert window is not None
        assert window.overlap_start_ns is None


class TestAdvance:
    def test_the_cursor_moves_to_the_end_of_what_was_read_completely(self) -> None:
        result = advance(
            None,
            covered_end=150 * NS,
            reached_end=False,
            span=50 * NS,
            items=[event(110 * NS, "a")],
            overlap_ns=10 * NS,
        )
        assert result.cursor.read_to == 150 * NS
        assert result.cursor.caught_up is False
        assert result.cursor.span == 50 * NS

    def test_reaching_the_end_marks_the_cursor_caught_up(self) -> None:
        result = advance(None, covered_end=200 * NS, reached_end=True, span=1, items=[], overlap_ns=10 * NS)
        assert result.cursor.caught_up is True
        assert result.new == []

    def test_the_cursor_never_moves_backwards(self) -> None:
        result = advance(
            cursor(180 * NS), covered_end=150 * NS, reached_end=False, span=1, items=[], overlap_ns=10 * NS
        )
        assert result.cursor.read_to == 180 * NS

    def test_lines_already_sent_are_dropped(self) -> None:
        old = event(195 * NS, "old")
        previous = cursor(200 * NS, seen=((old[0], old[1].id),))
        result = advance(
            previous,
            covered_end=210 * NS,
            reached_end=True,
            span=1,
            items=[old, event(205 * NS, "new")],
            overlap_ns=10 * NS,
        )
        assert [e.data["message"] for _, e in result.new] == ["new"]

    def test_the_same_line_twice_in_one_poll_is_published_once(self) -> None:
        line = event(150 * NS, "same")
        result = advance(
            None, covered_end=200 * NS, reached_end=True, span=1, items=[line, line], overlap_ns=10 * NS
        )
        assert len(result.new) == 1

    def test_order_is_kept(self) -> None:
        items = [event(110 * NS, "a"), event(120 * NS, "b"), event(130 * NS, "c")]
        result = advance(
            None, covered_end=200 * NS, reached_end=True, span=1, items=items, overlap_ns=10 * NS
        )
        assert [e.data["message"] for _, e in result.new] == ["a", "b", "c"]

    def test_a_late_arrival_inside_the_overlap_is_published_once(self) -> None:
        on_time = event(195 * NS, "on time")
        first = advance(
            None, covered_end=200 * NS, reached_end=True, span=1, items=[on_time], overlap_ns=10 * NS
        )
        assert first.cursor.read_to == 200 * NS  # so the next poll also re-reads from 190 s

        late = event(192 * NS, "late")  # older than the newest line we read, but only now in Loki
        second = advance(
            first.cursor,
            covered_end=202 * NS,
            reached_end=True,
            span=1,
            items=[late, on_time],
            overlap_ns=10 * NS,
        )
        assert [e.data["message"] for _, e in second.new] == ["late"]  # "on time" recognised, "late" new

        # The next poll re-reads from 192 s (202 - 10), which still contains both lines: nothing is new.
        third_window = plan_window(
            second.cursor, now_ns=210 * NS, lag_ns=3 * NS, overlap_ns=10 * NS, lookback_ns=0
        )
        assert third_window is not None
        assert third_window.overlap_start_ns == 192 * NS
        third = advance(
            second.cursor,
            covered_end=207 * NS,
            reached_end=True,
            span=1,
            items=[late, on_time],
            overlap_ns=10 * NS,
        )
        assert third.new == []

    def test_a_line_that_arrives_later_than_the_overlap_is_not_even_asked_for(self) -> None:
        """The documented limit: the re-read covers `overlap` before the end of what was last read."""
        first = advance(
            None,
            covered_end=200 * NS,
            reached_end=True,
            span=1,
            items=[event(195 * NS, "x")],
            overlap_ns=10 * NS,
        )
        window = plan_window(first.cursor, now_ns=213 * NS, lag_ns=3 * NS, overlap_ns=10 * NS, lookback_ns=0)
        assert window is not None
        assert window.overlap_start_ns == 190 * NS  # a line stamped 150 s would not be asked for

    def test_seen_ids_older_than_the_overlap_window_are_forgotten(self) -> None:
        ancient = event(100 * NS, "ancient")
        recent = event(195 * NS, "recent")
        previous = cursor(110 * NS, seen=((ancient[0], ancient[1].id),))
        result = advance(
            previous, covered_end=200 * NS, reached_end=True, span=1, items=[recent], overlap_ns=10 * NS
        )
        ids = {event_id for _, event_id in result.cursor.seen}
        assert recent[1].id in ids
        assert ancient[1].id not in ids  # before 200 s - 10 s

    def test_the_seen_set_is_sorted_so_the_encoding_is_stable(self) -> None:
        items = [event(198 * NS, "b"), event(195 * NS, "a")]
        result = advance(
            None, covered_end=200 * NS, reached_end=True, span=1, items=items, overlap_ns=10 * NS
        )
        timestamps = [ts for ts, _ in result.cursor.seen]
        assert timestamps == sorted(timestamps)
