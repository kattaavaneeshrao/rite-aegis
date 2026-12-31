"""Queries for the GitHub adapter: webhook deliveries, repositories by name, and the pull requests to look at."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import WorkItemStatus
from aegis_sdlc.models.tables import GithubDelivery, Repository, WorkItem

# a pull request is watched while CI runs (PR_OPEN) and while a person reviews it (DONE)
WATCHED = (WorkItemStatus.PR_OPEN.value, WorkItemStatus.DONE.value)


async def record_delivery(
    session: AsyncSession, delivery_id: str, event: str, repository: str, provider: str = "github"
) -> bool:
    """Remember a webhook delivery. Returns False when the host already delivered this id (a redelivery)."""
    result = await session.execute(
        insert(GithubDelivery)
        .values(delivery_id=delivery_id, event=event, repository=repository, provider=provider)
        .on_conflict_do_nothing(index_elements=["delivery_id"])
        .returning(GithubDelivery.delivery_id)
    )
    return result.scalar_one_or_none() is not None


async def purge_deliveries(session: AsyncSession, before: datetime) -> int:
    """Delete delivery ids received before `before` (GitHub redelivers within days, not weeks)."""
    result = await session.execute(sa.delete(GithubDelivery).where(GithubDelivery.received_at < before))
    return int(result.rowcount or 0)  # type: ignore[attr-defined]


async def allowed_repositories(
    session: AsyncSession, full_name: str, provider: str = "github"
) -> list[Repository]:
    """The allowed repositories of a host (one per client) with this full name; empty means unknown.

    `full_name` is `owner/name` for GitHub, and the stored `owner/name` joined for the others (GitLab `group/project`,
    Bitbucket `workspace/repo`, Azure DevOps `organization/project/repo`), compared without regard to case.
    """
    if provider != "github":
        found = await session.scalars(
            sa.select(Repository).where(
                Repository.provider == provider,
                Repository.allowed.is_(True),
                sa.func.lower(Repository.owner + "/" + Repository.name) == full_name.lower(),
            )
        )
        return list(found.all())
    owner, _, name = full_name.partition("/")
    rows = await session.scalars(
        sa.select(Repository).where(
            Repository.host == "github",
            Repository.provider == "github",
            Repository.allowed.is_(True),
            sa.func.lower(Repository.owner) == owner.lower(),
            sa.func.lower(Repository.name) == name.lower(),
        )
    )
    return list(rows.all())


async def watched_by_head(session: AsyncSession, repository_id: uuid.UUID, sha: str) -> list[WorkItem]:
    """Items waiting on this repository whose pull request is at exactly this commit (a stale sha finds none)."""
    rows = await session.scalars(
        sa.select(WorkItem).where(
            WorkItem.repository_id == repository_id,
            WorkItem.head_sha == sha,
            WorkItem.status.in_(WATCHED),
            WorkItem.pr_number.is_not(None),
        )
    )
    return list(rows.all())


async def watched_by_pull_request(
    session: AsyncSession, repository_id: uuid.UUID, pr_number: int
) -> WorkItem | None:
    """The waiting item that opened this pull request, or None."""
    return await session.scalar(
        sa.select(WorkItem)
        .where(
            WorkItem.repository_id == repository_id,
            WorkItem.pr_number == pr_number,
            WorkItem.status.in_(WATCHED),
        )
        .order_by(WorkItem.created_at.desc())
        .limit(1)
    )


async def claim_for_poll(
    session: AsyncSession,
    cutoff: datetime,
    now: datetime,
    limit: int,
    fast_cutoff: datetime | None = None,
    fast_providers: Collection[str] | None = None,
) -> list[uuid.UUID]:
    """Pick waiting items last polled before `cutoff` (never-polled first) and mark them polled now.

    `fast_cutoff` is the cutoff of the repositories whose host has no webhook configured (`fast_providers`; by default every
    host but GitHub): the poller is their only source, so they are never held to the longer safety interval.

    Rows another transaction holds are skipped. The mark is a bulk update, so it never bumps an item's version.
    """
    due = sa.or_(WorkItem.git_polled_at.is_(None), WorkItem.git_polled_at < cutoff)
    if fast_cutoff is not None:
        no_webhook = sa.select(Repository.id).where(
            Repository.provider != "github"
            if fast_providers is None
            else Repository.provider.in_(list(fast_providers))
        )
        due = sa.or_(
            due, sa.and_(WorkItem.git_polled_at < fast_cutoff, WorkItem.repository_id.in_(no_webhook))
        )
    ids = list(
        (
            await session.scalars(
                sa.select(WorkItem.id)
                .where(
                    WorkItem.status.in_(WATCHED),
                    WorkItem.pr_number.is_not(None),
                    WorkItem.next_status.is_(None),
                    due,
                )
                .order_by(WorkItem.git_polled_at.asc().nullsfirst(), WorkItem.id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    if ids:
        await session.execute(sa.update(WorkItem).where(WorkItem.id.in_(ids)).values(git_polled_at=now))
    return ids


async def release_poll_claim(session: AsyncSession, ids: list[uuid.UUID]) -> None:
    """Make items due again at once (the poll stopped on a rate limit before it reached them)."""
    if ids:
        await session.execute(sa.update(WorkItem).where(WorkItem.id.in_(ids)).values(git_polled_at=None))


async def set_ci_state(session: AsyncSession, work_item_id: uuid.UUID, value: str) -> None:
    """Record what CI last said (a bulk update: it never bumps the item's version)."""
    await session.execute(sa.update(WorkItem).where(WorkItem.id == work_item_id).values(ci_state=value))
