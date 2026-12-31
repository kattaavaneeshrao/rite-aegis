"""Recording the model calls agents make, for an incident's usage and an app's monthly total.

The gateway calls its `usage_sink` after every call that reached a model. A caller working for an
incident wraps its model calls in `incident_usage(incident_id, product)`, so the rows say which
incident and app they were for. Recording never fails a call: a failure is logged.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.incident import Incident
from app.models.llm_call import LlmCall

logger = logging.getLogger(__name__)

_scope: ContextVar[tuple[uuid.UUID | None, str | None]] = ContextVar(
    "llm_usage_scope", default=(None, None)
)


@dataclass(frozen=True)
class CallUsage:
    agent_key: str
    provider: str
    model: str
    task: str
    outcome: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int


UsageSink = Callable[[CallUsage], Awaitable[None]]


@contextmanager
def incident_usage(incident_id: uuid.UUID | None, product: str | None = None) -> Iterator[None]:
    """Model calls made inside the block are recorded against this incident (and app)."""
    token = _scope.set((incident_id, product))
    try:
        yield
    finally:
        _scope.reset(token)


def sink_for(session_factory: async_sessionmaker[AsyncSession]) -> UsageSink:
    async def write(usage: CallUsage) -> None:
        incident_id, product = _scope.get()
        try:
            async with session_factory() as session:
                if product is None and incident_id is not None:
                    product = await session.scalar(
                        select(Incident.product).where(Incident.id == incident_id)
                    )
                session.add(
                    LlmCall(
                        agent_key=usage.agent_key[:64],
                        incident_id=incident_id,
                        product=product,
                        provider=usage.provider[:32],
                        model=usage.model[:120],
                        task=usage.task[:64],
                        outcome=usage.outcome[:32],
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        latency_ms=usage.latency_ms,
                    )
                )
                await session.commit()
        except Exception:
            logger.exception("A model call's usage was not recorded")

    return write
