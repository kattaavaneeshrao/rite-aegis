"""Health commentary and shift reports (stories C-07, C-08): written by the Assistant agent's
model from facts only; when it can't, or the agent is paused, the row says so with no text."""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.models import no_model, stand_in
from app.api.v1.health import get_commentary_starter
from app.api.v1.reports import get_report_starter
from app.main import app
from app.models.agent import AgentRun
from app.models.narrative import HealthCommentary, ShiftReport
from app.narratives.activities import STUB_RESPONDERS, NarrativeActivities
from app.narratives.facts import digest
from app.narratives.types import CommentaryRequest, ReportRequest
from app.schemas.audit import AuditActor
from app.services.governance_service import set_agent_paused
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident


def test_the_digest_ignores_ages_that_grow_every_minute() -> None:
    facts = {"from": "a", "open_incidents": [{"title": "x", "open_minutes": 3}]}
    later = {"from": "b", "open_incidents": [{"title": "x", "open_minutes": 33}]}
    changed = {"from": "b", "open_incidents": [{"title": "y", "open_minutes": 33}]}
    assert digest(facts) == digest(later) != digest(changed)


def writer(
    session_factory: async_sessionmaker[AsyncSession], llm: LLMGateway | None = None
) -> NarrativeActivities:
    return NarrativeActivities(session_factory, llm=llm or stand_in(STUB_RESPONDERS))


async def commentaries(
    session_factory: async_sessionmaker[AsyncSession],
) -> list[HealthCommentary]:
    async with session_factory() as session:
        rows = await session.execute(select(HealthCommentary).order_by(HealthCommentary.created_at))
        return list(rows.scalars())


async def test_a_busy_environment_gets_a_commentary_once_until_it_changes(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory)
    assert await writer(session_factory).write_commentary(CommentaryRequest()) == 1
    [row] = await commentaries(session_factory)
    assert (row.product, row.environment, row.status) == ("RITESYNC", "LOCAL_STACK", "written")
    assert row.text and row.text.startswith("Stand-in model (stub)")
    # The writing is a run of the Assistant agent, so the Agents page counts it.
    async with session_factory() as session:
        run = (await session.execute(select(AgentRun))).scalar_one()
    assert (run.capability, run.status, run.outcome) == ("write_commentary", "completed", "written")
    assert (run.product, run.environment) == ("RITESYNC", "LOCAL_STACK")
    # Nothing changed: not written again.
    assert await writer(session_factory).write_commentary(CommentaryRequest()) == 0


async def test_without_a_model_it_says_so_and_writes_nothing_up(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory)
    down = LLMGateway(no_model("No AI model is linked to the Assistant agent"))
    await writer(session_factory, down).write_commentary(CommentaryRequest())
    [row] = await commentaries(session_factory)
    assert (row.status, row.text) == ("unavailable", None)
    assert row.reason == "no_model: No AI model is linked to the Assistant agent"
    async with session_factory() as session:
        run = (await session.execute(select(AgentRun))).scalar_one()
    assert (run.status, run.outcome) == ("failed", "unavailable")


async def test_a_paused_ai_agent_writes_nothing(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory)
    async with session_factory() as session:
        await set_agent_paused(
            session,
            agent_key="assistant",
            product="RITESYNC",
            environment="LOCAL_STACK",
            paused=True,
            actor=AuditActor.user("ops@rite.digital"),
            reason="Quiet please",
        )
    await writer(session_factory).write_commentary(CommentaryRequest())
    [row] = await commentaries(session_factory)
    assert (row.status, row.text) == ("paused", None)
    async with session_factory() as session:  # it didn't run, so there is no run
        assert (await session.execute(select(AgentRun))).first() is None


async def test_a_shift_report_is_written_from_the_shifts_facts(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory)
    ids = await writer(session_factory).write_shift_report(
        ReportRequest("RITESYNC", "LOCAL_STACK", period_hours=8, requested_by="ops@rite.digital")
    )
    async with session_factory() as session:
        report = (await session.execute(select(ShiftReport))).scalar_one()
    assert [str(report.id)] == ids
    assert (report.status, report.requested_by) == ("written", "ops@rite.digital")
    assert report.period_end - report.period_start == timedelta(hours=8)
    assert report.facts["incidents_opened"] == 1
    assert report.facts["open_incidents"][0]["rule"] == "F01"
    async with session_factory() as session:
        run = (await session.execute(select(AgentRun))).scalar_one()
    assert (run.capability, run.status) == ("write_shift_report", "completed")


