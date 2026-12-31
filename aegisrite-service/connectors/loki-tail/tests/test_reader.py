from __future__ import annotations

import json
import random
from typing import Any, Literal

import pytest
from aegis_connector import ConfigError

from aegis_connector_loki.client import LogEntry
from aegis_connector_loki.cursor import Window
from aegis_connector_loki.reader import MIN_SPAN_NS, ReadResult, _raise_limit, read_window

from .fake_loki import NOW, NS, FakeLoki
from .test_client import client_for

Quirk = Literal["strict", "stream-priority"]
QUIRKS: list[Quirk] = ["strict", "stream-priority"]
START = NOW - 1_000 * NS
END = NOW


def key(entry: LogEntry) -> tuple[int, str, str]:
    return entry.ts_ns, entry.line, json.dumps(dict(entry.labels), sort_keys=True)


def truth(fake: FakeLoki, start: int, end: int) -> set[tuple[int, str, str]]:
    return {
        (ts, line, json.dumps(labels, sort_keys=True))
        for ts, line, labels in fake.entries
        if start <= ts < end and labels.get("app") == "demo"
    }


def fill(fake: FakeLoki, count: int, *, seed: int = 1, start: int = START, end: int = END) -> None:
    """Lines spread over three streams of very different sizes, like a busy service with quiet neighbours."""
    rng = random.Random(seed)  # noqa: S311 - reproducible test data
    for i in range(count):
        stream = rng.choices(["busy", "quiet", "rare"], weights=[80, 15, 5])[0]
        fake.add(rng.randint(start, end - 1), f"line {i}", app="demo", stream=stream)


async def read(
    fake: FakeLoki,
    window: Window | None = None,
    *,
    limit: int = 10,
    max_limit: int = 5000,
    max_queries: int = 200,
) -> ReadResult:
    return await read_window(
        client_for(fake),
        window or Window(start_ns=START, end_ns=END),
        limit=limit,
        max_limit=max_limit,
        max_queries=max_queries,
    )


class TestSteadyState:
    async def test_a_small_caught_up_window_is_one_complete_query(self) -> None:
        fake = FakeLoki()
        for i in range(3):
            fake.add(END - (10 - i) * NS, f"line {i}", app="demo")
        window = Window(start_ns=END - 5 * NS, end_ns=END, overlap_start_ns=END - 15 * NS)
        result = await read(fake, window)
        assert (result.queries, result.reached_end, result.covered_end) == (1, True, END)
        assert len(result.entries) == 3
        assert fake.query_requests()[0].url.params["start"] == str(END - 15 * NS)  # the overlap is included
        assert result.overlap_skipped is False

    async def test_an_overlap_denser_than_one_batch_is_still_read_completely_by_splitting_it(self) -> None:
        fake = FakeLoki()
        for i in range(8):  # eight lines inside the overlap, limit 5
            fake.add(END - 100 * NS + i * NS, f"overlap {i}", app="demo")
        for i in range(2):
            fake.add(END - 20 * NS + i * NS, f"new {i}", app="demo")
        window = Window(start_ns=END - 50 * NS, end_ns=END, overlap_start_ns=END - 150 * NS)
        result = await read(fake, window, limit=5)
        assert result.overlap_skipped is False
        assert result.reached_end is True
        assert sorted(entry.line for entry in result.entries) == sorted(
            [f"overlap {i}" for i in range(8)] + ["new 0", "new 1"]
        )

    async def test_when_the_budget_cannot_cover_the_overlap_it_says_so_and_still_reads_the_new_part(
        self,
    ) -> None:
        fake = FakeLoki()
        for i in range(60):  # a dense overlap that needs many queries
            fake.add(END - 150 * NS + i * NS, f"overlap {i}", app="demo")
        fake.add(END - 20 * NS, "new 0", app="demo")
        window = Window(start_ns=END - 50 * NS, end_ns=END, overlap_start_ns=END - 150 * NS)
        result = await read(fake, window, limit=3, max_queries=6)
        assert result.overlap_skipped is True
        assert result.reached_end is True
        assert "new 0" in {entry.line for entry in result.entries}


class TestSplittingADenseWindow:
    @pytest.mark.parametrize("quirk", QUIRKS)
    @pytest.mark.parametrize("seed", range(8))
    async def test_everything_is_read_exactly_once_however_the_server_truncates(
        self, quirk: Quirk, seed: int
    ) -> None:
        fake = FakeLoki(quirk=quirk)
        fill(fake, 120, seed=seed)
        result = await read(fake, limit=8)
        assert result.reached_end is True
        assert result.incomplete is False
        keys = [key(entry) for entry in result.entries]
        assert len(keys) == len(set(keys)), "no line may be read twice"
        assert set(keys) == truth(fake, START, END), "no line may be missed"
        assert result.queries > 1

    @pytest.mark.parametrize("quirk", QUIRKS)
    async def test_a_cut_short_response_is_never_used_to_decide_how_far_we_got(self, quirk: Quirk) -> None:
        """The failure that was seen on a real Loki: older lines of a busy stream missing from a full page."""
        fake = FakeLoki(quirk=quirk)
        for i in range(60):
            fake.add(START + i * NS, f"busy {i}", app="demo", stream="busy")
        for i in range(3):
            fake.add(END - 10 * NS + i, f"quiet {i}", app="demo", stream="quiet")
        result = await read(fake, limit=20)
        assert {entry.line for entry in result.entries} == {f"busy {i}" for i in range(60)} | {
            f"quiet {i}" for i in range(3)
        }


