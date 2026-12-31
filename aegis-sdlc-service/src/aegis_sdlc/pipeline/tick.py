"""The scheduled tick: recover what got stuck, time things out, remind, and admit.

Each check is its own short transaction and is idempotent, so a tick that dies half way, or two
ticks that overlap, do no harm. Time comes in as `now` (the beat task passes the real clock), so
tests can move it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, Stage, StageRunStatus, StepKind, WorkItemStatus
from aegis_sdlc.models.tables import Question
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.outcomes import CiTimeout, NoAnswer, StageError
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.repositories import stage_runs as stage_runs_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.services import outbox, step_log
from aegis_sdlc.tasks.dispatch import TaskDispatcher
from aegis_sdlc.workspace import lifecycle

# Longer than the whole intake retry chain (10+20+40+80+160 s of backoff, see `tasks.intake`; a test
# keeps the two in step), so a retrying intake is never mistaken for a lost one.
LOST_INTAKE_SECONDS = 600
LOST_DISPATCH_SECONDS = 300
# a workspace still live this long after its item ended had its release lost
WORKSPACE_RELEASE_GRACE = timedelta(minutes=10)
_STAGE = "orchestrator"


@dataclass(frozen=True)
class TickResult:
    """How many things each check acted on."""

    intake_redispatched: int = 0
    stage_runs_redispatched: int = 0
    stage_timeouts: int = 0
    reminders: int = 0
    questions_expired: int = 0
    ci_expired: int = 0
    admitted: int = 0
    workspaces_rereleased: int = 0
    orphans_deleted: int = 0
    checkpoints_deleted: int = 0
    stalled_failed: int = 0
    graphs_rewoken: int = 0
    signals_handed_over: int = 0


async def tick(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
    sandbox: SandboxClient | None = None,
) -> TickResult:
    """Run every check once, in the order of the story, and return what each did.

    Without a `sandbox` the orphan sweep is skipped (sandboxd is optional until a stage needs it).
    """
    moment = now or datetime.now(UTC)
    intake = await redispatch_lost_intake(factory, dispatcher=dispatcher, now=moment)
    runs = await redispatch_lost_stage_runs(factory, dispatcher=dispatcher, now=moment)
    timeouts = await time_out_stage_runs(factory, settings=settings, dispatcher=dispatcher, now=moment)
    reminders, expired = await process_questions(
        factory, settings=settings, dispatcher=dispatcher, now=moment
    )
    ci = await expire_ci_waits(factory, settings=settings, dispatcher=dispatcher, now=moment)
    admitted = await service.admit(factory, settings=settings, dispatcher=dispatcher, now=moment)
    released = await release_lost_workspaces(factory, dispatcher=dispatcher, now=moment)
    orphans = await lifecycle.delete_orphans(factory, sandbox, moment) if sandbox is not None else 0
    # imported here: the graph's modules build on the pipeline
    from aegis_sdlc.graph.retention import delete_old_checkpoints

    checkpoints = await delete_old_checkpoints(factory, settings=settings, now=moment)
    stalled = handed_over = rewoken = 0
    if settings.orchestrator == "graph":
        from aegis_sdlc.graph.recovery import fail_stalled_items, rewake_graphs

        rewoken = await rewake_graphs(factory, dispatcher=dispatcher, now=moment)

        stalled = await fail_stalled_items(
            factory, stalled_days=settings.stalled_days, dispatcher=dispatcher, now=moment
        )
    else:
        # switched off: the signals the graph had not acted on yet are the v5 flow's now
        from aegis_sdlc.graph.signals import hand_over_to_pipeline

        handed_over = await hand_over_to_pipeline(
            factory, settings=settings, dispatcher=dispatcher, now=moment
        )
    return TickResult(
        intake,
        runs,
        timeouts,
        reminders,
        expired,
        ci,
        len(admitted),
        released,
        orphans,
        checkpoints,
        stalled_failed=stalled,
        graphs_rewoken=rewoken,
        signals_handed_over=handed_over,
    )


async def redispatch_lost_intake(
    factory: async_sessionmaker[AsyncSession], *, dispatcher: TaskDispatcher, now: datetime
) -> int:
    """Send `intake.check` again for items whose last send is over ten minutes old (the task skips done ones).

    Each item is re-sent at most once per interval: the send time is moved forward in the same transaction.
    """
    async with factory() as session, session.begin():
        ids = await work_items_repo.claim_lost_intake(
            session, now - timedelta(seconds=LOST_INTAKE_SECONDS), now
        )
    for work_item_id in ids:
        dispatcher.enqueue_intake_check(work_item_id)
    return len(ids)


async def redispatch_lost_stage_runs(
    factory: async_sessionmaker[AsyncSession], *, dispatcher: TaskDispatcher, now: datetime
) -> int:
    """Send `stages.run` again for runs `dispatched` for over five minutes (the task skips started ones).

    Each run is re-sent at most once per interval: its `dispatched_at` is moved forward in the same transaction.
    """
    async with factory() as session, session.begin():
        ids = await stage_runs_repo.claim_lost_dispatch(
            session, now - timedelta(seconds=LOST_DISPATCH_SECONDS), now
        )
    for stage_run_id in ids:
        dispatcher.enqueue_stage_run(stage_run_id)
    return len(ids)


async def time_out_stage_runs(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime,
) -> int:
    """Treat runs past their deadline as a stage error, so the retry-once rule applies.

    The outcome is applied while the run is still `running`; that marks the run failed. A run the
    outcome could not be applied to (its item moved on) is abandoned, so it is not found again.
    """
    async with factory() as session:
        ids = await stage_runs_repo.running_past_deadline(session, now)
    # imported here: the graph's modules build on the pipeline
    from aegis_sdlc.graph import recovery
    from aegis_sdlc.graph.agents import GRAPH_STAGES

    for stage_run_id in ids:
        async with factory() as session:
            run = await stage_runs_repo.get_fresh(session, stage_run_id)
        if run is not None and Stage(run.stage) in GRAPH_STAGES and settings.orchestrator == "graph":
            await recovery.time_out_run(factory, stage_run_id=stage_run_id, dispatcher=dispatcher, now=now)
            continue
        await service.on_stage_result(
            factory,
            stage_run_id=stage_run_id,
            outcome=StageError(detail="timeout"),
            settings=settings,
            dispatcher=dispatcher,
            now=now,
        )
        await _abandon_if_running(factory, stage_run_id, now)
    return len(ids)


async def _abandon_if_running(
    factory: async_sessionmaker[AsyncSession], stage_run_id: uuid.UUID, now: datetime
) -> None:
    async with factory() as session, session.begin():
        run = await stage_runs_repo.get_fresh(session, stage_run_id, lock=True)
        if run is not None and run.status == StageRunStatus.RUNNING.value:
            run.status = StageRunStatus.ABANDONED.value
            run.finished_at = now


async def process_questions(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime,
) -> tuple[int, int]:
    """Fail items whose question went unanswered too long, and remind about the others.

    Returns:
        `(reminders sent, questions expired)`.
    """
    async with factory() as session:
        open_ones = [
            (q.id, q.work_item_id, q.asked_at, q.last_reminded_at)
            for q in await questions_repo.open_questions(session)
        ]
    remind_after = timedelta(hours=settings.needs_info_remind_hours)
    expire_after = timedelta(hours=settings.needs_info_timeout_hours)
    reminders = expired = 0
    for question_id, work_item_id, asked_at, last_reminded_at in open_ones:
        if now - asked_at >= expire_after:
            await service.on_signal(
                factory,
                work_item_id=work_item_id,
                signal=NoAnswer(),
                settings=settings,
                dispatcher=dispatcher,
                now=now,
            )
            expired += 1
        elif now - (last_reminded_at or asked_at) >= remind_after:
            reminders += int(await _remind(factory, question_id, work_item_id, remind_after, dispatcher, now))
    return reminders, expired


async def _remind(
    factory: async_sessionmaker[AsyncSession],
    question_id: uuid.UUID,
    work_item_id: uuid.UUID,
    remind_after: timedelta,
    dispatcher: TaskDispatcher,
    now: datetime,
) -> bool:
    async with factory() as session, session.begin():
        # item first, then question: the same order as answering, so the two cannot deadlock
        item = await work_items_repo.get_locked(session, work_item_id)
        question = await session.get(Question, question_id, populate_existing=True)
        if (
            item is None
            or question is None
            or question.answered_at is not None
            or item.status != WorkItemStatus.NEEDS_INFO.value
            or now - (question.last_reminded_at or question.asked_at) < remind_after
        ):
            return False
        question.reminders_sent += 1
        question.last_reminded_at = now
        await step_log.append(
            session,
            work_item_id=item.id,
            stage=_STAGE,
            round=item.round,
            kind=StepKind.DECISION,
            input={"question_id": str(question.id), "reminders_sent": question.reminders_sent},
            rationale="the question is still unanswered",
            decision="reminder sent",
            output={"status": item.status},
            at=now,
        )
        event = await outbox.emit(
            session,
            item,
            EventType.NEEDS_INFO,
            {
                "question_id": str(question.id),
                "question": question.question,
                "stage": question.stage,
                "reminder": True,
            },
            now=now,
        )
    dispatcher.enqueue_event_delivery(event.event_id)
    return True


async def expire_ci_waits(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime,
) -> int:
    """Fail items that have waited for CI longer than the limit since their last publish."""
    cutoff = now - timedelta(hours=settings.ci_timeout_hours)
    async with factory() as session:
        due: list[uuid.UUID] = []
        for item in await work_items_repo.awaiting_ci(session):
            run = (
                await stage_runs_repo.get_fresh(session, item.current_stage_run_id)
                if item.current_stage_run_id
                else None
            )
            # a publish still in flight (or retrying) is not a wait for CI
            if (
                run is not None
                and run.status == StageRunStatus.SUCCEEDED.value
                and (run.finished_at is not None and run.finished_at < cutoff)
            ):
                due.append(item.id)
    for work_item_id in due:
        await service.on_signal(
            factory,
            work_item_id=work_item_id,
            signal=CiTimeout(),
            settings=settings,
            dispatcher=dispatcher,
            now=now,
        )
    return len(due)


async def release_lost_workspaces(
    factory: async_sessionmaker[AsyncSession], *, dispatcher: TaskDispatcher, now: datetime
) -> int:
    """Send `workspace.release` again for ended items whose workspace is still live after ten minutes."""
    async with factory() as session:
        ids = await workspaces_repo.unreleased_of_ended_items(session, now - WORKSPACE_RELEASE_GRACE)
    for work_item_id in ids:
        dispatcher.enqueue_workspace_release(work_item_id)
    return len(ids)
