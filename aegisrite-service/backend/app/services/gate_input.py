"""Builds the decision gate's input from live state (decision D10).

The kill switch, pauses, forced shadow, allow-lists and limits are read from the database at
decision time and passed to the gate, so a change applies to the very next decision.
"""

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.action_run import ActionRun
from app.models.agent import Agent, AgentControl
from app.models.catalog import Action
from app.models.incident import Incident
from app.models.killswitch import KillswitchState
from app.models.product import Environment, Product
from app.schemas.gate import (
    DecisionInput,
    GateAction,
    GateApproval,
    GateCounters,
    GateKillswitch,
    GateLimits,
    ScopeEntry,
)

logger = logging.getLogger(__name__)

UNREADABLE_KILLSWITCH = GateKillswitch(on=True, unreadable=True)


async def read_killswitch(session_factory: async_sessionmaker[AsyncSession]) -> GateKillswitch:
    """Read the kill switch in its own session. If it can't be read, it is on (TRD 18.4)."""
    try:
        async with session_factory() as session:
            state = await session.get(KillswitchState, 1)
    except Exception:
        logger.exception("Kill switch could not be read; treating it as on")
        return UNREADABLE_KILLSWITCH
    if state is None:
        logger.error("Kill switch row is missing; treating it as on")
        return UNREADABLE_KILLSWITCH
    return GateKillswitch(on=state.on, unreadable=False)


async def build_gate_input(
    session: AsyncSession,
    *,
    agent: Agent,
    incident: Incident,
    environment: Environment,
    action: Action,
    killswitch: GateKillswitch,
    now: datetime,
    approval: GateApproval | None = None,
    tier: str | None = None,
) -> DecisionInput:
    """Raises pydantic.ValidationError if the stored state doesn't make a valid input.
    `approval` is passed for the gate's last check before an approved action runs. `tier`
    replaces the incident's for a plan a person asked for, which is always `approve`."""
    controls = await controls_for(session, agent, incident)
    most_specific = controls[0][0] if controls else None
    limits: dict[str, Any] = most_specific.limits if most_specific else {}

    return DecisionInput(
        now=now,
        product=incident.product,
        environment=incident.environment,
        entity=incident.entity,
        rule=incident.rule_id,
        agent=agent.key,
        tier=tier or incident.tier,  # type: ignore[arg-type]  # constrained by ck_incidents_tier
        env_mode=environment.mode,  # type: ignore[arg-type]  # constrained by ck_environments_mode
        action=GateAction(id=action.code, enabled=action.enabled, entity_count=1),
        approval=approval or GateApproval(present=False),
        killswitch=killswitch,
        agent_pauses=[_scope(agent, product, env) for c, product, env in controls if c.paused],
        # Security holds arrive with BRD release R6; until then nothing is held.
        holds=[],
        forced_shadow=[
            _scope(agent, product, env) for c, product, env in controls if c.forced_shadow
        ],
        allow_list=list(most_specific.allow_list) if most_specific else [],
        limits=GateLimits.model_validate(limits),
        counters=GateCounters(
            actions_last_hour=await actions_last_hour(session, incident=incident, now=now)
        ),
    )


async def actions_last_hour(session: AsyncSession, *, incident: Incident, now: datetime) -> int:
    """Actions called in this product environment in the hour before `now` (limit per_hour)."""
    stmt = (
        select(func.count())
        .select_from(ActionRun)
        .where(
            ActionRun.product == incident.product,
            ActionRun.environment == incident.environment,
            ActionRun.started_at.is_not(None),
            ActionRun.started_at > now - timedelta(hours=1),
        )
    )
    return int((await session.execute(stmt)).scalar_one())


async def controls_for(
    session: AsyncSession, agent: Agent, incident: Incident
) -> list[tuple[AgentControl, str | None, str | None]]:
    """This agent's controls that apply here, most specific first."""
    stmt = (
        select(AgentControl, Product.key, Environment.key)
        .outerjoin(Product, AgentControl.product_id == Product.id)
        .outerjoin(Environment, AgentControl.environment_id == Environment.id)
        .where(
            AgentControl.agent_id == agent.id,
            or_(AgentControl.product_id.is_(None), AgentControl.product_id == incident.product_id),
            or_(
                AgentControl.environment_id.is_(None),
                AgentControl.environment_id == incident.environment_id,
            ),
        )
        .order_by(AgentControl.environment_id.is_(None), AgentControl.product_id.is_(None))
    )
    return [(row[0], row[1], row[2]) for row in (await session.execute(stmt)).all()]


def _scope(agent: Agent, product: str | None, environment: str | None) -> ScopeEntry:
    return ScopeEntry(agent=agent.key, product=product, environment=environment)
