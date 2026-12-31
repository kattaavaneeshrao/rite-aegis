"""Agent pause and resume (BR-AGT-03, BR-AGT-04) and environment modes (BR-APP-13).

A pause applies to an agent everywhere, in one product, or in one environment. It is a flag on
the agent's controls for that scope; the gate reads it live at every decision (check 2), so
detection carries on while nothing is proposed or run. Every change is audited with a reason.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import HTTP_422, AppError
from app.integrations.maps import latest
from app.models.agent import Agent, AgentControl
from app.models.catalog import Action
from app.models.product import Environment, Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.agent import AgentControlRead
from app.schemas.audit import AuditActor

EMPTY_LIMITS: dict[str, Any] = {
    "per_hour": None,
    "per_action_entities": None,
    "windows": [],
    "freezes": [],
}
# An Admin sets these from the console or the CLI (story M-11, superseding decision E1's
# Safe-Mode-only rule at the product owner's request, 18 Oct 2026).
MODES = ("shadow", "supervised", "autonomous")
SETTABLE_MODES = MODES


async def _agent(session: AsyncSession, key: str) -> Agent:
    agent = (await session.execute(select(Agent).where(Agent.key == key))).scalar_one_or_none()
    if agent is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="AGENT_NOT_FOUND",
            message=f"No agent called {key}",
        )
    return agent


async def _scope_ids(
    session: AsyncSession, product: str | None, environment: str | None
) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    if product is None:
        return None, None
    found = (
        await session.execute(select(Product).where(Product.key == product.upper()))
    ).scalar_one_or_none()
    if found is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PRODUCT_NOT_FOUND",
            message=f"No product {product}",
        )
    if environment is None:
        return found.id, None
    env = (
        await session.execute(
            select(Environment).where(
                Environment.product_id == found.id, Environment.key == environment.upper()
            )
        )
    ).scalar_one_or_none()
    if env is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"No environment {environment} in {product}",
        )
    return found.id, env.id


async def list_controls(session: AsyncSession, agent_key: str) -> list[AgentControlRead]:
    agent = await _agent(session, agent_key)
    stmt = (
        select(AgentControl, Product.key, Environment.key)
        .outerjoin(Product, AgentControl.product_id == Product.id)
        .outerjoin(Environment, AgentControl.environment_id == Environment.id)
        .where(AgentControl.agent_id == agent.id)
        .order_by(AgentControl.product_id.is_(None).desc(), Product.key, Environment.key)
    )
    return [_control_read(row[0], row[1], row[2]) for row in (await session.execute(stmt)).all()]


def _control_read(
    control: AgentControl, product: str | None, environment: str | None
) -> AgentControlRead:
    return AgentControlRead(
        product=product,
        environment=environment,
        paused=control.paused,
        forced_shadow=control.forced_shadow,
        allow_list=list(control.allow_list),
        updated_by=control.updated_by,
        updated_at=control.updated_at,
    )


async def set_agent_paused(
    session: AsyncSession,
    *,
    agent_key: str,
    product: str | None,
    environment: str | None,
    paused: bool,
    actor: AuditActor,
    reason: str,
) -> AgentControlRead:
    """Pause or resume an agent in one scope, audited as AGENT_PAUSED or AGENT_RESUMED."""
    agent = await _agent(session, agent_key)
    product_id, environment_id = await _scope_ids(session, product, environment)
    control = (
        await session.execute(
            select(AgentControl)
            .where(
                AgentControl.agent_id == agent.id,
                AgentControl.product_id.is_(None)
                if product_id is None
                else AgentControl.product_id == product_id,
                AgentControl.environment_id.is_(None)
                if environment_id is None
                else AgentControl.environment_id == environment_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    scope = _describe(product, environment)

    if control is None:
        if not paused:
            raise _conflict("NOT_PAUSED", f"{agent.name} is not paused {scope}")
        # A new scope starts from the controls that applied there until now, so pausing never
        # changes what the agent may do once resumed.
        inherited = await _covering_control(session, agent, product_id)
        control = AgentControl(
            id=uuid.uuid4(),
            agent_id=agent.id,
            product_id=product_id,
            environment_id=environment_id,
            paused=True,
            forced_shadow=False,
            allow_list=list(inherited.allow_list) if inherited else [],
            limits=dict(inherited.limits) if inherited else dict(EMPTY_LIMITS),
            updated_by=actor.name,
        )
        session.add(control)
    elif control.paused == paused:
        code, state = (
            ("ALREADY_PAUSED", "already paused") if paused else ("NOT_PAUSED", "not paused")
        )
        raise _conflict(code, f"{agent.name} is {state} {scope}")
    else:
        control.paused = paused
        control.updated_by = actor.name

    await AuditRepository(session).append_block(
        "AGENT_PAUSED" if paused else "AGENT_RESUMED",
        {"agent": agent.key, "product": product, "environment": environment},
        actor=actor,
        target_type="agent",
        target_id=agent.key,
        reason=reason,
    )
    await session.commit()
    await session.refresh(control)
    return _control_read(
        control, product.upper() if product else None, environment.upper() if environment else None
    )


async def _covering_control(
    session: AsyncSession, agent: Agent, product_id: uuid.UUID | None
) -> AgentControl | None:
    """The most specific existing control above a new scope: the product's, then global."""
    candidates = (
        await session.execute(
            select(AgentControl).where(
                AgentControl.agent_id == agent.id,
                AgentControl.environment_id.is_(None),
            )
        )
    ).scalars()
    by_product = {control.product_id: control for control in candidates}
    if product_id is not None and product_id in by_product:
        return by_product[product_id]
    return by_product.get(None)


