from __future__ import annotations

import asyncio

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from typer.testing import CliRunner, Result

from aegis_sdlc import cli
from aegis_sdlc.cli import app
from aegis_sdlc.core.config import get_settings
from aegis_sdlc.core.domain import EventType, StepKind
from aegis_sdlc.integrations.app_http import AppProfile, load_app_profile
from aegis_sdlc.models.tables import SupervisorLesson, WorkItemEvent
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services import outbox
from aegis_sdlc.services.intake import submit
from aegis_sdlc.services.step_log import append
from tests.support import RecordingDispatcher, valid_request

pytestmark = pytest.mark.integration

runner = CliRunner()


@pytest.fixture(autouse=True)
def _settings_from_environment(db_engine: AsyncEngine) -> None:
    # db_engine brings the migrated database and empties the tables afterwards
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def recorder(monkeypatch: pytest.MonkeyPatch) -> RecordingDispatcher:
    """The commands that wake the orchestrator record the tasks they would send (no broker needed)."""
    recording = RecordingDispatcher()
    monkeypatch.setattr(cli, "CeleryDispatcher", lambda: recording)
    return recording


async def _cli(*args: str) -> Result:
    # the commands start their own event loop, so they cannot run inside this test's loop
    return await asyncio.to_thread(runner.invoke, app, list(args))


async def test_client_and_repository_commands(db_engine: AsyncEngine) -> None:
    added = await _cli(
        "client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks"
    )
    assert added.exit_code == 0, added.output
    again = await _cli(
        "client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks"
    )
    assert again.exit_code == 1
    assert "already exists" in again.output

    repo = await _cli("repo", "add", "aegis", "acme", "shop", "main")
    assert repo.exit_code == 0, repo.output
    assert (await _cli("repo", "add", "nobody", "acme", "shop", "main")).exit_code == 1
    assert (await _cli("repo", "add", "aegis", "acme", "shop", "main")).exit_code == 1

    listing = await _cli("repo", "list", "--client", "aegis")
    assert "aegis\tacme/shop\tmain\tallowed" in listing.output
    assert (await _cli("repo", "disallow", "aegis", "acme", "shop")).exit_code == 0
    assert "disallowed" in (await _cli("repo", "list")).output.replace("\tallowed\n", "")
    assert (await _cli("repo", "disallow", "aegis", "acme", "missing")).exit_code == 1

    stopped = await _cli("client", "stop", "aegis", "--reason", "incident review")
    assert stopped.exit_code == 0
    assert "stopped: incident review" in (await _cli("client", "list")).output
    assert (await _cli("client", "resume", "aegis")).exit_code == 0
    assert "running" in (await _cli("client", "list")).output
    assert (await _cli("client", "stop", "ghost")).exit_code == 1


async def test_client_urls_must_be_http(db_engine: AsyncEngine) -> None:
    result = await _cli("client", "add", "aegis", "Aegis", "ftp://x", "https://aegis.test/jwks")
    assert result.exit_code == 2


async def test_verify_step_log_command(db_engine: AsyncEngine) -> None:
    ok = await _cli("verify-step-log")
    assert ok.exit_code == 0
    assert "intact" in ok.output

    async with async_sessionmaker(db_engine)() as session, session.begin():
        row = await append(
            session,
            work_item_id=None,
            stage="s",
            round=0,
            kind=StepKind.EVENT,
            input={},
            rationale="r",
            decision="d",
            output={},
        )
        row_id = row.id
        await session.execute(sa.text("UPDATE step_log SET decision = 'x' WHERE id = :id"), {"id": row_id})

    broken = await _cli("verify-step-log")
    assert broken.exit_code == 1
    assert f"row {row_id}" in broken.output


