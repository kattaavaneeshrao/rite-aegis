"""Reads and sets the kill switch (BR-GOV-01 to 04, decision E12).

Turning it on or off writes the state and its audit block in one transaction. The executor
reads the switch live in the same step as every call, so a call that starts after the switch
turns on is refused. The console's button and the admin CLI both come here.
"""

from datetime import UTC, datetime

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.killswitch import KillswitchState
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor


async def get_killswitch(session: AsyncSession) -> KillswitchState:
    state = await session.get(KillswitchState, 1)
    if state is None:
        raise AppError(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            code="KILLSWITCH_MISSING",
            message="The kill switch state is missing; every action holds until it is restored",
        )
    return state


async def set_killswitch(
    session: AsyncSession,
    *,
    on: bool,
    reason: str,
    actor: AuditActor,
    refuse_if_unchanged: bool = False,
) -> KillswitchState:
    """Turn the kill switch on or off with a reason, audited as KILLSWITCH_ACTIVATED or
    KILLSWITCH_RELEASED. The caller signals held incidents after a release."""
    state = await session.get(KillswitchState, 1, with_for_update=True)
    if state is not None and state.on == on and refuse_if_unchanged:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="KILLSWITCH_ALREADY_ON" if on else "KILLSWITCH_ALREADY_OFF",
            message=f"The kill switch is already {'on' if on else 'off'}",
        )
    if state is None:
        state = KillswitchState(id=1, on=on, reason=reason, changed_by=actor.name)
        session.add(state)
    else:
        state.on = on
        state.reason = reason
        state.changed_by = actor.name
        state.changed_at = datetime.now(UTC)
    await AuditRepository(session).append_block(
        "KILLSWITCH_ACTIVATED" if on else "KILLSWITCH_RELEASED",
        {"on": on},
        actor=actor,
        target_type="killswitch",
        target_id="global",
        reason=reason,
    )
    await session.commit()
    return state
