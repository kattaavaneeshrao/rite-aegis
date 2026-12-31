from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.core.agent_keys import DETECT as DETECT_AGENT
from app.models.agent import Agent
from app.services.detection_modes import runs_anywhere


class HeartbeatActivities:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    @activity.defn(name="record_heartbeat")
    async def record_heartbeat(self, agent_key: str) -> None:
        """Note that the agent's worker is alive; the Agents API derives status from this.
        The Detect agent beats only while some environment's mode isn't off."""
        async with self.session_factory() as session:
            if agent_key == DETECT_AGENT and not await runs_anywhere(session):
                return
            await session.execute(
                update(Agent)
                .where(Agent.key == agent_key)
                .values(last_heartbeat_at=datetime.now(UTC))
            )
            await session.commit()