PLANNING_AGENT = "planning"


async def set_allow_list(
    session: AsyncSession, *, product: str, actions: list[str], actor: AuditActor, reason: str
) -> list[str]:
    """Which of the application's actions the planning agent may propose and run (the user's
    call, 15-Oct: an Admin decides it in Governance). It applies to the application
    and to each of its environments' controls, audited as ALLOW_LIST_CHANGED with the reason.
    The gate still checks each run: the kill switch, the mode, a pause, the precondition."""
    agent = await _agent(session, PLANNING_AGENT)
    product_id, _ = await _scope_ids(session, product, None)
    wanted = sorted(set(actions))
    known = set(
        (
            await session.execute(
                select(Action.code).where(Action.product_id == product_id, Action.enabled)
            )
        ).scalars()
    )
    unknown = [code for code in wanted if code not in known]
    if unknown:
        raise AppError(
            status_code=HTTP_422,
            code="UNKNOWN_ACTIONS",
            message=f"{product} has no enabled action {', '.join(unknown)}",
            details={"unknown": unknown},
        )
    controls = list(
        (
            await session.execute(
                select(AgentControl)
                .where(AgentControl.agent_id == agent.id, AgentControl.product_id == product_id)
                .with_for_update()
            )
        ).scalars()
    )
    own = next((c for c in controls if c.environment_id is None), None)
    if own is None:
        own = AgentControl(
            id=uuid.uuid4(),
            agent_id=agent.id,
            product_id=product_id,
            environment_id=None,
            paused=False,
            forced_shadow=False,
            allow_list=[],
            limits=dict(EMPTY_LIMITS),
            updated_by=actor.name,
        )
        session.add(own)
        controls.append(own)
    before = sorted(own.allow_list)
    if before == wanted:
        raise _conflict("ALLOW_LIST_UNCHANGED", f"{product}'s allowed actions are already these")
    for control in controls:
        control.allow_list = wanted
        control.updated_by = actor.name
    await AuditRepository(session).append_block(
        "ALLOW_LIST_CHANGED",
        {"product": product.upper(), "before": before, "after": wanted},
        actor=actor,
        target_type="product",
        target_id=product.upper(),
        reason=reason,
    )
    await session.commit()
    return wanted


async def _action_endpoint(session: AsyncSession, env: Environment) -> str | None:
    """The name of the saved map's Action endpoint, if it has one."""
    version = await latest(session, env.id)
    for component in version.body["components"] if version is not None else []:
        if component["type"] == "actions":
            return str(component["name"])
    return None


@dataclass(frozen=True)
class EnvironmentChange:
    mode: str
    previous_mode: str


async def change_environment(
    session: AsyncSession,
    *,
    product: str,
    environment: str,
    mode: str,
    actor: AuditActor,
    reason: str,
) -> EnvironmentChange:
    """An environment's mode (BR-APP-13): Shadow, Supervised or Autonomous. Commits; audited
    with the reason. Approved fixes go to the Action endpoint on the environment's saved map;
    Autonomous needs one there, since auto-tier fixes then run without a person."""
    if mode not in MODES:
        raise _conflict("MODE_NOT_ALLOWED", f"A mode is one of {', '.join(MODES)}")
    product_id, environment_id = await _scope_ids(session, product, environment)
    env = await session.get(Environment, environment_id, with_for_update=True)
    if env is None or product_id is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"No environment {environment} in {product}",
        )
    name = f"{product.upper()}/{environment.upper()}"
    before = env.mode
    if mode == before:
        raise _conflict("ENVIRONMENT_UNCHANGED", f"{name} is already {mode}")
    if mode == "autonomous" and await _action_endpoint(session, env) is None:
        raise _conflict(
            "NO_ACTION_ENDPOINT",
            f"Save an Action endpoint on {name}'s map before making it Autonomous",
        )
    env.mode = mode
    await AuditRepository(session).append_block(
        "ENVIRONMENT_MODE_CHANGED",
        {
            "product": product.upper(),
            "environment": environment.upper(),
            "from": before,
            "to": mode,
        },
        actor=actor,
        target_type="environment",
        target_id=name,
        reason=reason,
    )
    await session.commit()
    return EnvironmentChange(mode, before)


async def set_environment_mode(
    session: AsyncSession,
    *,
    product: str,
    environment: str,
    mode: str,
    actor: AuditActor,
    reason: str,
) -> str:
    """The CLI's set-mode: change_environment with a mode alone. Returns the previous mode."""
    changed = await change_environment(
        session, product=product, environment=environment, mode=mode, actor=actor, reason=reason
    )
    return changed.previous_mode


def _describe(product: str | None, environment: str | None) -> str:
    if product is None:
        return "everywhere"
    if environment is None:
        return f"in {product.upper()}"
    return f"in {product.upper()}/{environment.upper()}"


def _conflict(code: str, message: str) -> AppError:
    return AppError(status_code=status.HTTP_409_CONFLICT, code=code, message=message)
