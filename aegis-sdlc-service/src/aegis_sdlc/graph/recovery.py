"""A stage run of the graph that outlived its deadline (its worker died, or hung).

The agent step did not finish, so the graph's checkpoint is from before it. The run goes back to `dispatched` and is
sent again once (the v5 flow's retry-once rule): the same run, so the graph runs the same step from its checkpoint and
the agent continues from its last saved turn. A second overrun ends the work item as failed (`stage_error`, "<stage>:
timeout", as before): a worker that keeps dying is a fault of the platform, not a route to choose. A run whose item
ended or moved on is abandoned, and the item is not touched.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import TERMINAL_STATUSES, EventType, StageRunStatus, StepKind, WorkItemStatus
from aegis_sdlc.models.tables import InboxSignal, StageRun, WorkItem
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.machine import Decision, EventDraft, ItemUpdate
from aegis_sdlc.pipeline.service import Effects
from aegis_sdlc.repositories import stage_runs as stage_runs_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.services import step_log
from aegis_sdlc.tasks.dispatch import TaskDispatcher

MAX_ATTEMPTS = 2
logger = logging.getLogger(__name__)


async def time_out_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    stage_run_id: uuid.UUID,
    dispatcher: TaskDispatcher,
    now: datetime,
) -> None:
    """Send a timed-out run again, or end its work item after `MAX_ATTEMPTS`."""
    effects = Effects()
    async with factory() as session, session.begin():
        run = await stage_runs_repo.get_fresh(session, stage_run_id, lock=True)
        if run is None or run.status != StageRunStatus.RUNNING.value:
            return
        item = await work_items_repo.get_locked(session, run.work_item_id)
        if item is None:
            return
        where = {"work_item_id": str(item.id), "stage_run_id": str(run.id), "stage": run.stage}
        if item.current_stage_run_id != run.id or WorkItemStatus(item.status) in TERMINAL_STATUSES:
            # a run the item ended or moved on from: abandoned, the item is not touched
            run.status = StageRunStatus.ABANDONED.value
            run.finished_at = now
            logger.warning("stale stage run timed out: abandoned", extra={"context": where})
            return
        if run.attempt < MAX_ATTEMPTS:
            run.attempt += 1
            run.status = StageRunStatus.DISPATCHED.value
            run.dispatched_at = now
            run.started_at = None
            run.deadline_at = None
            await step_log.append(
                session,
                work_item_id=item.id,
                stage=run.stage,
                round=run.round,
                kind=StepKind.CHECK,
                input={"stage_run_id": str(run.id), "attempt": run.attempt},
                rationale="the run outlived its deadline; the graph runs the step again from its checkpoint",
                decision="timed out: sent again",
                output={},
                at=now,
            )
            effects.stage_run_ids.append(run.id)
            logger.warning(
                "stage run timed out: sent again",
                extra={"context": {**where, "attempt": run.attempt}},
            )
        else:
            logger.error(
                "stage run timed out too often: the work item failed",
                extra={"context": {**where, "attempts": run.attempt}},
            )
            run.status = StageRunStatus.FAILED.value
            run.finished_at = now
            run.result = {"kind": "error", "detail": "timeout"}
            state = await service.item_state(session, item, run, now)
            detail = f"{run.stage}: timeout"
            decision = Decision(
                label="failed: stage_error",
                rationale="the run kept outliving its deadline",
                status=WorkItemStatus.FAILED,
                update=ItemUpdate(reason="stage_error", reason_detail=detail),
                events=(EventDraft(EventType.FAILED, {"reason": "stage_error", "detail": detail}),),
            )
            effects = await service.apply_decision(
                session, item, state, decision, stage=run.stage, trigger="timeout", now=now
            )
    effects.dispatch(dispatcher)


# statuses that wait for a person or have a timer of their own (an answer, CI, a merge, an environment fix)
_WAITING_ON_PEOPLE = frozenset(
    {
        WorkItemStatus.RECEIVED,
        WorkItemStatus.ACCEPTED,
        WorkItemStatus.NEEDS_INFO,
        WorkItemStatus.PR_OPEN,
        WorkItemStatus.DONE,
        WorkItemStatus.ENVIRONMENT_ISSUE,
    }
)


async def fail_stalled_items(
    factory: async_sessionmaker[AsyncSession], *, stalled_days: int, dispatcher: TaskDispatcher, now: datetime
) -> int:
    """Fail work items nothing happened to for `stalled_days` (a hard limit: a graph that keeps waiting, or a deferred
    check that never ends). Items queued for a slot, deferred to a later time, with an agent at work, or waiting for a
    person are left alone.

    Returns:
        How many items failed.
    """
    cutoff = now - timedelta(days=stalled_days)
    active = (StageRunStatus.DISPATCHED.value, StageRunStatus.RUNNING.value)
    ended = [s.value for s in (*TERMINAL_STATUSES, *_WAITING_ON_PEOPLE)]
    async with factory() as session:
        candidates = list(
            (
                await session.scalars(
                    sa.select(WorkItem.id).where(
                        WorkItem.status.not_in(ended),
                        WorkItem.next_status.is_(None),
                        WorkItem.updated_at < cutoff,
                        sa.or_(WorkItem.wait_until.is_(None), WorkItem.wait_until < now),
                    )
                )
            ).all()
        )
    failed = 0
    for work_item_id in candidates:
        effects = Effects()
        async with factory() as session, session.begin():
            item = await work_items_repo.get_locked(session, work_item_id)
            if item is None or item.updated_at >= cutoff or item.next_status is not None:
                continue
            run = (
                await stage_runs_repo.get_fresh(session, item.current_stage_run_id, lock=True)
                if item.current_stage_run_id is not None
                else None
            )
            if run is not None and run.status in active:
                continue
            state = await service.item_state(session, item, run, now)
            detail = f"stalled: nothing happened for {stalled_days} days"
            decision = Decision(
                label="failed: stalled",
                rationale=f"no decision, run or signal since {item.updated_at.isoformat()}",
                status=WorkItemStatus.FAILED,
                update=ItemUpdate(reason="stage_failed", reason_detail=detail),
                events=(EventDraft(EventType.FAILED, {"reason": "stage_failed", "detail": detail}),),
            )
            effects = await service.apply_decision(
                session, item, state, decision, stage="limit", trigger="stalled", now=now
            )
            failed += 1
            logger.error("work item failed: stalled", extra={"context": {"work_item_id": str(item.id)}})
        effects.dispatch(dispatcher)
    return failed


# a signal waits this long for its wake-up before the tick sends one again; a wake-up the tick sent is due again after
SIGNAL_WAKE_GRACE_SECONDS = 120
REWAKE_SECONDS = 300


async def rewake_graphs(
    factory: async_sessionmaker[AsyncSession], *, dispatcher: TaskDispatcher, now: datetime
) -> int:
    """Send again the wake-ups that may have been lost (a Redis blip, a task that failed): for items with a signal kept
    longer than `SIGNAL_WAKE_GRACE_SECONDS` that their graph has not taken, and for items whose decider's retry is due
    (`wake_at`). Items with an agent at work are left alone (their graph reads the inbox at its next decision). A
    wake-up is harmless when nothing is to be done.

    Returns:
        How many items were woken.
    """
    active = (StageRunStatus.DISPATCHED.value, StageRunStatus.RUNNING.value)
    ended = [s.value for s in TERMINAL_STATUSES]
    busy = (
        sa.select(StageRun.id)
        .where(StageRun.id == WorkItem.current_stage_run_id, StageRun.status.in_(active))
        .exists()
    )
    waiting_signal = (
        sa.select(InboxSignal.id)
        .where(
            InboxSignal.work_item_id == WorkItem.id,
            InboxSignal.taken_at.is_(None),
            InboxSignal.received_at < now - timedelta(seconds=SIGNAL_WAKE_GRACE_SECONDS),
        )
        .exists()
    )
    async with factory() as session, session.begin():
        due = list(
            (
                await session.scalars(
                    sa.select(WorkItem.id).where(
                        WorkItem.status.not_in(ended),
                        ~busy,
                        sa.or_(
                            # an item queued for a slot waits for admission, not for a wake-up
                            sa.and_(waiting_signal, WorkItem.next_status.is_(None)),
                            WorkItem.wake_at <= now,
                        ),
                    )
                )
            ).all()
        )
        if due:
            # the next try is a while off: a wake-up that finds the model still down sets it again itself
            await session.execute(
                sa.update(WorkItem)
                .where(WorkItem.id.in_(due), WorkItem.wake_at <= now)
                .values(wake_at=now + timedelta(seconds=REWAKE_SECONDS))
            )
    for work_item_id in due:
        dispatcher.enqueue_graph_resume(work_item_id)
    if due:
        logger.info("graph wake-ups sent again", extra={"context": {"work_items": len(due)}})
    return len(due)
