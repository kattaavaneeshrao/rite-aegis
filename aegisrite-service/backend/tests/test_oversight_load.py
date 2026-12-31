"""Oversight's review loop under a burst (Aegis v2 refinement): 250 decisions arrive at once with
the cap at 120 an hour. The schedule starts a pass every minute, each with a fresh activity object
(as after a worker restart), and a stand-in model answers.

  * a pass reviews at most ceil(cap / 60) = 2, so the cap is spent evenly across the hour (about
    2 a minute), not in its first 12 minutes: 120 in the first hour, never more in any hour,
  * the summary reports the backlog (`backlog` on the pass and on the Oversight page's counts),
  * the backlog is caught up oldest first once the hour's window moves on,
  * no decision is reviewed twice (one model call each), and
  * the cursors stored in the database carry on across restarts: nothing is read again.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.detection import DetectionCandidate, DetectionDecision
from app.models.oversight import OversightCursor, OversightQueue, OversightReview
from app.oversight.decisions import BATCH, FIRST_LOOKBACK
from app.oversight.review import PASSES_PER_HOUR, per_pass
from app.oversight.service import summarise
from app.oversight.types import ReviewTick
from tests.fakes import run_activity
from tests.oversight_helpers import NOW, Judge, link_model, reviewer

Factory = async_sessionmaker[AsyncSession]
BURST = 250
CAP = 120
SPREAD = 2  # ceil(120 / 60)


async def add_burst(factory: Factory, count: int) -> list[str]:
    """`count` detection decisions, 12 seconds apart, the oldest 55 minutes before NOW. Their ids
    in the order they were decided."""
    first = NOW - FIRST_LOOKBACK + timedelta(minutes=5)
    candidates: list[DetectionCandidate] = []
    decisions: list[DetectionDecision] = []
    for n in range(count):
        at = first + timedelta(seconds=12 * n)
        candidate = f"BURST{n:021d}"
        candidates.append(
            DetectionCandidate(
                id=candidate,
                product="RITESYNC",
                environment="LOCAL_STACK",
                kind="rule_match",
                rule_code="F01",
                match="full",
                component="ritesync-loader",
                entity="INV_SUPPLY",
                group_key=f"g-{candidate}",
                first_seen=at,
                last_seen=at,
                persisted_minutes=0,
                body={
                    "count": 1,
                    "details": {},
                    "evidence": [{"line": "502 Error: Bad Gateway", "component": "loader"}],
                },
                status="incident",
                workflow_id=f"candidate-{candidate}",
                raised_at=at,
            )
        )
        decisions.append(
            DetectionDecision(
                id=uuid.UUID(int=n + 1),
                candidate_id=candidate,
                product="RITESYNC",
                environment="LOCAL_STACK",
                workflow_id=f"candidate-{candidate}",
                decided_by="agent",
                outcome="known_fault",
                rule_code="F01",
                entity="INV_SUPPLY",
                priority="HIGH",
                confidence=0.9,
                reasoning=f"Burst decision {n}",
                incident_workflow_id=None,
                latency_ms=10,
                shadow=False,
                decided_at=at,
            )
        )
    async with factory() as session:
        session.add_all(candidates)
        await session.commit()
    async with factory() as session:
        session.add_all(decisions)
        await session.commit()
    return [str(d.id) for d in decisions]


async def one_pass(factory: Factory, judge: Judge, at: datetime) -> ReviewTick:
    """A pass by a new activity object, as the schedule starts it after any restart."""
    tick: ReviewTick = await run_activity(reviewer(factory, judge, at=at).review_oversight_queue)
    return tick


async def stored(factory: Factory) -> list[OversightReview]:
    async with factory() as session:
        rows = await session.scalars(
            select(OversightReview).order_by(OversightReview.reviewed_at, OversightReview.id)
        )
        return list(rows)


async def cursor(factory: Factory) -> OversightCursor:
    async with factory() as session:
        found = await session.get(OversightCursor, "detection_decisions")
    assert found is not None
    return found


async def backlog(factory: Factory) -> int:
    async with factory() as session:
        return int(await session.scalar(select(func.count()).select_from(OversightQueue)) or 0)


def test_a_pass_makes_the_cap_over_the_hours_passes_rounded_up() -> None:
    assert PASSES_PER_HOUR == 60
    assert [per_pass(cap) for cap in (1, 3, 59, 60, 61, 100, 120, 121, 10_000)] == [
        1, 1, 1, 1, 2, 2, 2, 3, 167
    ]  # fmt: skip
    assert per_pass(CAP) == SPREAD


async def test_a_burst_of_250_decisions_with_a_cap_of_120_an_hour(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oversight_reviews_per_hour", CAP)
    decided = await add_burst(session_factory, BURST)
    await link_model(session_factory)
    judge = Judge()

    # --- The first hour: a pass every minute, about 2 reviews each. ---
    ticks: list[ReviewTick] = []
    for minute in range(60):
        ticks.append(await one_pass(session_factory, judge, NOW + timedelta(minutes=minute)))
        if minute == 0:
            # The first pass read one batch only, and the cursor is stored for the next one.
            first = ticks[0]
            assert (first.queued, first.reviewed, first.backlog) == (BATCH, SPREAD, BATCH - 2)
            after = await cursor(session_factory)
            assert after.cursor_id == decided[BATCH - 1]
        if minute == 1:
            assert ticks[1].queued == BURST - BATCH  # the rest, once, in the next pass
        if minute == 11:
            # The old pacing (10 a pass) had spent all 120 by now and then reviewed nothing for 48.
            assert sum(t.reviewed for t in ticks) == SPREAD * 12

    first_hour = await stored(session_factory)
    assert len(first_hour) == CAP, "the cap holds in the first hour"
    assert [t.reviewed for t in ticks] == [SPREAD] * 60, "every minute reviews, none is idle"
    assert all(t.status == "reviewed" for t in ticks)
    assert max(t.reviewed for t in ticks) == SPREAD
    # Spread over the hour, oldest first: the reviews' minutes are 0 to 59, two in each.
    minutes = [int((r.reviewed_at - NOW).total_seconds() // 60) for r in first_hour]
    assert minutes == [m for m in range(60) for _ in range(SPREAD)]
    # The summary says the backlog, and the cap.
    last = ticks[-1]
    assert (last.reviewed, last.backlog) == (SPREAD, BURST - CAP)
    async with session_factory() as session:
        counts = await summarise(session, None, now=NOW + timedelta(minutes=59))
    assert counts["backlog"] == BURST - CAP and counts["cap_per_hour"] == CAP
    assert counts["reviewed_24h"] == CAP

    # --- The queue is whole: every decision not yet reviewed waits, none lost. ---
    async with session_factory() as session:
        waiting = list(
            await session.scalars(
                select(OversightQueue.decision_id).order_by(
                    OversightQueue.decided_at, OversightQueue.decision_id
                )
            )
        )
    assert waiting == decided[CAP:]

    # --- A restart half a minute later: the cursor is in the database, nothing is read again,
    # and the cap (spent for this rolling hour) is what stops it, with the backlog said. ---
    cursor_then = await cursor(session_factory)
    assert cursor_then.cursor_id == decided[-1]
    again = await one_pass(session_factory, judge, NOW + timedelta(minutes=59, seconds=30))
    assert (again.queued, again.reviewed, again.backlog, again.status) == (
        0,
        0,
        BURST - CAP,
        "capped",
    )
    assert f"{CAP} reviews an hour" in again.detail
    assert f"{BURST - CAP} decisions wait" in again.detail

    # --- Catching up, oldest first, at the same pace as the window frees room: 2 a minute, 120
    # in hour two, the last 10 in hour three. ---
    seen: list[ReviewTick] = []
    for minute in range(60, 200):
        tick = await one_pass(session_factory, judge, NOW + timedelta(minutes=minute))
        seen.append(tick)
        if tick.backlog == 0:
            break
    else:
        pytest.fail(f"the backlog was not caught up by minute 200: {seen[:20]}")
    assert await backlog(session_factory) == 0
    # Steady: every pass reviews its 2, except where a slot at the rolling window's edge is not
    # free yet (the stand-in clock dates a review a few milliseconds after its pass starts).
    assert all(t.reviewed == SPREAD for t in seen if t.status == "reviewed")
    assert all(t.status in ("reviewed", "capped") for t in seen)
    assert sum(t.status == "capped" for t in seen) <= 2

    everything = await stored(session_factory)
    # Every decision once, in the order they were decided (oldest first, backlog after).
    assert [r.decision_id for r in everything] == decided
    assert len({r.decision_id for r in everything}) == BURST
    assert len(judge.seen) == BURST, "one model call per decision"
    hour_two = (NOW + timedelta(minutes=60), NOW + timedelta(hours=2))
    second_hour = [r for r in everything if hour_two[0] <= r.reviewed_at < hour_two[1]]
    assert CAP - 2 <= len(second_hour) <= CAP, "about 2 a minute through the second hour"
    # Never more than the cap in any hour.
    times = [r.reviewed_at for r in everything]
    for i, at in enumerate(times):
        in_window = [t for t in times[: i + 1] if t > at - timedelta(hours=1)]
        assert len(in_window) <= CAP
    # And the cursor never moved back: a late pass reads nothing and reviews nothing.
    final = await one_pass(session_factory, judge, NOW + timedelta(hours=5))
    assert final == ReviewTick(reviewed=0, queued=0, backlog=0, status="idle")
    assert (await cursor(session_factory)).cursor_id == decided[-1]
    assert len(judge.seen) == BURST


async def test_the_first_hour_never_reviews_more_than_the_cap_even_when_passes_are_dense(
    session_factory: Factory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Passes that come faster than a minute (a retried activity, two workers) cannot get past
    the cap: it is counted from the reviews stored, not from the passes made."""
    monkeypatch.setattr(settings, "oversight_reviews_per_hour", CAP)
    await add_burst(session_factory, 150)
    await link_model(session_factory)
    judge = Judge()
    for n in range(80):  # 60 passes of 2 reach the cap in 10 minutes; the next 20 are refused
        await one_pass(session_factory, judge, NOW + timedelta(seconds=10 * n))
    assert len(await stored(session_factory)) == CAP
    assert len(judge.seen) == CAP
    assert await backlog(session_factory) == 30