# --- The API ---


@pytest.fixture
def started() -> Iterator[list[tuple[str, ReportRequest]]]:
    calls: list[tuple[str, ReportRequest]] = []

    async def start(workflow_id: str, request: ReportRequest) -> None:
        calls.append((workflow_id, request))

    app.dependency_overrides[get_report_starter] = lambda: start
    try:
        yield calls
    finally:
        app.dependency_overrides.pop(get_report_starter, None)


async def test_reports_and_commentary_through_the_api(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    started: list[tuple[str, ReportRequest]],
) -> None:
    await raise_incident(session_factory)
    await writer(session_factory).write_commentary(CommentaryRequest())
    on_call = await auth_headers(db_client, "OnCall")
    shown = (
        await db_client.get(
            "/api/v1/health/commentary?product=RITESYNC&environment=LOCAL_STACK", headers=on_call
        )
    ).json()["data"]
    assert shown["status"] == "written" and shown["text"]

    refused = await db_client.post(
        "/api/v1/reports:generate",
        json={"product": "RITESYNC", "environment": "LOCAL_STACK"},
        headers=on_call,
    )
    assert refused.status_code == 403

    operator = await auth_headers(db_client, "Operator")
    asked = await db_client.post(
        "/api/v1/reports:generate",
        json={"product": "RITESYNC", "environment": "LOCAL_STACK"},
        headers=operator,
    )
    assert asked.status_code == 202
    [(workflow_id, request)] = started
    assert workflow_id.startswith("shift-report-ritesync-local_stack-")
    assert (request.environment, request.requested_by) == ("LOCAL_STACK", "operator@aegis.test")

    await writer(session_factory).write_shift_report(request)
    listed = (await db_client.get("/api/v1/reports?product=RITESYNC", headers=on_call)).json()
    assert [r["status"] for r in listed["data"]] == ["written"]
    assert datetime.fromisoformat(listed["data"][0]["period_end"]) <= datetime.now(UTC)


async def test_asking_for_a_commentary_writes_one_even_when_nothing_changed(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory)
    assert await writer(session_factory).write_commentary(CommentaryRequest()) == 1
    assert await writer(session_factory).write_commentary(CommentaryRequest()) == 0
    assert await writer(session_factory).write_commentary(CommentaryRequest(force=True)) == 1
    assert len(await commentaries(session_factory)) == 2


class CommentaryStarts:
    """Stands in for Core: records each start and says whether one was already running."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, CommentaryRequest]] = []
        self.already_running = False

    async def __call__(self, workflow_id: str, request: CommentaryRequest) -> bool:
        self.calls.append((workflow_id, request))
        return not self.already_running


@pytest.fixture
def commentary_started() -> Iterator[CommentaryStarts]:
    starts = CommentaryStarts()
    app.dependency_overrides[get_commentary_starter] = lambda: starts
    try:
        yield starts
    finally:
        app.dependency_overrides.pop(get_commentary_starter, None)


async def test_an_admin_or_operator_asks_for_a_new_commentary_through_the_api(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    commentary_started: CommentaryStarts,
) -> None:
    await raise_incident(session_factory)
    await writer(session_factory).write_commentary(CommentaryRequest())
    url = "/api/v1/health/commentary:refresh?product=RITESYNC&environment=LOCAL_STACK"
    on_call = await auth_headers(db_client, "OnCall")
    assert (await db_client.post(url, headers=on_call)).status_code == 403

    operator = await auth_headers(db_client, "Operator")
    asked = await db_client.post(url, headers=operator)
    assert asked.status_code == 202, asked.text
    data = asked.json()["data"]
    assert data["workflow_id"] == "commentary-refresh-ritesync-local_stack"
    assert data["already_running"] is False and data["previous_at"]
    [(workflow_id, request)] = commentary_started.calls
    assert (workflow_id, request.product, request.environment, request.force) == (
        "commentary-refresh-ritesync-local_stack",
        "RITESYNC",
        "LOCAL_STACK",
        True,
    )

    commentary_started.already_running = True
    again = (await db_client.post(url, headers=operator)).json()["data"]
    assert again["already_running"] is True

    unknown = await db_client.post(
        "/api/v1/health/commentary:refresh?product=RITESYNC&environment=NOPE", headers=operator
    )
    assert unknown.status_code == 404
