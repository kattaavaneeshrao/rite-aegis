"""Reading the model calls recorded in `llm_calls` (app.ai.usage): per incident and per app."""

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.llm_call import LlmCall
from app.schemas.usage import AgentUsageRead, AppUsageRead, IncidentUsageRead, MonthlyUsageRead


def _sum(values: list[int | None]) -> int | None:
    known = [v for v in values if v is not None]
    return sum(known) if known else None


async def incident_usage(session: AsyncSession, incident_id: uuid.UUID) -> IncidentUsageRead:
    rows = (
        await session.scalars(
            select(LlmCall).where(LlmCall.incident_id == incident_id).order_by(LlmCall.created_at)
        )
    ).all()
    names = {row[0]: row[1] for row in await session.execute(select(Agent.key, Agent.name))}
    by_agent: dict[str, list[LlmCall]] = {}
    for row in rows:
        by_agent.setdefault(row.agent_key, []).append(row)
    agents: list[AgentUsageRead] = []
    for key, calls in by_agent.items():
        used: dict[str, int] = {}
        for call in calls:
            label = f"{call.provider} {call.model}".strip()
            used[label] = used.get(label, 0) + 1
        agents.append(
            AgentUsageRead(
                agent_key=key,
                agent_name=names.get(key, key),
                calls=len(calls),
                input_tokens=_sum([c.input_tokens for c in calls]),
                output_tokens=_sum([c.output_tokens for c in calls]),
                total_ms=sum(c.latency_ms for c in calls),
                models=sorted(used, key=lambda m: (-used[m], m)),
            )
        )
    agents.sort(key=lambda a: (-a.calls, a.agent_key))
    return IncidentUsageRead(
        incident_id=str(incident_id),
        calls=len(rows),
        input_tokens=_sum([r.input_tokens for r in rows]),
        output_tokens=_sum([r.output_tokens for r in rows]),
        total_ms=sum(r.latency_ms for r in rows),
        agents=agents,
    )


async def monthly_usage(session: AsyncSession, now: datetime | None = None) -> MonthlyUsageRead:
    """This calendar month's (UTC) calls and tokens per app; calls with no app are left out."""
    now = now or datetime.now(UTC)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = await session.execute(
        select(
            LlmCall.product,
            func.count(),
            func.sum(LlmCall.input_tokens),
            func.sum(LlmCall.output_tokens),
        )
        .where(LlmCall.created_at >= start, LlmCall.product.is_not(None))
        .group_by(LlmCall.product)
        .order_by(LlmCall.product)
    )
    return MonthlyUsageRead(
        month=start.strftime("%Y-%m"),
        apps=[
            AppUsageRead(
                product=str(product),
                calls=int(calls),
                input_tokens=int(i) if i is not None else None,
                output_tokens=int(o) if o is not None else None,
            )
            for product, calls, i, o in rows.tuples()
        ],
    )
