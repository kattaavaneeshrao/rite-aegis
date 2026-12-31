"""Stop and resume work, globally or for one client.

A stop pauses: `admit` starts nothing for the stopped scope, runs already in progress finish and
their outcome is applied, and whatever they queue waits in `next_status`. Intake, answers,
cancels and Git signals carry on. Resuming dispatches `orchestrator.admit`.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.repositories import control as control_repo
from aegis_sdlc.services import step_log
from aegis_sdlc.tasks.dispatch import TaskDispatcher

_STAGE = "control"


async def _log(
    session: AsyncSession, decision: str, rationale: str, scope: dict[str, JsonValue], now: datetime
) -> None:
    await step_log.append(
        session,
        work_item_id=None,
        stage=_STAGE,
        round=0,
        kind=StepKind.DECISION,
        input=scope,
        rationale=rationale,
        decision=decision,
        output={},
        at=now,
    )


async def set_global_stop(
    factory: async_sessionmaker[AsyncSession],
    *,
    stopped: bool,
    by: str,
    reason: str | None,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> None:
    """Stop or resume all work, with a step-log entry. Resuming dispatches an admit pass.

    Args:
        factory: Session factory (the function owns its transaction).
        stopped: True to stop, False to resume.
        by: Who changed it.
        reason: Why it was stopped (ignored on resume).
        dispatcher: Enqueues the admit pass after a resume.
        now: Current time; defaults to the system clock.
    """
    moment = now or datetime.now(UTC)
    async with factory() as session, session.begin():
        row = await control_repo.get_global(session)
        row.stopped = stopped
        row.reason = reason if stopped else None
        row.changed_by = by
        row.changed_at = moment
        verb = "stop" if stopped else "resume"
        await _log(session, f"{verb} all work", reason or "resumed", {"scope": "global", "by": by}, moment)
    if not stopped:
        dispatcher.enqueue_admit()


async def set_client_stop(
    factory: async_sessionmaker[AsyncSession],
    *,
    client_id: str,
    stopped: bool,
    by: str,
    reason: str | None,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> bool:
    """Stop or resume one client's work, with a step-log entry. Returns False for an unknown client."""
    moment = now or datetime.now(UTC)
    async with factory() as session, session.begin():
        if not await clients_repo.set_stopped(session, client_id, stopped=stopped, reason=reason):
            return False
        verb = "stop" if stopped else "resume"
        await _log(
            session,
            f"{verb} client {client_id}",
            reason or "resumed",
            {"scope": "client", "client_id": client_id, "by": by},
            moment,
        )
    if not stopped:
        dispatcher.enqueue_admit()
    return True
