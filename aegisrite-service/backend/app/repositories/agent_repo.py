import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.agent_keys import SDLC_AGENTS
from app.models.agent import Agent, AgentRun, AgentStep

# An agent whose worker hasn't reported for this long is shown as degraded.
HEARTBEAT_STALE_AFTER = timedelta(minutes=2)
# Registered for a later phase, not built yet: their cards say Planned (19 Oct).
PLANNED_AGENTS = frozenset({"coding"})
# The SDLC Service's stage agents run in that service, so no Aegis worker beats for them: their
# status never comes from a heartbeat. They read Planned until the service is wired in and the
# agents are marked deployed (project-management/sdlc-aegis-integration, story S10).
EXTERNAL_AGENTS = frozenset(SDLC_AGENTS)


def is_planned(agent: Agent) -> bool:
    """An agent registered for later and not deployed yet (shown as Planned)."""
    return not agent.deployed and (agent.key in PLANNED_AGENTS or agent.key in EXTERNAL_AGENTS)


class AgentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_agents(self) -> list[Agent]:
        stmt = select(Agent).order_by(Agent.kind, Agent.key)
        return list((await self.session.execute(stmt)).scalars().all())

    async def get(self, key: str) -> Agent | None:
        return (
            await self.session.execute(select(Agent).where(Agent.key == key))
        ).scalar_one_or_none()

    async def decisions_last_24h(self) -> dict[str, int]:
        since = datetime.now(UTC) - timedelta(hours=24)
        stmt = (
            select(Agent.key, func.count(AgentRun.id))
            .join(AgentRun, AgentRun.agent_id == Agent.id)
            .where(AgentRun.started_at >= since)
            .group_by(Agent.key)
        )
        rows = (await self.session.execute(stmt)).all()
        return {str(row[0]): int(row[1]) for row in rows}

    async def list_runs(self, agent: Agent, *, limit: int) -> list[AgentRun]:
        stmt = (
            select(AgentRun)
            .where(AgentRun.agent_id == agent.id)
            .order_by(desc(AgentRun.started_at))
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_run(self, agent: Agent, run_id: uuid.UUID) -> AgentRun | None:
        """The agent's run with this id; None if there is none, or it is another agent's."""
        stmt = select(AgentRun).where(AgentRun.id == run_id, AgentRun.agent_id == agent.id)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def run_steps(self, run: AgentRun) -> list[AgentStep]:
        stmt = select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.seq)
        return list((await self.session.execute(stmt)).scalars().all())


def agent_status(
    agent: Agent, now: datetime, *, needs_model: bool = False, off_everywhere: bool = False
) -> str:
    """planned (not built yet); not_deployed (also an agent `off_everywhere`: the Detection
    agent with every environment's mode off); degraded (no
    heartbeat lately); no_model (an agent that calls a model has none linked, so only its
    fallback decides); otherwise running. An SDLC Service agent has no heartbeat to go stale:
    once deployed it is no_model until a model is linked, then running."""
    if is_planned(agent):
        return "planned"
    if not agent.deployed or off_everywhere:
        return "not_deployed"
    if agent.key in EXTERNAL_AGENTS:
        return "no_model" if needs_model and agent.ai_model_id is None else "running"
    beat = agent.last_heartbeat_at
    if beat is None or now - beat > HEARTBEAT_STALE_AFTER:
        return "degraded"
    if needs_model and agent.ai_model_id is None:
        return "no_model"
    return "running"
