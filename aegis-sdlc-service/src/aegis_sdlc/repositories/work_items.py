"""Work item queries."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import ACCEPTED_OR_LATER, OPEN_STATUSES, WorkItemStatus
from aegis_sdlc.models.tables import WorkItem


async def get(session: AsyncSession, work_item_id: uuid.UUID) -> WorkItem | None:
    """Return the work item with this id, or None."""
    return await session.get(WorkItem, work_item_id)


async def get_for_client(session: AsyncSession, client_id: str, work_item_id: uuid.UUID) -> WorkItem | None:
    """Return the work item only if it belongs to this client."""
    return await session.scalar(
        sa.select(WorkItem).where(WorkItem.id == work_item_id, WorkItem.client_id == client_id)
    )


async def get_by_idempotency_key(session: AsyncSession, client_id: str, key: str) -> WorkItem | None:
    """Return the client's work item created with this idempotency key, or None."""
    return await session.scalar(
        sa.select(WorkItem).where(WorkItem.client_id == client_id, WorkItem.idempotency_key == key)
    )


async def approval_is_used(session: AsyncSession, client_id: str, approval_id: str) -> bool:
    """Whether a work item of the client already holds this approval (one approval starts one work item)."""
    found = await session.scalar(
        sa.select(WorkItem.id)
        .where(
            WorkItem.client_id == client_id,
            WorkItem.approval_id == approval_id,
            WorkItem.approval_claimed.is_(True),
        )
        .limit(1)
    )
    return found is not None


async def count_accepted_since(session: AsyncSession, since: datetime, client_id: str | None = None) -> int:
    """Count items created at or after `since` that got past intake (of one client, or across all clients)."""
    query = (
        sa.select(sa.func.count())
        .select_from(WorkItem)
        .where(WorkItem.created_at >= since, WorkItem.status.in_([s.value for s in ACCEPTED_OR_LATER]))
    )
    if client_id is not None:
        query = query.where(WorkItem.client_id == client_id)
    count = await session.scalar(query)
    return count or 0


async def count_open_for_repository(session: AsyncSession, repository_id: uuid.UUID) -> int:
    """Count items holding a pull-request slot in this repository."""
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(WorkItem)
        .where(WorkItem.repository_id == repository_id, WorkItem.status.in_([s.value for s in OPEN_STATUSES]))
    )
    return count or 0


async def get_locked(session: AsyncSession, work_item_id: uuid.UUID) -> WorkItem | None:
    """Return the work item with its row locked until the transaction ends, or None.

    Decisions about one item are taken one at a time: whoever holds the lock reads the state the
    previous decision left.
    """
    return await session.scalar(
        sa.select(WorkItem)
        .where(WorkItem.id == work_item_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def count_with_status(session: AsyncSession, statuses: Sequence[WorkItemStatus]) -> int:
    """Count items currently in any of these statuses."""
    count = await session.scalar(
        sa.select(sa.func.count())
        .select_from(WorkItem)
        .where(WorkItem.status.in_([s.value for s in statuses]))
    )
    return count or 0


async def queued_locked(session: AsyncSession) -> list[WorkItem]:
    """Return items waiting for `admit`, oldest first, with their rows locked.

    Rows another transaction holds are skipped (they are being decided right now) and are found
    by the next admit pass.
    """
    rows = await session.scalars(
        sa.select(WorkItem)
        .where(WorkItem.next_status.is_not(None))
        .order_by(WorkItem.queued_at, WorkItem.id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    return list(rows.all())


async def claim_lost_intake(session: AsyncSession, cutoff: datetime, now: datetime) -> list[uuid.UUID]:
    """Return ids of `RECEIVED` items whose intake was last sent before `cutoff`, and mark them sent now.

    Rows another transaction holds are skipped. The mark is a bulk update, so it does not bump
    the item's version and cannot make a running intake lose its optimistic lock.
    """
    ids = list(
        (
            await session.scalars(
                sa.select(WorkItem.id)
                .where(
                    WorkItem.status == WorkItemStatus.RECEIVED.value, WorkItem.intake_dispatched_at < cutoff
                )
                .order_by(WorkItem.intake_dispatched_at)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    if ids:
        await session.execute(
            sa.update(WorkItem).where(WorkItem.id.in_(ids)).values(intake_dispatched_at=now)
        )
    return ids


async def awaiting_ci(session: AsyncSession) -> list[WorkItem]:
    """Return items in `PR_OPEN` with a published pull request and no move pending."""
    rows = await session.scalars(
        sa.select(WorkItem).where(
            WorkItem.status == WorkItemStatus.PR_OPEN.value,
            WorkItem.pr_url.is_not(None),
            WorkItem.next_status.is_(None),
        )
    )
    return list(rows.all())


async def find_by_pull_request(
    session: AsyncSession, repository_id: uuid.UUID, pr_number: int
) -> WorkItem | None:
    """Return the newest item that opened this pull request, or None."""
    return await session.scalar(
        sa.select(WorkItem)
        .where(WorkItem.repository_id == repository_id, WorkItem.pr_number == pr_number)
        .order_by(WorkItem.created_at.desc())
        .limit(1)
    )
