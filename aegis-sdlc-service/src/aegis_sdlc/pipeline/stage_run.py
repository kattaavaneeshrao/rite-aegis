"""Executing one stage run: mark it running, call the runner, report the outcome."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, Stage, StageRunStatus
from aegis_sdlc.models.tables import StageRun, WorkItem
from aegis_sdlc.pipeline.base import (
    PreviousOutcome,
    QuestionSnapshot,
    StageContext,
    WorkItemSnapshot,
)
from aegis_sdlc.pipeline.outcomes import StageError, StageOutcome, parse_outcome
from aegis_sdlc.pipeline.registry import StageRegistry
from aegis_sdlc.pipeline.service import on_stage_result
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.repositories import stage_runs as stage_runs_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.tasks.dispatch import TaskDispatcher


async def execute_stage_run(
    factory: async_sessionmaker[AsyncSession],
    *,
    stage_run_id: uuid.UUID,
    registry: StageRegistry,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> bool:
    """Run one stage and apply its outcome.

    A run that is not `dispatched` (already started, finished or abandoned) is left alone, which
    makes the task safe to deliver twice. A runner that raises or exceeds the stage timeout
    produces an `error` outcome naming only the exception class, since a message could hold secrets.

    Args:
        factory: Session factory.
        stage_run_id: The run to execute.
        registry: Which runner handles which stage.
        settings: Provides the stage timeout and rework budget.
        dispatcher: Enqueues follow-up tasks after the outcome is committed.
        now: Current time; defaults to the system clock.

    Returns:
        True if this call executed the run.
    """
    context = await _start(factory, stage_run_id, settings, now or datetime.now(UTC))
    if context is None:
        return False
    try:
        outcome: StageOutcome = await asyncio.wait_for(
            registry.runner_for(context.stage).run(context), timeout=settings.stage_timeout_seconds
        )
    except Exception as exc:
        outcome = StageError(detail=type(exc).__name__)
    await on_stage_result(
        factory, stage_run_id=stage_run_id, outcome=outcome, settings=settings, dispatcher=dispatcher
    )
    return True


async def start_run(
    factory: async_sessionmaker[AsyncSession], stage_run_id: uuid.UUID, settings: Settings, now: datetime
) -> StageContext | None:
    """Mark a `dispatched` run `running` and build its context; None when the run is not waiting to start."""
    return await _start(factory, stage_run_id, settings, now)


async def _start(
    factory: async_sessionmaker[AsyncSession], stage_run_id: uuid.UUID, settings: Settings, now: datetime
) -> StageContext | None:
    async with factory() as session, session.begin():
        run = await stage_runs_repo.get_fresh(session, stage_run_id, lock=True)
        if run is None or run.status != StageRunStatus.DISPATCHED.value:
            return None
        item = await work_items_repo.get(session, run.work_item_id)
        if item is None:
            return None
        run.status = StageRunStatus.RUNNING.value
        run.started_at = now
        run.deadline_at = now + timedelta(seconds=settings.stage_timeout_seconds)
        return await _context(session, item, run)


async def _context(session: AsyncSession, item: WorkItem, run: StageRun) -> StageContext:
    previous = tuple(
        PreviousOutcome(Stage(past.stage), past.round, parse_outcome(past.result))
        for past in await stage_runs_repo.finished_for_item(session, item.id)
    )
    asked = await questions_repo.latest_for_item(session, item.id)
    rework = await events_repo.latest_data(session, item.id, EventType.REWORK)
    return StageContext(
        stage=Stage(run.stage),
        stage_run_id=run.id,
        attempt=run.attempt,
        round=run.round,
        work_item=WorkItemSnapshot(
            id=item.id,
            client_id=item.client_id,
            incident_id=item.incident_id,
            diagnosis_id=item.diagnosis_id,
            plan_id=item.plan_id,
            repo_full_name=item.repo_full_name,
            base_branch=item.base_branch,
            acceptance_check=item.acceptance_check,
            reproducible=item.reproducible,
            branch_name=item.branch_name,
            pr_number=item.pr_number,
            pr_url=item.pr_url,
            approval_id=item.approval_id,
            head_sha=item.head_sha,
        ),
        previous_outcomes=previous,
        question=(
            QuestionSnapshot(asked.id, Stage(asked.stage), asked.question, asked.answer, asked.answered_by)
            if asked is not None
            else None
        ),
        # only this round's rework: an older one was already dealt with
        rework=rework if rework is not None and rework.get("round") == run.round else None,
    )
