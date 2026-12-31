"""Signals from outside (the code host, the client, the clock) for a work item whose graph decides.

A person's final word is written at once, exactly as before: a cancel, and "the environment is fixed". Everything else
(a CI result, a merge, a closed pull request, change requests, an answer, a timeout) is kept in the item's inbox and
its graph is woken: the Supervisor sees the signal at its next decision and decides what it means. A signal the v5
flow would ignore for the item's status is dropped first, with the v5 flow's words (a CI result for a commit the branch
is no longer at, an answer to another question, a change request while CI has not reported, a merge while the item is
not waiting on its pull request, ...): the code filters what reaches the Supervisor, as before.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import TERMINAL_STATUSES, StepKind
from aegis_sdlc.models.tables import InboxSignal, Question, WorkItem
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.machine import ItemState, Limits, decide
from aegis_sdlc.pipeline.outcomes import Answer, Cancel, EnvironmentResolved, Signal, parse_signal
from aegis_sdlc.pipeline.service import Effects
from aegis_sdlc.repositories import inbox
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.services import step_log
from aegis_sdlc.tasks.dispatch import TaskDispatcher

STEP_STAGE = "supervisor"
logger = logging.getLogger(__name__)


def written_at_once(signal: Signal) -> bool:
    """A person's final word: written on the item at once, as the v5 flow writes it."""
    return isinstance(signal, (Cancel, EnvironmentResolved))


async def keep_for_graph(
    session: AsyncSession, item: WorkItem, state: ItemState, signal: Signal, now: datetime, limits: Limits
) -> Effects:
    """Keep a signal for the item's graph (in the caller's transaction) and wake the graph after the commit."""
    effects = Effects()
    # the v5 flow's status rules decide which signals mean anything now (its words, which the console and the audit
    # readers know)
    v5 = decide(state, signal, limits)
    if v5.ignored:
        await _log(session, item, signal.kind, v5.label, now, kind=StepKind.CHECK)
        return effects
    if isinstance(signal, Answer):
        question = await questions_repo.open_for_item(session, item.id)
        if question is None or str(question.id) != signal.question_id:
            label = f"ignored: {signal.kind} while {item.status}"
            await _log(session, item, signal.kind, label, now, kind=StepKind.CHECK)
            return effects
        question.answered_at = now
        question.answer = signal.text
        question.answered_by = signal.answered_by
    await inbox.keep(session, item.id, signal.model_dump(mode="json"), now)
    await _log(session, item, signal.kind, "kept for the Supervisor", now, kind=StepKind.EVENT)
    effects.resume_ids.append(item.id)
    return effects


async def _log(
    session: AsyncSession, item: WorkItem, trigger: str, decision: str, now: datetime, *, kind: StepKind
) -> None:
    logger.info(
        f"signal {decision}",
        extra={"context": {"work_item_id": str(item.id), "signal": trigger, "status": item.status}},
    )
    await step_log.append(
        session,
        work_item_id=item.id,
        stage=STEP_STAGE,
        round=item.round,
        kind=kind,
        input={"trigger": trigger, "status": item.status},
        rationale=f"{trigger} arrived while {item.status}",
        decision=decision,
        output={},
        at=now,
    )


async def hand_over_to_pipeline(
    factory: async_sessionmaker[AsyncSession],
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime,
) -> int:
    """With the graph switched off (`SDLC_ORCHESTRATOR=pipeline`): apply through the v5 flow, once and oldest first,
    the signals a work item's graph has not acted on: kept but not taken, or taken after the graph's last decision
    (its model was down, say). An answer the graph recorded on its question is recorded again by the v5 flow, which
    then sends the item back to the stage that asked.

    Returns:
        How many signals were applied.
    """
    pending = (
        sa.select(InboxSignal.id, InboxSignal.work_item_id)
        .join(WorkItem, WorkItem.id == InboxSignal.work_item_id)
        .where(
            InboxSignal.handed_over_at.is_(None),
            WorkItem.status.not_in([s.value for s in TERMINAL_STATUSES]),
            sa.or_(
                InboxSignal.taken_at.is_(None),
                WorkItem.last_decision_at.is_(None),
                InboxSignal.taken_at > WorkItem.last_decision_at,
            ),
        )
        .order_by(InboxSignal.id)
    )
    async with factory() as session:
        rows = [(row.id, row.work_item_id) for row in await session.execute(pending)]
    applied = 0
    for signal_id, work_item_id in rows:
        async with factory() as session, session.begin():
            row = await session.get(InboxSignal, signal_id, with_for_update=True)
            if row is None or row.handed_over_at is not None:
                continue
            signal = parse_signal(json.dumps(row.signal))
            if isinstance(signal, Answer):
                await _reopen(session, signal)
            effects = await service.apply_signal(session, work_item_id, signal, settings=settings, now=now)
            row.handed_over_at = now
            row.taken_at = row.taken_at or now
        effects.dispatch(dispatcher)
        applied += 1
        logger.info(
            "signal handed over to the v5 flow",
            extra={"context": {"work_item_id": str(work_item_id), "signal": signal.kind}},
        )
    return applied


async def _reopen(session: AsyncSession, answer: Answer) -> None:
    """Undo the graph's record of an answer, so the v5 flow records it (and resumes the stage that asked)."""
    try:
        question_id = uuid.UUID(answer.question_id)
    except ValueError:
        return
    question = await session.get(Question, question_id, with_for_update=True)
    if question is not None and question.answer == answer.text:
        question.answered_at = None
        question.answer = None
        question.answered_by = None
