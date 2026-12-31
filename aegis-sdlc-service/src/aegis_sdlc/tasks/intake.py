"""Task: check a received work item and accept or reject it."""

from __future__ import annotations

import asyncio
import uuid

from celery import Task
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.celery_app import celery_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.clients.base import ClientUnavailable
from aegis_sdlc.integrations.clients.registry import adapter_for
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.services.intake import run_checks
from aegis_sdlc.tasks.dispatch import CeleryDispatcher
from aegis_sdlc.tasks.runtime import run_task

MAX_RETRIES = 5
RETRY_BASE_SECONDS = 10


async def _check(work_item_id: uuid.UUID, *, final_attempt: bool) -> tuple[str | None, bool]:
    """Run the checks; returns the event to deliver and whether the item was queued for admission."""

    async def work(
        factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer
    ) -> tuple[str | None, bool]:
        async with factory() as session:
            item = await work_items_repo.get(session, work_item_id)
        if item is None:
            return None, False
        event_id = await run_checks(
            factory,
            work_item_id=work_item_id,
            adapter=adapter_for(item.client_id, settings, signer),
            settings=settings,
            final_attempt=final_attempt,
        )
        async with factory() as session:
            checked = await work_items_repo.get(session, work_item_id)
        return event_id, checked is not None and checked.next_status is not None

    return await run_task(work)


@celery_app.task(name="intake.check", bind=True, max_retries=MAX_RETRIES)
def check_work_item(self: Task[[str], None], work_item_id: str) -> None:
    """Run intake for one work item; retries with backoff while the client cannot be reached.

    After the last retry an unreachable client rejects the item as `approval_unverifiable`. The
    accepted or rejected event, and the admit pass for an accepted item, are enqueued only after the
    transaction has committed.
    """
    retries: int = self.request.retries
    try:
        event_id, queued = asyncio.run(_check(uuid.UUID(work_item_id), final_attempt=retries >= MAX_RETRIES))
    except ClientUnavailable as exc:
        raise self.retry(exc=exc, countdown=RETRY_BASE_SECONDS * 2**retries) from exc
    dispatcher = CeleryDispatcher()
    if event_id is not None:
        dispatcher.enqueue_event_delivery(event_id)
    if queued:
        dispatcher.enqueue_admit()