class TestTheQueryBudget:
    @pytest.mark.parametrize("quirk", QUIRKS)
    async def test_a_small_budget_completes_a_contiguous_prefix_and_later_polls_finish_the_rest(
        self, quirk: Quirk
    ) -> None:
        fake = FakeLoki(quirk=quirk)
        fill(fake, 200, seed=3)
        expected = truth(fake, START, END)
        seen: list[tuple[int, str, str]] = []
        start, hint = START, None
        polls = 0
        while start < END:
            polls += 1
            result = await read(
                fake, Window(start_ns=start, end_ns=END, span_hint_ns=hint), limit=10, max_queries=6
            )
            assert not result.stalled
            assert all(start <= entry.ts_ns < result.covered_end for entry in result.entries)
            seen += [key(entry) for entry in result.entries]
            start, hint = result.covered_end, result.span
            assert polls < 200, "no progress"
        assert len(seen) == len(set(seen))
        assert set(seen) == expected
        assert polls > 1

    async def test_a_budget_too_small_to_complete_any_window_stalls_and_asks_for_a_smaller_one(self) -> None:
        fake = FakeLoki()
        fill(fake, 100)
        result = await read(fake, limit=5, max_queries=1)
        assert result.stalled is True
        assert result.entries == []
        assert result.covered_end == START
        assert result.reached_end is False
        assert result.span == (END - START) // 2

    async def test_the_span_hint_sets_the_size_of_the_first_window(self) -> None:
        fake = FakeLoki()
        fake.add(START + 5 * NS, "x", app="demo")
        result = await read(fake, Window(start_ns=START, end_ns=END, span_hint_ns=100 * NS), limit=10)
        assert fake.query_requests()[0].url.params["end"] == str(START + 100 * NS)
        assert result.covered_end == START + 100 * NS
        assert result.reached_end is False

    async def test_a_sparse_window_doubles_the_next_span(self) -> None:
        fake = FakeLoki()
        fake.add(START + 5 * NS, "x", app="demo")
        result = await read(fake, Window(start_ns=START, end_ns=END, span_hint_ns=100 * NS), limit=10)
        assert result.span == 200 * NS

    async def test_a_dense_window_keeps_its_span(self) -> None:
        fake = FakeLoki()
        for i in range(9):  # 9 of 10: not sparse
            fake.add(START + i * NS, f"l{i}", app="demo")
        result = await read(fake, Window(start_ns=START, end_ns=END, span_hint_ns=100 * NS), limit=10)
        assert result.span == 100 * NS


class TestManyLinesOnOneTimestamp:
    async def test_the_limit_is_raised_until_they_all_fit(self) -> None:
        fake = FakeLoki()
        stamp = START + 500 * NS
        for i in range(12):
            fake.add(stamp, f"same {i}", app="demo", seq=str(i))
        result = await read(fake, limit=4)
        assert sorted(entry.line for entry in result.entries) == sorted(f"same {i}" for i in range(12))
        assert result.incomplete is False
        limits = {int(r.url.params["limit"]) for r in fake.query_requests()}
        assert {4, 8, 16} <= limits

    async def test_more_than_the_largest_limit_is_reported_as_possibly_incomplete(self) -> None:
        fake = FakeLoki()
        stamp = START + 500 * NS
        for i in range(12):
            fake.add(stamp, f"same {i}", app="demo", seq=str(i))
        result = await read(fake, limit=4, max_limit=8)
        assert result.incomplete is True
        assert len(result.entries) == 8
        assert result.reached_end is True  # it still moves on rather than looping forever

    async def test_a_window_no_wider_than_a_millisecond_is_never_split_further(self) -> None:
        fake = FakeLoki()
        for i in range(6):
            fake.add(START, f"same {i}", app="demo", seq=str(i))
        window = Window(start_ns=START, end_ns=START + MIN_SPAN_NS)
        result = await read(fake, window, limit=3)
        assert len(result.entries) == 6
        assert fake.query_requests()[0].url.params["end"] == str(START + MIN_SPAN_NS)


class Refusing:
    """A client whose Loki refuses any limit above ``ceiling``."""

    def __init__(self, ceiling: int, lines: int) -> None:
        self.ceiling = ceiling
        self.lines = lines
        self.limits: list[int] = []

    async def query_range(self, *, start_ns: int, end_ns: int, limit: int, direction: Any) -> list[LogEntry]:
        self.limits.append(limit)
        if limit > self.ceiling:
            raise ConfigError("max entries limit per query exceeded")
        return [LogEntry(start_ns, f"l{i}", {"app": "demo"}) for i in range(min(limit, self.lines))]


class TestRaisingTheLimit:
    async def test_a_loki_that_refuses_the_bigger_limit_leaves_the_read_flagged_incomplete(self) -> None:
        client = Refusing(ceiling=4, lines=100)
        entries = [LogEntry(1, f"l{i}", {}) for i in range(4)]
        kept, extra, cut_short = await _raise_limit(client, 0, 10, 4, 5000, entries)
        assert kept == entries
        assert cut_short is True
        assert extra == 1
        assert client.limits == [8]

    async def test_nothing_is_raised_when_the_limit_is_already_the_maximum(self) -> None:
        client = Refusing(ceiling=10, lines=100)
        entries = [LogEntry(1, f"l{i}", {}) for i in range(8)]
        kept, extra, cut_short = await _raise_limit(client, 0, 10, 8, 8, entries)
        assert (kept, extra, cut_short) == (entries, 0, True)
        assert client.limits == []

    async def test_it_stops_as_soon_as_everything_fits(self) -> None:
        client = Refusing(ceiling=5000, lines=6)
        entries = [LogEntry(1, f"l{i}", {}) for i in range(4)]
        kept, extra, cut_short = await _raise_limit(client, 0, 10, 4, 5000, entries)
        assert len(kept) == 6
        assert cut_short is False
        assert extra == 1
