import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import models as ai
from app.api.deps import get_current_user, get_db, require_any_role
from app.api.v1.ai_models import model_error
from app.core.agent_keys import SDLC_CODER, SDLC_CODING_AGENTS, SDLC_REVIEWER
from app.core.errors import HTTP_422, AppError
from app.models.agent import Agent
from app.repositories.agent_repo import AgentRepository, agent_status
from app.repositories.incident_repo import IncidentRepository
from app.schemas.agent import (
    AgentControlRead,
    AgentRead,
    AgentRunDetail,
    AgentRunRead,
    AgentScopeIn,
    AgentStepRead,
    DetectionModeIn,
    DetectionModeRead,
    PauseResult,
)
from app.schemas.ai_model import AgentModelIn
from app.schemas.audit import AuditActor
from app.schemas.auth import PAUSE_ROLES, RESUME_ROLES, CurrentUser
from app.schemas.common import APIResponse
from app.services.detection_modes import (
    DetectionModeError,
    EnvironmentMode,
    all_modes,
    set_mode,
)
from app.services.governance_service import list_controls, set_agent_paused
from app.services.incident_control import release_held_incidents
from app.workflows import lifecycle

# The Agents screen arrives in P3. Admins and Operators, and from P2 On-Call and SecOps (who
# can pause agents), can read the registry (BRD 2.3).
router = APIRouter(prefix="/agents", tags=["agents"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
Reader = Depends(require_any_role("Admin", "Operator", "OnCall", "SecOps"))
DETECT_AGENT = "detect"


def _read(
    agent: Agent,
    decisions: dict[str, int],
    now: datetime,
    models: dict[uuid.UUID, str],
    modes: list[EnvironmentMode],
    warning: str | None = None,
) -> AgentRead:
    detection = agent.key == DETECT_AGENT
    return AgentRead(
        key=agent.key,
        name=agent.name,
        identity=agent.identity,
        kind=agent.kind,
        autonomy_max=agent.autonomy_max,
        status=agent_status(  # type: ignore[arg-type]
            agent,
            now,
            needs_model=agent.key in ai.LINKABLE_AGENTS,
            off_everywhere=detection and all(m.mode == "off" for m in modes),
        ),
        last_heartbeat_at=agent.last_heartbeat_at,
        decisions_24h=decisions.get(agent.key, 0),
        description=agent.description,
        triggered_by=agent.triggered_by,
        tools=agent.tools,
        guardrails=agent.guardrails,
        uses_model=agent.key in ai.LINKABLE_AGENTS,
        ai_model_id=agent.ai_model_id,
        ai_model=models.get(agent.ai_model_id) if agent.ai_model_id else None,
        requires_coding_fit=agent.key in SDLC_CODING_AGENTS,
        must_differ_from=SDLC_CODER if agent.key == SDLC_REVIEWER else None,
        modes=[DetectionModeRead(**vars(m)) for m in modes] if detection else None,
        warnings=[warning] if warning and agent.key in (SDLC_CODER, SDLC_REVIEWER) else [],
    )


async def _model_names(session: AsyncSession) -> dict[uuid.UUID, str]:
    return {row.id: row.name for row in await ai.models(session)}


async def _agent_or_404(repo: AgentRepository, key: str) -> Agent:
    agent = await repo.get(key)
    if agent is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="AGENT_NOT_FOUND",
            message=f"No agent called {key}",
        )
    return agent


@router.get("", response_model=APIResponse[list[AgentRead]], dependencies=[Reader])
async def list_agents(session: Session) -> APIResponse[list[AgentRead]]:
    """Every agent with its identity, status, last heartbeat and decisions in the last 24 h."""
    repo = AgentRepository(session)
    decisions = await repo.decisions_last_24h()
    now = datetime.now(UTC)
    agents = await repo.list_agents()
    models = await _model_names(session)
    modes = await all_modes(session)
    warning = await ai.independence_warning(session)
    return APIResponse(
        success=True, data=[_read(a, decisions, now, models, modes, warning) for a in agents]
    )


@router.get("/{key}", response_model=APIResponse[AgentRead], dependencies=[Reader])
async def get_agent(key: str, session: Session) -> APIResponse[AgentRead]:
    repo = AgentRepository(session)
    agent = await _agent_or_404(repo, key)
    decisions = await repo.decisions_last_24h()
    models = await _model_names(session)
    modes = await all_modes(session)
    warning = await ai.independence_warning(session)
    return APIResponse(
        success=True, data=_read(agent, decisions, datetime.now(UTC), models, modes, warning)
    )


@router.put(
    "/detect/modes/{product}/{environment}",
    response_model=APIResponse[list[DetectionModeRead]],
)
async def set_detection_mode(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    environment: Annotated[str, Path(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")],
    body: DetectionModeIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))],
) -> APIResponse[list[DetectionModeRead]]:
    """The Detect agent's mode in one environment: off, shadow (its verdicts are recorded
    beside the fallback's, which acts) or live (they act). The next candidate follows it, with
    no restart. Audited."""
    try:
        await set_mode(
            session, product, environment, body.mode, actor=user.email, reason=body.reason
        )
    except DetectionModeError as exc:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND
            if exc.code == "ENVIRONMENT_NOT_FOUND"
            else HTTP_422,
            code=exc.code,
            message=str(exc),
        ) from exc
    await session.commit()
    return APIResponse(
        success=True, data=[DetectionModeRead(**vars(m)) for m in await all_modes(session)]
    )


