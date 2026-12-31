"""One workspace per work item: create and fill it on first use, release it when the item ends."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.sandbox.models import FixtureSource, GitSource

ORPHAN_GRACE = timedelta(minutes=10)


class WorkspaceError(Exception):
    """A workspace could not be prepared.

    Args:
        code: `unknown_item`, `no_source`, `bad_source`, `fixtures_not_allowed` or `released`.
        message: Explanation safe to log.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def source_for(source: str | None, ref: str, *, allow_fixtures: bool) -> GitSource | FixtureSource:
    """Turn a repository's configured source into what sandboxd fetches.

    Phase 3 clones public repositories without a token; Phase 4 adds one.

    Raises:
        WorkspaceError: No source, a fixture source where fixtures are not allowed, or an invalid one.
    """
    if not source:
        raise WorkspaceError("no_source", "the repository has no source; run `repo set-source`")
    try:
        if source.startswith("fixture:"):
            if not allow_fixtures:
                raise WorkspaceError("fixtures_not_allowed", "fixture sources are for tests only")
            return FixtureSource(name=source.removeprefix("fixture:"))
        return GitSource(url=source, ref=ref)
    except ValidationError:
        raise WorkspaceError("bad_source", "the repository source or branch is not valid") from None


async def _source_of(
    session: AsyncSession, work_item_id: uuid.UUID, *, allow_fixtures: bool
) -> GitSource | FixtureSource:
    item = await session.get(WorkItem, work_item_id)
    if item is None:
        raise WorkspaceError("unknown_item", "no such work item")
    repository = await session.get(Repository, item.repository_id) if item.repository_id else None
    return source_for(
        repository.source if repository else None, item.base_branch, allow_fixtures=allow_fixtures
    )


async def ensure_workspace(
    factory: async_sessionmaker[AsyncSession],
    sandbox: SandboxClient,
    *,
    work_item_id: uuid.UUID,
    allow_fixtures: bool,
) -> str:
    """Make sure the item has a created, filled workspace; call before any stage that needs one.

    The row is claimed before anything is created in sandboxd, so a workspace without a live row can only
    be an orphan. A workspace that already has its base commit is left alone.

    Args:
        factory: Session factory (each step owns its transaction).
        sandbox: The sandbox plane.
        work_item_id: The item (the workspace id is the same value).
        allow_fixtures: Whether `fixture:<name>` sources may be used.

    Returns:
        The commit `base/` is at.

    Raises:
        WorkspaceError: The item or its source is unusable, or the workspace was already released.
    """
    async with factory() as session, session.begin():
        row = await workspaces_repo.get(session, work_item_id)
        if row is not None and row.released_at is not None:
            raise WorkspaceError("released", "the workspace was released")
        if row is not None and row.base_commit is not None:
            return row.base_commit
        source = await _source_of(session, work_item_id, allow_fixtures=allow_fixtures)
        await workspaces_repo.insert_if_missing(session, work_item_id)
    await sandbox.create_workspace(work_item_id)
    fetched = await sandbox.fetch(work_item_id, source)
    async with factory() as session, session.begin():
        await workspaces_repo.set_base_commit(session, work_item_id, fetched.base_commit)
    return fetched.base_commit


async def release_workspace(
    factory: async_sessionmaker[AsyncSession],
    sandbox: SandboxClient,
    work_item_id: uuid.UUID,
    now: datetime | None = None,
) -> bool:
    """Delete the item's workspace in sandboxd and mark its row released (safe to repeat).

    Returns:
        True if a live row was marked now.
    """
    await sandbox.delete_workspace(work_item_id)
    async with factory() as session, session.begin():
        return await workspaces_repo.mark_released(session, work_item_id, now or datetime.now(UTC))


async def delete_orphans(
    factory: async_sessionmaker[AsyncSession], sandbox: SandboxClient, now: datetime | None = None
) -> int:
    """Delete sandboxd workspaces with no live row, once older than ten minutes (a creation in flight is safe).

    Returns:
        How many were deleted.
    """
    moment = now or datetime.now(UTC)
    found = [info for info in await sandbox.list_workspaces() if info.created_at < moment - ORPHAN_GRACE]
    if not found:
        return 0
    async with factory() as session:
        live = await workspaces_repo.live_among(session, [info.workspace_id for info in found])
    orphans = [info.workspace_id for info in found if info.workspace_id not in live]
    for workspace_id in orphans:
        await sandbox.delete_workspace(workspace_id)
    return len(orphans)
