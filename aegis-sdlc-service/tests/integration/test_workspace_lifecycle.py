"""Workspace lifecycle on the real database and the fake sandbox: ensure once, release on every end, clean orphans."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import Stage, WorkItemStatus
from aegis_sdlc.models.tables import Repository, Revision, Workspace
from aegis_sdlc.pipeline import tick as ticks
from aegis_sdlc.pipeline.outcomes import Cancel, CiResult, Failed, PrClosed, PrMerged
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.sandbox.models import FetchResult, FixtureSource, GitSource
from aegis_sdlc.workspace import lifecycle
from aegis_sdlc.workspace.lifecycle import WorkspaceError
from aegis_sdlc.workspace.models import FileChange, PolicyFinding
from aegis_sdlc.workspace.revisions import DbRevisionStore
from tests.fakes.harness import Harness
from tests.fakes.sandbox import SEED_COMMIT, FakeSandboxClient
from tests.support import CLIENT_ID

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


class CountingSandbox(FakeSandboxClient):
    """Remembers what it was asked to fetch."""

    def __init__(self) -> None:
        super().__init__()
        self.fetched: list[GitSource | FixtureSource] = []
        self.created = 0

    async def create_workspace(self, workspace_id: uuid.UUID) -> None:
        self.created += 1
        await super().create_workspace(workspace_id)

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> FetchResult:
        self.fetched.append(source)
        return await super().fetch(workspace_id, source)


@pytest.fixture
def sandbox() -> Iterator[CountingSandbox]:
    fake = CountingSandbox()
    try:
        yield fake
    finally:
        fake.close()


async def set_source(factory: async_sessionmaker[AsyncSession], source: str | None) -> None:
    async with factory() as session:
        await session.execute(sa.update(Repository).values(source=source))
        await session.commit()


async def prepared(
    harness: Harness, sandbox: CountingSandbox, source: str | None = "fixture:python-tiny"
) -> uuid.UUID:
    item_id = await harness.accept()
    await set_source(harness.factory, source)
    await sandbox.create_workspace(item_id)
    sandbox.seed(item_id, {"a.py": "x = 1\n"})
    sandbox.created = 0
    return item_id


async def ensure(
    harness: Harness, sandbox: CountingSandbox, item_id: uuid.UUID, *, fixtures: bool = True
) -> str:
    return await lifecycle.ensure_workspace(
        harness.factory, sandbox, work_item_id=item_id, allow_fixtures=fixtures
    )


async def row(harness: Harness, item_id: uuid.UUID) -> Workspace | None:
    async with harness.factory() as session:
        return await session.get(Workspace, item_id)


async def test_a_workspace_is_created_and_filled_once_per_item(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)

    assert await ensure(harness, sandbox, item_id) == SEED_COMMIT
    assert await ensure(harness, sandbox, item_id) == SEED_COMMIT

    assert (sandbox.created, len(sandbox.fetched)) == (1, 1)
    assert sandbox.fetched == [FixtureSource(name="python-tiny")]
    stored = await row(harness, item_id)
    assert stored is not None
    assert (stored.base_commit, stored.released_at) == (SEED_COMMIT, None)


async def test_a_github_source_is_cloned_at_the_base_branch_without_a_token(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox, "https://github.com/acme/shop")
    await ensure(harness, sandbox, item_id, fixtures=False)
    (fetched,) = sandbox.fetched
    assert fetched == GitSource(url="https://github.com/acme/shop", ref="main")
    assert isinstance(fetched, GitSource)
    assert fetched.token is None


@pytest.mark.parametrize(
    ("source", "fixtures", "code"),
    [
        (None, True, "no_source"),
        ("", True, "no_source"),
        ("fixture:python-tiny", False, "fixtures_not_allowed"),
        ("https://gitlab.com/acme/shop", True, "bad_source"),
        ("fixture:Bad Name", True, "bad_source"),
    ],
)
async def test_unusable_sources_fail_before_anything_is_created(
    harness: Harness, sandbox: CountingSandbox, source: str | None, fixtures: bool, code: str
) -> None:
    item_id = await prepared(harness, sandbox, source)
    with pytest.raises(WorkspaceError) as exc:
        await ensure(harness, sandbox, item_id, fixtures=fixtures)
    assert exc.value.code == code
    assert (sandbox.created, sandbox.fetched) == (0, [])
    assert await row(harness, item_id) is None


async def test_an_unknown_item_and_a_released_workspace_are_refused(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    with pytest.raises(WorkspaceError) as unknown:
        await ensure(harness, sandbox, uuid.uuid4())
    assert unknown.value.code == "unknown_item"

    item_id = await prepared(harness, sandbox)
    await ensure(harness, sandbox, item_id)
    await lifecycle.release_workspace(harness.factory, sandbox, item_id)
    with pytest.raises(WorkspaceError) as released:
        await ensure(harness, sandbox, item_id)
    assert released.value.code == "released"


async def test_an_item_without_a_repository_row_has_no_source(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)
    async with harness.factory() as session:
        await session.execute(sa.text("UPDATE work_items SET repository_id = NULL"))
        await session.commit()
    with pytest.raises(WorkspaceError) as exc:
        await ensure(harness, sandbox, item_id)
    assert exc.value.code == "no_source"


async def test_a_claimed_but_unfilled_row_is_filled_on_the_next_call(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)
    async with harness.factory() as session, session.begin():
        session.add(Workspace(work_item_id=item_id))
    assert await ensure(harness, sandbox, item_id) == SEED_COMMIT
    assert len(sandbox.fetched) == 1


async def test_release_deletes_the_workspace_and_marks_the_row_and_can_repeat(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)
    await ensure(harness, sandbox, item_id)
    moment = datetime.now(UTC)

    assert await lifecycle.release_workspace(harness.factory, sandbox, item_id, moment) is True
    assert await sandbox.list_workspaces() == []
    stored = await row(harness, item_id)
    assert stored is not None
    assert stored.released_at is not None

    assert await lifecycle.release_workspace(harness.factory, sandbox, item_id, moment) is False
    assert await lifecycle.release_workspace(harness.factory, sandbox, uuid.uuid4()) is False


async def test_every_terminal_status_asks_for_the_release(harness: Harness) -> None:
    ended: dict[str, uuid.UUID] = {}

    cancelled = await harness.accept()
    await harness.signal(cancelled, Cancel(by="alice", reason="no longer needed"))
    ended["CANCELLED"] = cancelled

    merged = await harness.accept()
    await harness.drain()
    await harness.signal(merged, CiResult(state="green"))
    await harness.signal(merged, PrMerged(by="alice"))
    # a merge is not an end any more: the deployment check and Post QA follow, and the item ends as RESOLVED
    ended["RESOLVED"] = merged

    closed = await harness.accept()
    await harness.drain()
    await harness.signal(closed, PrClosed(by="alice"))
    ended["CLOSED"] = closed

    harness.stages.script = {(Stage.PLANNER, 0): Failed(reason="stage_not_built")}
    failed = await harness.accept()
    await harness.drain()
    ended["FAILED"] = failed

    for status, item_id in ended.items():
        assert (await harness.item(item_id)).status == WorkItemStatus(status), status
    assert sorted(harness.dispatcher.workspace_releases, key=str) == sorted(ended.values(), key=str)
    assert len(harness.dispatcher.workspace_releases) == 4


async def test_the_tick_sends_the_release_again_only_after_ten_minutes(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)
    await ensure(harness, sandbox, item_id)
    await harness.signal(item_id, Cancel(by="alice", reason="done"))
    harness.dispatcher.workspace_releases.clear()

    soon = datetime.now(UTC) + timedelta(minutes=5)
    later = datetime.now(UTC) + ticks.WORKSPACE_RELEASE_GRACE + timedelta(minutes=1)
    assert await ticks.release_lost_workspaces(harness.factory, dispatcher=harness.dispatcher, now=soon) == 0
    assert await ticks.release_lost_workspaces(harness.factory, dispatcher=harness.dispatcher, now=later) == 1
    assert harness.dispatcher.workspace_releases == [item_id]

    await lifecycle.release_workspace(harness.factory, sandbox, item_id)
    assert await ticks.release_lost_workspaces(harness.factory, dispatcher=harness.dispatcher, now=later) == 0


async def test_orphans_are_deleted_after_the_grace_period_and_live_ones_are_kept(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    live = await prepared(harness, sandbox)
    await ensure(harness, sandbox, live)
    await sandbox.create_workspace(uuid.uuid4())
    await sandbox.create_workspace(uuid.uuid4())
    later = datetime.now(UTC) + lifecycle.ORPHAN_GRACE + timedelta(minutes=1)

    assert await lifecycle.delete_orphans(harness.factory, sandbox, datetime.now(UTC)) == 0
    assert await lifecycle.delete_orphans(harness.factory, sandbox, later) == 2
    assert [w.workspace_id for w in await sandbox.list_workspaces()] == [live]
    assert await lifecycle.delete_orphans(harness.factory, sandbox, later) == 0


async def test_a_workspace_whose_row_was_released_is_an_orphan(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)
    await ensure(harness, sandbox, item_id)
    async with harness.factory() as session, session.begin():
        await session.execute(sa.update(Workspace).values(released_at=datetime.now(UTC)))
    later = datetime.now(UTC) + lifecycle.ORPHAN_GRACE + timedelta(minutes=1)
    assert await lifecycle.delete_orphans(harness.factory, sandbox, later) == 1


async def test_the_tick_cleans_orphans_when_given_a_sandbox(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    await sandbox.create_workspace(uuid.uuid4())
    later = datetime.now(UTC) + lifecycle.ORPHAN_GRACE + timedelta(minutes=1)
    without = await ticks.tick(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=later
    )
    assert without.orphans_deleted == 0
    with_sandbox = await ticks.tick(
        harness.factory, settings=harness.settings, dispatcher=harness.dispatcher, now=later, sandbox=sandbox
    )
    assert with_sandbox.orphans_deleted == 1
    assert await sandbox.list_workspaces() == []


async def test_revisions_are_numbered_per_item_and_listed_in_order(
    harness: Harness, sandbox: CountingSandbox
) -> None:
    item_id = await prepared(harness, sandbox)
    await ensure(harness, sandbox, item_id)
    store = DbRevisionStore(harness.factory, item_id, 2)
    files = [FileChange(path="a.py", action="modify", added=1, removed=1)]
    warn = [PolicyFinding(level="warn", code="risky_code", message="eval()", path="a.py")]

    assert await store.record(summary="first", files=files, diff="d1", findings=[]) == 1
    assert await store.record(summary="second", files=files, diff="d2", findings=warn) == 2

    listed = await store.list_all()
    assert [(r.number, r.round, r.summary, r.accepted) for r in listed] == [
        (1, 2, "first", True),
        (2, 2, "second", True),
    ]
    assert listed[1].files == files
    assert listed[1].findings == warn
    async with harness.factory() as session:
        count = await session.scalar(sa.select(sa.func.count()).select_from(Revision))
    assert count == 2


async def test_set_source_updates_one_repository(harness: Harness) -> None:
    async with harness.factory() as session, session.begin():
        assert await clients_repo.set_repository_source(
            session, client_id=CLIENT_ID, owner="acme", name="shop", source="fixture:x"
        )
        assert not await clients_repo.set_repository_source(
            session, client_id=CLIENT_ID, owner="acme", name="other", source="fixture:x"
        )