@router.post("/{key}:set-model", response_model=APIResponse[AgentRead])
async def set_agent_model(
    key: str,
    body: AgentModelIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))],
) -> APIResponse[AgentRead]:
    """Choose the AI model the agent calls (story M-05), from the models set up under AI
    models; null leaves it without one, and its fallback decides. Only agents that call a model
    have one. Takes effect within seconds; audited."""
    try:
        agent = await ai.link_agent(
            session, key, body.model_id, actor=user.email, reason=body.reason
        )
    except ai.ModelError as exc:
        raise model_error(exc) from exc
    await session.commit()
    repo = AgentRepository(session)
    decisions = await repo.decisions_last_24h()
    models = await _model_names(session)
    modes = await all_modes(session)
    warning = await ai.independence_warning(session)
    return APIResponse(
        success=True, data=_read(agent, decisions, datetime.now(UTC), models, modes, warning)
    )


@router.get("/{key}/runs", response_model=APIResponse[list[AgentRunRead]], dependencies=[Reader])
async def list_agent_runs(
    key: str, session: Session, limit: int = Query(default=50, ge=1, le=200)
) -> APIResponse[list[AgentRunRead]]:
    """The agent's run history, newest first (TRD 6.8)."""
    repo = AgentRepository(session)
    agent = await _agent_or_404(repo, key)
    runs = await repo.list_runs(agent, limit=limit)
    return APIResponse(success=True, data=[AgentRunRead.model_validate(r) for r in runs])


@router.get(
    "/{key}/runs/{run_id}", response_model=APIResponse[AgentRunDetail], dependencies=[Reader]
)
async def get_agent_run(
    key: str, run_id: Annotated[uuid.UUID, Path()], session: Session
) -> APIResponse[AgentRunDetail]:
    """One run of the agent with its steps in order: digests of what each read and produced,
    and the model's reasoning (redacted, at most 2,000 characters) where there was one."""
    repo = AgentRepository(session)
    agent = await _agent_or_404(repo, key)
    run = await repo.get_run(agent, run_id)
    if run is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="AGENT_RUN_NOT_FOUND",
            message=f"The {agent.name} has no run {run_id}",
        )
    steps = await repo.run_steps(run)
    return APIResponse(
        success=True,
        data=AgentRunDetail(
            **AgentRunRead.model_validate(run).model_dump(),
            steps=[AgentStepRead.model_validate(step) for step in steps],
        ),
    )


@router.get(
    "/{key}/controls", response_model=APIResponse[list[AgentControlRead]], dependencies=[Reader]
)
async def get_agent_controls(key: str, session: Session) -> APIResponse[list[AgentControlRead]]:
    """Where the agent is paused or forced into Shadow, and what it may run, by scope."""
    return APIResponse(success=True, data=await list_controls(session, key))


@router.post("/{key}:pause", response_model=APIResponse[PauseResult])
async def pause_agent(
    key: str,
    body: AgentScopeIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role(*PAUSE_ROLES))],
) -> APIResponse[PauseResult]:
    """Pause the agent everywhere, in a product or in an environment (BR-AGT-03). Its
    actions hold at once; detection carries on."""
    control = await set_agent_paused(
        session,
        agent_key=key,
        product=body.product,
        environment=body.environment,
        paused=True,
        actor=AuditActor.user(user.email),
        reason=body.reason.strip(),
    )
    return APIResponse(success=True, data=PauseResult(control=control))


@router.post("/{key}:resume", response_model=APIResponse[PauseResult])
async def resume_agent(
    key: str,
    body: AgentScopeIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role(*RESUME_ROLES, fresh=True))],
) -> APIResponse[PauseResult]:
    """Resume the agent in a scope (Admin, recent sign-in). Incidents it held re-evaluate,
    highest priority first. A second Admin's approval arrives in P3 (BR-AGT-04)."""
    control = await set_agent_paused(
        session,
        agent_key=key,
        product=body.product,
        environment=body.environment,
        paused=False,
        actor=AuditActor.user(user.email),
        reason=body.reason.strip(),
    )
    held = await IncidentRepository(session).list_held()
    signalled = await release_held_incidents(held, lifecycle.WAIT_AGENT)
    return APIResponse(
        success=True, data=PauseResult(control=control, incidents_signalled=signalled)
    )
