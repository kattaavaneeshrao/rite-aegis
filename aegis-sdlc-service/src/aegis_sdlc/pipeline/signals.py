"""Entry point for the Git host adapter: CI results and pull-request merges and closes."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.pipeline.outcomes import CiResult, PrClosed, PrMerged
from aegis_sdlc.pipeline.service import on_signal
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.tasks.dispatch import TaskDispatcher


async def record_git_signal(
    factory: async_sessionmaker[AsyncSession],
    *,
    repository_id: uuid.UUID,
    pr_number: int,
    signal: CiResult | PrMerged | PrClosed,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> bool:
    """Apply a signal about a pull request to the work item that opened it.

    A pull request this service did not open is ignored without a trace: Git hosts report on every
    pull request in a repository.

    Args:
        factory: Session factory.
        repository_id: Our id of the repository the event came from.
        pr_number: The pull request number on the host.
        signal: What happened to it.
        settings: Provides the rework budget.
        dispatcher: Enqueues follow-up tasks after the commit.
        now: Current time; defaults to the system clock.

    Returns:
        True if a work item owns the pull request (the signal may still be ignored by its
        status), False if none does.
    """
    async with factory() as session:
        item = await work_items_repo.find_by_pull_request(session, repository_id, pr_number)
    if item is None:
        return False
    await on_signal(
        factory, work_item_id=item.id, signal=signal, settings=settings, dispatcher=dispatcher, now=now
    )
    return True
