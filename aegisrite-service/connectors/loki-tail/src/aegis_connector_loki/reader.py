"""Reading one poll's window from Loki completely, whatever the density of the logs.

See ``cursor.py`` for the rule this implements: a response is only trusted if it was **not** cut short by the
limit. When it was, the window is split in half and each half is read in turn, left to right, so that the part
that was completed is always one contiguous stretch starting at the beginning of the window.

A poll reads two stretches, in this order:

1. **The overlap** (only when caught up): the time just before the cursor, re-read to catch lines that reached
   Loki late. Usually one query, together with the new part. If that is cut short, the overlap is read on its
   own with at most half of the query budget.
2. **The new part**: from the cursor towards ``now - lag``.

The work per poll is bounded by ``max_queries``. If the budget runs out, the poll returns the new-part stretch
it completed and the next poll continues from there; the cursor records how long that stretch was, so the next
attempt starts at about the right size instead of rediscovering it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

from aegis_connector import ConfigError

from aegis_connector_loki.client import LogEntry
from aegis_connector_loki.cursor import Window

MIN_SPAN_NS = 1_000_000
"""One millisecond. A window this small that is still cut short holds many lines on (nearly) one timestamp;
splitting further cannot separate them, so the limit is raised instead."""


class Queryable(Protocol):
    async def query_range(
        self, *, start_ns: int, end_ns: int, limit: int, direction: Literal["forward", "backward"]
    ) -> list[LogEntry]: ...


@dataclass(frozen=True, slots=True)
class ReadResult:
    entries: list[LogEntry]
    covered_end: int
    """Everything in ``[window.start_ns, covered_end)`` was read completely."""

    reached_end: bool
    span: int
    """How long the completed new-part stretch is, for the next poll's first guess."""

    queries: int
    overlap_skipped: bool = False
    """The overlap could not be read completely within the budget, so late arrivals may be missed."""

    incomplete: bool = False
    """A window of about a millisecond still held more lines than the largest limit; some may be lost."""

    stalled: bool = False
    """The query budget ran out before any new-part window was completed."""


@dataclass(frozen=True, slots=True)
class _Scan:
    entries: list[LogEntry]
    covered_end: int
    queries: int
    incomplete: bool


async def _scan(client: Queryable, start: int, end: int, *, limit: int, max_limit: int, budget: int) -> _Scan:
    """Read ``[start, end)`` left to right, splitting cut-short windows; stops when the budget is used up."""
    pending: list[tuple[int, int]] = [(start, end)]
    collected: list[LogEntry] = []
    covered = start
    queries = 0
    incomplete = False
    while pending and queries < budget:
        left, right = pending.pop()
        queries += 1
        entries = await client.query_range(start_ns=left, end_ns=right, limit=limit, direction="forward")
        if len(entries) >= limit:
            if right - left > MIN_SPAN_NS and right - left >= 2:
                middle = left + (right - left) // 2
                pending.append((middle, right))
                pending.append((left, middle))
                continue
            entries, extra, cut_short = await _raise_limit(client, left, right, limit, max_limit, entries)
            queries += extra
            incomplete = incomplete or cut_short
        collected.extend(entries)
        covered = right
    return _Scan(entries=collected, covered_end=covered, queries=queries, incomplete=incomplete)


async def read_window(
    client: Queryable,
    window: Window,
    *,
    limit: int,
    max_limit: int,
    max_queries: int,
) -> ReadResult:
    queries = 0
    collected: list[LogEntry] = []
    incomplete = False
    overlap_skipped = False

    # 1. Steady state: one query for the overlap and the new part together. Usually complete and cheap.
    if window.overlap_start_ns is not None:
        queries += 1
        first = await client.query_range(
            start_ns=window.overlap_start_ns, end_ns=window.end_ns, limit=limit, direction="forward"
        )
        if len(first) < limit:
            return ReadResult(
                entries=first,
                covered_end=window.end_ns,
                reached_end=True,
                span=window.end_ns - window.start_ns,
                queries=queries,
            )
        # Cut short (a dense source): read the overlap on its own, with at most half of the budget.
        overlap = await _scan(
            client,
            window.overlap_start_ns,
            window.start_ns,
            limit=limit,
            max_limit=max_limit,
            budget=max(1, max_queries // 2),
        )
        queries += overlap.queries
        collected.extend(overlap.entries)
        incomplete = overlap.incomplete
        overlap_skipped = overlap.covered_end < window.start_ns

    # 2. The new part, from the cursor towards `now - lag`.
    first_end = window.end_ns
    if window.span_hint_ns:
        first_end = min(window.end_ns, window.start_ns + max(window.span_hint_ns, MIN_SPAN_NS))
    scan = await _scan(
        client,
        window.start_ns,
        first_end,
        limit=limit,
        max_limit=max_limit,
        budget=max(1, max_queries - queries),
    )
    queries += scan.queries
    incomplete = incomplete or scan.incomplete

    if scan.covered_end == window.start_ns:
        # No new-part window completed within the budget: try a smaller first window next time.
        smaller = max((first_end - window.start_ns) // 2, MIN_SPAN_NS)
        return ReadResult(
            entries=collected,
            covered_end=window.start_ns,
            reached_end=False,
            span=smaller,
            queries=queries,
            overlap_skipped=overlap_skipped,
            incomplete=incomplete,
            stalled=True,
        )

    collected.extend(scan.entries)
    span = scan.covered_end - window.start_ns
    if len(scan.entries) * 2 < limit:
        span *= 2  # the stretch was sparse: next time try a bigger one
    return ReadResult(
        entries=collected,
        covered_end=scan.covered_end,
        reached_end=scan.covered_end >= window.end_ns,
        span=max(span, MIN_SPAN_NS),
        queries=queries,
        overlap_skipped=overlap_skipped,
        incomplete=incomplete,
    )


async def _raise_limit(
    client: Queryable,
    start: int,
    end: int,
    limit: int,
    max_limit: int,
    entries: list[LogEntry],
) -> tuple[list[LogEntry], int, bool]:
    """Re-ask a tiny window with bigger limits. Returns (entries, extra queries, still cut short)."""
    extra = 0
    current = limit
    while len(entries) >= current and current < max_limit:
        current = min(current * 2, max_limit)
        extra += 1
        try:
            entries = await client.query_range(start_ns=start, end_ns=end, limit=current, direction="forward")
        except ConfigError:  # this Loki caps queries lower than we hoped; keep what we have
            return entries, extra, True
    return entries, extra, len(entries) >= current
