"""The cursor: how the connector remembers where it stopped, and how it decides what to read next.

This is the part that decides whether logs are lost or duplicated, so it is pure functions with no I/O.

The one rule everything rests on
---------------------------------
**Only a response that was not cut short by the limit is trusted.** If a query for ``[a, b)`` returns fewer
lines than the limit, Loki returned *all* of them. If it returns exactly the limit, some may be missing, and
the lines that *were* returned must not be used to decide how far we got: a real Loki was seen returning the
first lines of the busiest stream plus every line of the quiet ones, skipping older lines of the busy stream.
So a cut-short response is never used to move the cursor. The window is made smaller instead, until the
response is complete (``reader.py``), and the cursor moves to the end of the window that *was* complete.

What the cursor holds
---------------------
* ``read_to``: everything before this (nanoseconds) was read completely, except late arrivals inside the
  overlap.
* ``caught_up``: the last poll reached ``now - lag``. Only then does the next poll also re-read the
  ``overlap`` before ``read_to`` to pick up lines that reached Loki late. While a backlog is being worked
  off, the next poll starts exactly at ``read_to``.
* ``span``: how long the last completed window was, used as the first guess for the next one.
* ``seen``: ``(timestamp_ns, event id)`` for lines at or after ``read_to - overlap``, so a re-read repeats
  nothing.

A line that reaches Loki later than ``lag + overlap`` after its own timestamp is missed. Both are settings;
the defaults (3 s and 10 s) are generous for a log shipper that batches for a second or two.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass

from aegis_connector import ConfigError, SignalEvent

CURSOR_VERSION = 2


@dataclass(frozen=True, slots=True)
class Cursor:
    read_to: int
    caught_up: bool
    span: int
    seen: tuple[tuple[int, str], ...]

    def encode(self) -> str:
        return json.dumps(
            {
                "v": CURSOR_VERSION,
                "r": self.read_to,
                "c": self.caught_up,
                "p": self.span,
                "s": [[ts, event_id] for ts, event_id in self.seen],
            },
            separators=(",", ":"),
        )

    @staticmethod
    def decode(text: str) -> Cursor:
        hint = "delete the instance's cursor file to start again from the first-run lookback"
        try:
            document = json.loads(text)
            version = document["v"]
            read_to = int(document["r"])
            caught_up = bool(document["c"])
            span = int(document["p"])
            seen = tuple((int(ts), str(event_id)) for ts, event_id in document["s"])
        except (ValueError, KeyError, TypeError) as error:
            raise ConfigError(
                f"the saved cursor is not readable ({type(error).__name__})", hint=hint
            ) from error
        if version != CURSOR_VERSION:
            raise ConfigError(
                f"the saved cursor is version {version}, this connector reads {CURSOR_VERSION}", hint=hint
            )
        return Cursor(read_to=read_to, caught_up=caught_up, span=span, seen=seen)


@dataclass(frozen=True, slots=True)
class Window:
    """What one poll should try to read."""

    start_ns: int
    """Where new lines begin (inclusive): the cursor, or the first-run lookback."""

    end_ns: int
    """Exclusive. Always ``now - lag``."""

    overlap_start_ns: int | None = None
    """When set, first try one query from here (before ``start_ns``) to also catch late arrivals."""

    span_hint_ns: int | None = None
    """How long the last completed window was; the first window to try this time."""


def plan_window(
    cursor: Cursor | None, *, now_ns: int, lag_ns: int, overlap_ns: int, lookback_ns: int
) -> Window | None:
    """The time range to read this poll, or ``None`` when there is nothing to read yet."""
    end = now_ns - lag_ns
    if cursor is None:
        start = max(end - lookback_ns, 0)
        return Window(start_ns=start, end_ns=end) if start < end else None
    start = cursor.read_to
    if start >= end:
        return None
    overlap_start = max(start - overlap_ns, 0) if cursor.caught_up and overlap_ns > 0 else None
    return Window(
        start_ns=start,
        end_ns=end,
        overlap_start_ns=overlap_start,
        span_hint_ns=cursor.span if not cursor.caught_up and cursor.span > 0 else None,
    )


@dataclass(frozen=True, slots=True)
class Advance:
    cursor: Cursor
    new: list[tuple[int, SignalEvent]]
    """The lines to publish: those whose id was not already sent, in the order they were read."""


def advance(
    previous: Cursor | None,
    *,
    covered_end: int,
    reached_end: bool,
    span: int,
    items: Sequence[tuple[int, SignalEvent]],
    overlap_ns: int,
) -> Advance:
    """Work out what to publish and where the cursor goes after a poll.

    ``items`` are every line read, as ``(timestamp_ns, event)``. ``covered_end`` is the end of the window that
    was read completely; the cursor never moves backwards.
    """
    already_sent = {event_id for _, event_id in previous.seen} if previous else set()
    fresh: dict[str, tuple[int, SignalEvent]] = {}
    for ts, event in items:
        if event.id not in already_sent:
            fresh.setdefault(event.id, (ts, event))

    read_to = max(covered_end, previous.read_to if previous else 0)
    horizon = read_to - overlap_ns
    kept = {(ts, event_id) for ts, event_id in (previous.seen if previous else ()) if ts >= horizon}
    kept.update((ts, event.id) for ts, event in items if ts >= horizon)
    return Advance(
        cursor=Cursor(read_to=read_to, caught_up=reached_end, span=span, seen=tuple(sorted(kept))),
        new=list(fresh.values()),
    )