async def test_stop_and_resume_all_work(db_engine: AsyncEngine, recorder: RecordingDispatcher) -> None:
    stopped = await _cli("stop", "--reason", "incident", "--by", "bob")
    assert stopped.exit_code == 0, stopped.output
    async with async_sessionmaker(db_engine)() as session:
        row = (await session.execute(sa.text("SELECT stopped, reason, changed_by FROM control"))).one()
        assert (row.stopped, row.reason, row.changed_by) == (True, "incident", "bob")

    resumed = await _cli("resume", "--by", "alice")
    assert resumed.exit_code == 0, resumed.output
    # resuming wakes the orchestrator: queued items are admitted
    assert recorder.admits == 1
    async with async_sessionmaker(db_engine)() as session:
        row = (await session.execute(sa.text("SELECT stopped, reason, changed_by FROM control"))).one()
        assert (row.stopped, row.reason, row.changed_by) == (False, None, "alice")
        decisions = (
            await session.scalars(
                sa.text("SELECT decision FROM step_log WHERE stage = 'control' ORDER BY id")
            )
        ).all()
        assert list(decisions) == ["stop all work", "resume all work"]


async def test_stop_needs_a_reason_and_a_name() -> None:
    assert (await _cli("stop", "--by", "bob")).exit_code == 2
    assert (await _cli("resume")).exit_code == 2


