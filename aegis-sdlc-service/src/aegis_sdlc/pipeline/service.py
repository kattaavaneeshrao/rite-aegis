"""Orchestrator transactions: apply a decision, or admit queued work, each in one transaction.

The pattern is intake's: the state change, the step-log entry and the outbox events commit
together, and only then are tasks dispatched (`Effects.dispatch`). Decisions about one item are
serialised by its row lock; `admit` is serialised by an advisory lock.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import (
    ACTIVE_STATUSES,
    STAGE_FOR_STATUS,
    TERMINAL_STATUSES,
    EventType,
    Stage,
    StageRunStatus,
    StepKind,
    WorkItemStatus,
)
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Question, StageRun, WorkItem
from aegis_sdlc.pipeline.machine import Decision, ItemState, Limits, OpenQuestion, decide
from aegis_sdlc.pipeline.outcomes import Signal, StageOutcome
from aegis_sdlc.repositories import control as control_repo
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.repositories import stage_runs as stage_runs_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.services import outbox, step_log
from aegis_sdlc.services.sub_ledger import consolidate_safely
from aegis_sdlc.tasks.dispatch import TaskDispatcher

# Serialises `admit`, so two callers cannot both take the last slot. Arbitrary but unique
# (the step-log chain and intake use ...001 and ...002).
_ADMIT_LOCK_KEY = 7_262_024_003
_STAGE = "orchestrator"
_ACTIVE_VALUES = frozenset(s.value for s in ACTIVE_STATUSES)
_TERMINAL_VALUES = frozenset(s.value for s in TERMINAL_STATUSES)
_SCALAR_FIELDS = (
    "reproducible",
    "not_reproducible_reason",
    "branch_name",
    "pr_number",
    "pr_url",
    "head_sha",
    "reason",
    "reason_detail",
)


@dataclass
class Effects:
    """What to do once the transaction has committed."""

    event_ids: list[str] = field(default_factory=list)
    stage_run_ids: list[uuid.UUID] = field(default_factory=list)
    # items that reached a terminal status: their sandbox workspaces are to be deleted
    release_ids: list[uuid.UUID] = field(default_factory=list)
    # something was queued or a slot was freed: run `admit`
    wake_admit: bool = False
    # items with a new signal in their inbox: wake their graph
    resume_ids: list[uuid.UUID] = field(default_factory=list)

    def dispatch(self, dispatcher: TaskDispatcher) -> None:
        """Enqueue event deliveries, new stage runs, workspace releases, graph wake-ups and (if needed) an admit pass."""
        for event_id in self.event_ids:
            dispatcher.enqueue_event_delivery(event_id)
        for stage_run_id in self.stage_run_ids:
            dispatcher.enqueue_stage_run(stage_run_id)
        for work_item_id in self.release_ids:
            dispatcher.enqueue_workspace_release(work_item_id)
        for work_item_id in self.resume_ids:
            dispatcher.enqueue_graph_resume(work_item_id)
        if self.wake_admit:
            dispatcher.enqueue_admit()


async def on_stage_result(
    factory: async_sessionmaker[AsyncSession],
    *,
    stage_run_id: uuid.UUID,
    outcome: StageOutcome,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> bool:
    """Apply a stage's outcome to its work item in one transaction, then dispatch.

    The outcome counts only if the run is the item's current one and is `running`; a late result
    after a cancel or timeout is logged and ignored.

    Args:
        factory: Session factory (the function owns its transaction).
        stage_run_id: The run that produced the outcome.
        outcome: What the stage reported.
        settings: Provides the rework budget.
        dispatcher: Enqueues follow-up tasks after the commit.
        now: Current time; defaults to the system clock.

    Returns:
        True if the outcome was applied, False if it was stale, unknown or lost a race.
    """
    moment = now or datetime.now(UTC)
    try:
        async with factory() as session, session.begin():
            effects = await _stage_result(session, stage_run_id, outcome, settings, moment)
    except StaleDataError:
        # another writer changed the item between our read and write; theirs wins
        return False
    if effects is None:
        return False
    effects.dispatch(dispatcher)
    return True


async def apply_signal(
    session: AsyncSession,
    work_item_id: uuid.UUID,
    signal: Signal,
    *,
    settings: Settings,
    now: datetime | None = None,
) -> Effects:
    """Take a signal inside the caller's transaction (the caller commits, then dispatches).

    Locks the item's row. A person's final word (a cancel, "the environment is fixed") is written at once; every other
    signal is kept for the item's graph, whose Supervisor decides what it means (`graph.signals`).

    Args:
        session: Session whose transaction holds the change.
        work_item_id: The item the signal is about.
        signal: What happened outside.
        settings: Provides the rework budget.
        now: Current time; defaults to the system clock.

    Returns:
        The tasks to dispatch after the commit (empty for an unknown item).
    """
    moment = now or datetime.now(UTC)
    item = await work_items_repo.get_locked(session, work_item_id)
    if item is None:
        return Effects()
    run = await _current_run(session, item)
    state = await _state(session, item, run, moment)
    # imported here: the graph's modules build on this one
    from aegis_sdlc.graph import signals as graph_signals

    # with the graph switched off (`SDLC_ORCHESTRATOR=pipeline`), the v5 flow applies every signal itself
    if (
        settings.orchestrator == "graph"
        and state.status not in TERMINAL_STATUSES
        and not graph_signals.written_at_once(signal)
    ):
        return await graph_signals.keep_for_graph(
            session, item, state, signal, moment, Limits(settings.max_rounds)
        )
    decision = decide(state, signal, Limits(settings.max_rounds))
    return await _apply(session, item, state, decision, stage=_STAGE, trigger=signal.kind, now=moment)


async def on_signal(
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    signal: Signal,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> None:
    """Apply a signal in its own transaction, then dispatch (see `apply_signal`)."""
    try:
        async with factory() as session, session.begin():
            effects = await apply_signal(session, work_item_id, signal, settings=settings, now=now)
    except StaleDataError:
        return
    effects.dispatch(dispatcher)


async def admit(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> list[uuid.UUID]:
    """Turn queued `next_status` values into statuses and stage runs, up to the slot limit.

    The only code that does so, which is why the limit (and, later, the stop controls) can be
    enforced here alone. An item that holds a slot keeps it, and an item moving into a waiting status
    (`MERGED` to `DEPLOYING`, which takes no slot) is admitted regardless of the limit; an item moving
    into an active status without holding a slot needs a free one. Nothing is admitted while the global
    stop is on, and nothing for a stopped client (those items stay queued). Candidates go oldest
    `queued_at` first; one whose row another transaction holds is skipped and found by the next pass.

    Args:
        factory: Session factory (the function owns its transaction).
        settings: Provides the slot limit.
        dispatcher: Enqueues `stages.run` per admitted item, after the commit.
        now: Current time; defaults to the system clock.

    Returns:
        The ids of the stage runs created.
    """
    moment = now or datetime.now(UTC)
    run_ids: list[uuid.UUID] = []
    freed_slot = False
    async with factory() as session, session.begin():
        await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_ADMIT_LOCK_KEY)))
        if await control_repo.is_globally_stopped(session):
            return []
        stopped_clients = await control_repo.stopped_client_ids(session)
        active = await work_items_repo.count_with_status(session, ACTIVE_STATUSES)
        for item in await work_items_repo.queued_locked(session):
            if item.client_id in stopped_clients:
                continue
            if _poll_pending(item, settings, moment):
                continue
            if item.wait_until is not None and item.wait_until > moment:
                # a run the Supervisor put off ("check the deployment again in 10 minutes")
                continue
            holds_slot = item.status in _ACTIVE_VALUES
            takes_slot = not holds_slot and item.next_status in _ACTIVE_VALUES
            if takes_slot and active >= settings.concurrent_work_items:
                continue
            run = await _admit_one(session, item, holds_slot=holds_slot, now=moment)
            run_ids.append(run.id)
            holds_after = item.status in _ACTIVE_VALUES
            active += int(holds_after) - int(holds_slot)
            freed_slot = freed_slot or (holds_slot and not holds_after)
    Effects(stage_run_ids=run_ids, wake_admit=freed_slot).dispatch(dispatcher)
    return run_ids


def _poll_pending(item: WorkItem, settings: Settings, now: datetime) -> bool:
    """True for a deployment check that re-queued itself and whose poll interval has not passed."""
    return (
        item.status == WorkItemStatus.DEPLOYING.value
        and item.next_status == WorkItemStatus.DEPLOYING.value
        and item.queued_at is not None
        and item.queued_at + timedelta(seconds=settings.deploy_poll_seconds) > now
    )


async def _admit_one(session: AsyncSession, item: WorkItem, *, holds_slot: bool, now: datetime) -> StageRun:
    assert item.next_status is not None
    target = WorkItemStatus(item.next_status)
    stage = STAGE_FOR_STATUS[target]
    previous = await _current_run(session, item)
    run = StageRun(
        work_item_id=item.id,
        stage=stage.value,
        round=item.round,
        attempt=_attempt(previous, stage, item.round),
        status=StageRunStatus.DISPATCHED.value,
        dispatched_at=now,
    )
    session.add(run)
    await session.flush()
    before = item.status
    item.status = target.value
    item.next_status = None
    item.queued_at = None
    item.wait_until = None
    item.current_stage_run_id = run.id
    await session.flush()
    await step_log.append(
        session,
        work_item_id=item.id,
        stage=_STAGE,
        round=item.round,
        kind=StepKind.DECISION,
        input={"from": before, "stage": stage.value},
        rationale=_slot_rationale(holds_slot, target),
        decision=f"admit {target.value}",
        output={"status": item.status, "stage_run_id": str(run.id), "attempt": run.attempt},
        at=now,
    )
    await consolidate_safely(session, item.client_id, item.incident_id)
    return run


def _slot_rationale(holds_slot: bool, target: WorkItemStatus) -> str:
    if holds_slot:
        return "kept its slot"
    return "a slot is free" if target in ACTIVE_STATUSES else "waiting status: no slot needed"


def _attempt(previous: StageRun | None, stage: Stage, round: int) -> int:
    """Attempt 2 when the same stage in the same round just errored, else 1."""
    if (
        previous is not None
        and previous.stage == stage.value
        and previous.round == round
        and previous.result is not None
        and previous.result.get("kind") == "error"
    ):
        return previous.attempt + 1
    return 1


async def _current_run(session: AsyncSession, item: WorkItem) -> StageRun | None:
    if item.current_stage_run_id is None:
        return None
    return await stage_runs_repo.get_fresh(session, item.current_stage_run_id)


async def _state(
    session: AsyncSession, item: WorkItem, run: StageRun | None, now: datetime | None = None
) -> ItemState:
    question = await questions_repo.open_for_item(session, item.id)
    return ItemState(
        status=WorkItemStatus(item.status),
        round=item.round,
        attempt=run.attempt if run is not None else 1,
        queued=item.next_status is not None,
        open_question=(
            OpenQuestion(str(question.id), WorkItemStatus(question.resume_status))
            if question is not None
            else None
        ),
        summary=item.summary or {},
        pr_url=item.pr_url,
        head_sha=item.head_sha,
        now=None if now is None else now.isoformat(),
    )


async def item_state(
    session: AsyncSession, item: WorkItem, run: StageRun | None, now: datetime | None = None
) -> ItemState:
    """What a decision about `item` is made against (open question, round, summary, current attempt)."""
    return await _state(session, item, run, now)


async def apply_decision(
    session: AsyncSession,
    item: WorkItem,
    state: ItemState,
    decision: Decision,
    *,
    stage: str,
    trigger: str,
    now: datetime,
    details: Mapping[str, JsonValue] | None = None,
) -> Effects:
    """Write a decision made elsewhere (the Supervisor, the Dev Lead, a hard limit) exactly as `decide`'s are written:
    the item, the step log, the question or answer, the outbox events and the sub ledger, inside the caller's
    transaction. `details` (the decider's rule, model, tokens...) go into the decision's one step-log entry."""
    return await _apply(
        session, item, state, decision, stage=stage, trigger=trigger, now=now, details=details
    )


async def _stage_result(
    session: AsyncSession, stage_run_id: uuid.UUID, outcome: StageOutcome, settings: Settings, now: datetime
) -> Effects | None:
    item_id = await stage_runs_repo.work_item_id_of(session, stage_run_id)
    if item_id is None:
        return None
    item = await work_items_repo.get_locked(session, item_id)
    run = await stage_runs_repo.get_fresh(session, stage_run_id)
    if item is None or run is None:
        return None
    state = await _state(session, item, run, now)
    if item.current_stage_run_id != run.id or run.status != StageRunStatus.RUNNING.value:
        stale = Decision(
            label=f"ignored: stale {outcome.kind} outcome",
            rationale=f"the {run.stage} run is {run.status} or no longer current",
            ignored=True,
        )
        return await _apply(session, item, state, stale, stage=run.stage, trigger=outcome.kind, now=now)
    decision = decide(state, outcome, Limits(settings.max_rounds))
    if not decision.ignored:
        failed = outcome.kind in ("failed", "error")
        run.status = (StageRunStatus.FAILED if failed else StageRunStatus.SUCCEEDED).value
        run.finished_at = now
        run.result = outcome.model_dump(mode="json")
    return await _apply(session, item, state, decision, stage=run.stage, trigger=outcome.kind, now=now)


async def _apply(
    session: AsyncSession,
    item: WorkItem,
    state: ItemState,
    decision: Decision,
    *,
    stage: str,
    trigger: str,
    now: datetime,
    details: Mapping[str, JsonValue] | None = None,
) -> Effects:
    effects = Effects()
    if decision.ignored:
        await _log(
            session,
            item,
            state,
            decision,
            StepKind.CHECK,
            stage=stage,
            trigger=trigger,
            now=now,
            details=details,
        )
        return effects
    _write_item(item, decision, now)
    await session.flush()
    await _log(
        session,
        item,
        state,
        decision,
        StepKind.DECISION,
        stage=stage,
        trigger=trigger,
        now=now,
        details=details,
    )
    await _record_answer(session, item, decision, now)
    drafts = [(draft.type, draft.data) for draft in decision.events]
    if decision.question is not None:
        drafts.append(await _record_question(session, item, decision, now))
    for event_type, data in drafts:
        effects.event_ids.append((await outbox.emit(session, item, event_type, data, now=now)).event_id)
    if item.status in _TERMINAL_VALUES:
        await _abandon_current_run(session, item, now)
        effects.release_ids.append(item.id)
    leaves_slot = state.status in ACTIVE_STATUSES and item.status not in _ACTIVE_VALUES
    effects.wake_admit = decision.queue is not None or leaves_slot
    await consolidate_safely(session, item.client_id, item.incident_id)
    return effects


def _write_item(item: WorkItem, decision: Decision, now: datetime) -> None:
    if decision.round is not None:
        item.round = decision.round
    update = decision.update
    for name in _SCALAR_FIELDS:
        value = getattr(update, name)
        if value is not None:
            setattr(item, name, value)
    if update.summary is not None:
        item.summary = {**(item.summary or {}), **update.summary}
    if update.findings is not None:
        item.findings = update.findings
    if decision.status is not None:
        item.status = decision.status.value
        item.next_status = None
        item.queued_at = None
    if decision.queue is not None:
        item.next_status = decision.queue.value
        item.queued_at = now


async def _record_question(
    session: AsyncSession, item: WorkItem, decision: Decision, now: datetime
) -> tuple[EventType, dict[str, JsonValue]]:
    asked = decision.question
    assert asked is not None
    question = Question(
        work_item_id=item.id,
        stage=asked.stage.value,
        round=item.round,
        question=asked.question,
        resume_status=asked.resume_status.value,
        asked_at=now,
    )
    session.add(question)
    await session.flush()
    data: dict[str, JsonValue] = {
        "question_id": str(question.id),
        "question": asked.question,
        "stage": asked.stage.value,
        "reminder": False,
    }
    return EventType.NEEDS_INFO, data


async def _record_answer(session: AsyncSession, item: WorkItem, decision: Decision, now: datetime) -> None:
    if decision.answer is None:
        return
    question = await questions_repo.open_for_item(session, item.id)
    assert question is not None
    question.answered_at = now
    question.answer = decision.answer.text
    question.answered_by = decision.answer.answered_by


async def _abandon_current_run(session: AsyncSession, item: WorkItem, now: datetime) -> None:
    if item.current_stage_run_id is None:
        return
    run = await stage_runs_repo.get_fresh(session, item.current_stage_run_id, lock=True)
    if run is not None and run.status in (StageRunStatus.DISPATCHED.value, StageRunStatus.RUNNING.value):
        run.status = StageRunStatus.ABANDONED.value
        run.finished_at = now


async def _log(
    session: AsyncSession,
    item: WorkItem,
    state: ItemState,
    decision: Decision,
    kind: StepKind,
    *,
    stage: str,
    trigger: str,
    now: datetime,
    details: Mapping[str, JsonValue] | None = None,
) -> None:
    await step_log.append(
        session,
        work_item_id=item.id,
        stage=stage,
        round=item.round,
        kind=kind,
        input={"trigger": trigger, "status": state.status.value, "round": state.round, **(details or {})},
        rationale=decision.rationale,
        decision=decision.label,
        output={"status": item.status, "next_status": item.next_status, "round": item.round},
        at=now,
    )
