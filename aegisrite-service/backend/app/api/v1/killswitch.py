"""The kill switch (BR-GOV-01 to 04, TRD 15.2).

Anyone signed in can see it. Admins, Operators, On-Call and SecOps can turn it on; only an
Admin who signed in recently can turn it off, which re-evaluates held incidents in priority
order.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.repositories.incident_repo import IncidentRepository
from app.schemas.agent import KillswitchRead, KillswitchReleased, ReasonIn
from app.schemas.audit import AuditActor
from app.schemas.auth import KILLSWITCH_OFF_ROLES, KILLSWITCH_ON_ROLES, CurrentUser
from app.schemas.common import APIResponse
from app.services.incident_control import release_held_incidents
from app.services.killswitch_service import get_killswitch, set_killswitch

router = APIRouter(tags=["governance"])

Session = Annotated[AsyncSession, Depends(get_db)]


@router.get(
    "/killswitch",
    response_model=APIResponse[KillswitchRead],
    dependencies=[Depends(get_current_user)],
)
async def read_killswitch(session: Session) -> APIResponse[KillswitchRead]:
    """The kill switch's state, shown in the header on every screen (BR-GOV-02)."""
    state = await get_killswitch(session)
    return APIResponse(success=True, data=KillswitchRead.model_validate(state))


@router.post("/killswitch:activate", response_model=APIResponse[KillswitchRead])
async def activate_killswitch(
    body: ReasonIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role(*KILLSWITCH_ON_ROLES))],
) -> APIResponse[KillswitchRead]:
    """Stop every action everywhere, at once (decision E12). Detection carries on."""
    state = await set_killswitch(
        session,
        on=True,
        reason=body.reason.strip(),
        actor=AuditActor.user(user.email),
        refuse_if_unchanged=True,
    )
    return APIResponse(success=True, data=KillswitchRead.model_validate(state))


@router.post("/killswitch:release", response_model=APIResponse[KillswitchReleased])
async def release_killswitch(
    body: ReasonIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role(*KILLSWITCH_OFF_ROLES, fresh=True))],
) -> APIResponse[KillswitchReleased]:
    """Let actions run again. Held incidents re-evaluate, highest priority first."""
    state = await set_killswitch(
        session,
        on=False,
        reason=body.reason.strip(),
        actor=AuditActor.user(user.email),
        refuse_if_unchanged=True,
    )
    held = await IncidentRepository(session).list_held()
    signalled = await release_held_incidents(held)
    return APIResponse(
        success=True,
        data=KillswitchReleased(
            killswitch=KillswitchRead.model_validate(state), incidents_signalled=signalled
        ),
    )
