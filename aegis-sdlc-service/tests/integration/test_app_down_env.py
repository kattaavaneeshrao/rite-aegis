"""`DbAppDownEnv` on the real database: the preview profile, the last recorded deploy, the workspace commit, the source."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from aegis_sdlc.agents.pre_qa.app_down import DbAppDownEnv
from aegis_sdlc.core.domain import Stage, StageRunStatus
from aegis_sdlc.models.tables import Repository, StageRun
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.models import GitSource
from tests.fakes.harness import Harness

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

OLD = "a" * 40
NEW = "b" * 40
PREVIEW = {
    "image": "python-3.12",
    "install": None,
    "start": "python app.py",
    "url": "http://127.0.0.1:8000",
    "paths": ["/healthz"],
}


async def _deployed(
    harness: Harness, item_id: object, sha: str, at: datetime, kind: str = "deployed"
) -> None:
    async with harness.factory() as session, session.begin():
        session.add(
            StageRun(
                work_item_id=item_id,
                stage=Stage.DEPLOY_CHECKER.value,
                round=1,
                status=StageRunStatus.SUCCEEDED.value,
                dispatched_at=at,
                finished_at=at,
                result={"kind": kind, "head_sha": sha, "evidence": "x"},
            )
        )


async def test_the_latest_recorded_deploy_of_the_repository_is_found(harness: Harness) -> None:
    first = await harness.accept()
    second = await harness.accept()
    now = datetime.now(UTC)
    await _deployed(harness, first, OLD, now - timedelta(hours=2))
    await _deployed(harness, first, "c" * 40, now - timedelta(hours=1), kind="not_yet")  # not a deployment
    env = DbAppDownEnv(harness.factory)

    assert await env.last_deployed_sha(second) == OLD

    await _deployed(harness, first, NEW, now)
    assert await env.last_deployed_sha(second) == NEW


async def test_nothing_recorded_gives_none_and_the_workspace_commit_round_trips(harness: Harness) -> None:
    item = await harness.accept()
    env = DbAppDownEnv(harness.factory)
    assert await env.last_deployed_sha(item) is None
    assert await env.base_commit(item) is None

    async with harness.factory() as session, session.begin():
        await workspaces_repo.insert_if_missing(session, item)
    await env.set_base_commit(item, OLD)
    assert await env.base_commit(item) == OLD


async def test_the_preview_profile_and_the_source_come_from_the_repository(harness: Harness) -> None:
    item = await harness.accept()
    env = DbAppDownEnv(harness.factory)
    assert await env.preview_profile(item) is None

    async with harness.factory() as session, session.begin():
        await session.execute(
            sa.update(Repository).values(preview=PREVIEW, source="https://github.com/acme/shop")
        )
    profile = await env.preview_profile(item)
    assert profile is not None and profile.start == "python app.py"
    assert await env.git_source(item, NEW) == GitSource(url="https://github.com/acme/shop", ref=NEW)

    async with harness.factory() as session, session.begin():
        await session.execute(
            sa.update(Repository).values(preview={"image": "x"}, source="fixture:python-tiny")
        )
    assert await env.preview_profile(item) is None  # an invalid profile is no profile
    assert await env.git_source(item, "main") is None  # fixtures are off by default
