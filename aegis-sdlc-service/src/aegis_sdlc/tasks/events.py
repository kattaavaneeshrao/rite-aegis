"""Tasks: deliver outbox events, and find the ones that are due."""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.celery_app import celery_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.services import delivery
from aegis_sdlc.tasks.runtime import run_task


@celery_app.task(name="events.deliver")
def deliver_event(event_id: str) -> str:
    """Try once to deliver one event; failures are recorded and retried by the sweep. After a delivery, the next
    event of the same work item is sent at once (`delivery.next_in_line`), so the order holds without the sweep's
    30 s per event."""

    async def work(
        factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer
    ) -> tuple[str, str | None]:
        result = await delivery.deliver(factory, signer=signer, settings=settings, event_id=event_id)
        if result is not delivery.DeliveryResult.DELIVERED:
            return result.value, None
        return result.value, await delivery.next_in_line(factory, event_id)

    outcome, following = asyncio.run(run_task(work))
    if following is not None:
        deliver_event.delay(following)
    return outcome


@celery_app.task(name="events.sweep")
def sweep_events() -> int:
    """Beat task (every 30 s): enqueue delivery of due events. Returns how many were enqueued."""

    async def work(
        factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer
    ) -> list[str]:
        return await delivery.sweep(factory)

    event_ids = asyncio.run(run_task(work))
    for event_id in event_ids:
        deliver_event.delay(event_id)
    return len(event_ids)