async def test_repo_set_source(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    await _cli("repo", "add", "aegis", "acme", "shop", "main")

    ok = await _cli("repo", "set-source", "aegis", "acme", "shop", "https://github.com/acme/shop")
    assert ok.exit_code == 0, ok.output
    assert (await _cli("repo", "set-source", "aegis", "acme", "shop", "fixture:python-tiny")).exit_code == 0
    async with async_sessionmaker(db_engine)() as session:
        assert await session.scalar(sa.text("SELECT source FROM repositories")) == "fixture:python-tiny"

    for bad in ("https://gitlab.com/acme/shop", "http://github.com/acme/shop", "fixture:Bad Name", "", "x"):
        refused = await _cli("repo", "set-source", "aegis", "acme", "shop", bad)
        assert refused.exit_code == 1
        assert "source must be" in refused.output
    missing = await _cli("repo", "set-source", "aegis", "acme", "nope", "fixture:x")
    assert (missing.exit_code, "not registered" in missing.output) == (1, True)

    # a GitLab repository is filled from its GitLab host only
    added = await _cli("repo", "add", "aegis", "acme", "web", "main", "--provider", "gitlab")
    assert added.exit_code == 0, added.output
    on_gitlab = await _cli("repo", "set-source", "aegis", "acme", "web", "https://gitlab.com/acme/web")
    assert on_gitlab.exit_code == 0, on_gitlab.output
    on_github = await _cli("repo", "set-source", "aegis", "acme", "web", "https://github.com/acme/web")
    assert (on_github.exit_code, "source must be on gitlab.com" in on_github.output) == (1, True)


async def test_repo_set_build(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    await _cli("repo", "add", "aegis", "acme", "shop", "main")

    ok = await _cli(
        "repo", "set-build", "aegis", "acme", "shop",
        "--image", "python-3.12", "--install", "pip install -r r.txt", "--test", "python -m pytest", "--format", "junit",
    )  # fmt: skip
    assert ok.exit_code == 0, ok.output
    async with async_sessionmaker(db_engine)() as session:
        stored = await session.scalar(sa.text("SELECT build_override FROM repositories"))
    assert stored == {
        "image": "python-3.12",
        "install": "pip install -r r.txt",
        "test": "python -m pytest",
        "format": "junit",
    }

    for args in (
        ["--test", "x"],
        ["--image", "python-3.12"],
        ["--image", "p", "--test", "x", "--format", "tap"],
    ):
        refused = await _cli("repo", "set-build", "aegis", "acme", "shop", *args)
        assert refused.exit_code == 1
    missing = await _cli("repo", "set-build", "aegis", "acme", "nope", "--image", "p", "--test", "t")
    assert (missing.exit_code, "not registered" in missing.output) == (1, True)

    cleared = await _cli("repo", "set-build", "aegis", "acme", "shop", "--clear")
    assert cleared.exit_code == 0
    async with async_sessionmaker(db_engine)() as session:
        assert await session.scalar(sa.text("SELECT build_override IS NULL FROM repositories")) is True


async def test_repo_set_app(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    await _cli("repo", "add", "aegis", "acme", "shop", "main")
    async with async_sessionmaker(db_engine)() as session:
        [repository] = await clients_repo.list_repositories(session, "aegis")
        assert await load_app_profile(session, repository.id) is None  # no app URL yet

    ok = await _cli(
        "repo", "set-app", "aegis", "acme", "shop",
        "--url", "https://app.acme.test/shop", "--version-url", "https://app.acme.test/version",
        "--allow-writes", "--auth-env", "ACME_APP_AUTH",
    )  # fmt: skip
    assert ok.exit_code == 0, ok.output
    assert "now tests the app at https://app.acme.test/shop (writes allowed)" in ok.output
    async with async_sessionmaker(db_engine)() as session:
        [repository] = await clients_repo.list_repositories(session, "aegis")
        assert await load_app_profile(session, repository.id) == AppProfile(
            url="https://app.acme.test/shop",
            version_url="https://app.acme.test/version",
            write_allowed=True,
            auth_env="ACME_APP_AUTH",
        )

    # the second call replaces the whole profile: no writes, no version URL, no auth
    again = await _cli("repo", "set-app", "aegis", "acme", "shop", "--url", "https://app.acme.test")
    assert again.exit_code == 0, again.output
    assert "(read only)" in again.output
    async with async_sessionmaker(db_engine)() as session:
        [repository] = await clients_repo.list_repositories(session, "aegis")
        assert await load_app_profile(session, repository.id) == AppProfile(
            url="https://app.acme.test", version_url=None, write_allowed=False, auth_env=None
        )

    missing = await _cli("repo", "set-app", "aegis", "acme", "nope", "--url", "https://app.acme.test")
    assert (missing.exit_code, "not registered" in missing.output) == (1, True)


async def test_repo_set_app_for_an_environment_keeps_the_default(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    await _cli("repo", "add", "aegis", "acme", "shop", "main")
    await _cli("repo", "set-app", "aegis", "acme", "shop", "--url", "https://app.acme.test")
    staged = await _cli(
        "repo",
        "set-app",
        "aegis",
        "acme",
        "shop",
        "--url",
        "https://staging.acme.test",
        "--environment",
        "staging",
    )
    assert staged.exit_code == 0, staged.output
    assert "in staging at https://staging.acme.test" in staged.output
    async with async_sessionmaker(db_engine)() as session:
        [repository] = await clients_repo.list_repositories(session, "aegis")
        default = AppProfile(
            url="https://app.acme.test", version_url=None, write_allowed=False, auth_env=None
        )
        assert await load_app_profile(session, repository.id) == default
        assert await load_app_profile(session, repository.id, "other") == default
        staging = await load_app_profile(session, repository.id, "staging")
        assert staging is not None and staging.url == "https://staging.acme.test"

    missing = await _cli(
        "repo", "set-app", "aegis", "acme", "nope", "--url", "https://x.test", "--environment", "e"
    )
    assert (missing.exit_code, "not registered" in missing.output) == (1, True)


async def test_repo_set_preview(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    await _cli("repo", "add", "aegis", "acme", "shop", "main")

    ok = await _cli(
        "repo", "set-preview", "aegis", "acme", "shop",
        "--install", "npm ci", "--start", "npm run preview -- --port 4173",
        "--url", "http://127.0.0.1:4173", "--path", "/", "--path", "/orders",
    )  # fmt: skip
    assert ok.exit_code == 0, ok.output
    assert "screenshots /, /orders of the app at http://127.0.0.1:4173" in ok.output
    async with async_sessionmaker(db_engine)() as session:
        stored = await session.scalar(sa.text("SELECT preview FROM repositories"))
    assert stored == {
        "image": "browser",
        "install": "npm ci",
        "start": "npm run preview -- --port 4173",
        "url": "http://127.0.0.1:4173",
        "paths": ["/", "/orders"],
    }

    remote = await _cli(
        "repo", "set-preview", "aegis", "acme", "shop",
        "--start", "npm start", "--url", "https://app.acme.test", "--path", "/",
    )  # fmt: skip
    assert remote.exit_code == 1 and "--url" in remote.output
    no_pages = await _cli(
        "repo", "set-preview", "aegis", "acme", "shop", "--start", "x", "--url", "http://127.0.0.1:1"
    )
    assert no_pages.exit_code == 1 and "--path:" in no_pages.output
    missing = await _cli(
        "repo", "set-preview", "aegis", "acme", "nope", "--start", "x", "--url", "http://127.0.0.1:1", "--path", "/"
    )  # fmt: skip
    assert (missing.exit_code, "not registered" in missing.output) == (1, True)

    cleared = await _cli("repo", "set-preview", "aegis", "acme", "shop", "--clear")
    assert cleared.exit_code == 0 and "no screenshots" in cleared.output
    async with async_sessionmaker(db_engine)() as session:
        assert await session.scalar(sa.text("SELECT preview IS NULL FROM repositories")) is True


async def test_lessons_can_be_listed_and_deleted(db_engine: AsyncEngine) -> None:
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        session.add(SupervisorLesson(scope="repository", key="acme/shop", lesson="use the fixtures profile"))
    listing = await _cli("lessons", "list", "--repository", "acme/shop")
    assert listing.exit_code == 0, listing.output
    assert "use the fixtures profile" in listing.output
    lesson_id = listing.output.split()[0]

    assert (await _cli("lessons", "delete", lesson_id)).exit_code == 0
    assert "no lessons kept" in (await _cli("lessons", "list")).output
    assert (await _cli("lessons", "delete", lesson_id)).exit_code == 1


async def test_tokens_are_reported_by_client_repository_agent_and_model(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        submitted = await submit(
            session,
            client_id="aegis",
            idempotency_key="k-tokens",
            request=WorkItemRequest.model_validate(valid_request()),
        )
        item_id = submitted.item.id
        await append(
            session,
            work_item_id=item_id,
            stage="planner",
            round=0,
            kind=StepKind.MODEL_CALL,
            input={"agent": "sdlc_planner"},
            rationale="",
            decision="reply",
            output={"input_tokens": 1000, "output_tokens": 200, "model": "gpt-x"},
        )
        await append(
            session,
            work_item_id=item_id,
            stage="supervisor",
            round=0,
            kind=StepKind.DECISION,
            input={"agent_key": "sdlc_supervisor", "model": "gpt-y", "tokens": 300},
            rationale="",
            decision="supervisor: queue PLANNING",
            output={},
        )

    report = await _cli("tokens", "--since", "2000-01-01")

    assert report.exit_code == 0, report.output
    assert "sdlc_planner" in report.output and "1200" in report.output
    assert "sdlc_supervisor" in report.output and "300" in report.output
    assert report.output.strip().endswith("1500")


async def test_parked_events_are_listed_and_replayed(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    async with factory() as session, session.begin():
        submitted = await submit(
            session,
            client_id="aegis",
            idempotency_key="k-parked",
            request=WorkItemRequest.model_validate(valid_request()),
        )
        item_id = submitted.item.id
        await outbox.emit(session, submitted.item, EventType.ACCEPTED, {})
        await session.execute(
            sa.update(WorkItemEvent)
            .where(WorkItemEvent.work_item_id == item_id)
            .values(parked_at=sa.func.now(), attempts=50, last_error="HTTP 500")
        )

    listed = await _cli("events", "parked")
    assert listed.exit_code == 0, listed.output
    assert str(item_id) in listed.output and "HTTP 500" in listed.output

    replayed = await _cli("events", "replay", str(item_id))
    assert replayed.exit_code == 0, replayed.output
    assert "will be delivered again" in replayed.output
    assert "no parked events" in (await _cli("events", "parked")).output
    assert (await _cli("events", "replay", "not-an-id")).exit_code == 1


async def test_set_app_refuses_an_app_the_service_must_not_reach(db_engine: AsyncEngine) -> None:
    await _cli("client", "add", "aegis", "Aegis", "https://aegis.test/hook", "https://aegis.test/jwks")
    await _cli("repo", "add", "aegis", "acme", "shop", "main")
    refused = await _cli("repo", "set-app", "aegis", "acme", "shop", "--url", "http://169.254.169.254")
    assert refused.exit_code == 1
    assert "metadata" in refused.output
