"""The solution step's activity against PostgreSQL (story 22, decisions G24 to G27).

kb is unreachable here, so the knowledge tools answer from the pack's files: the fault's
catalog entry, its runbook section and its seeded past fixes (story 20). The model is the
stand-in, through the real LLM gateway.
"""

from typing import Any

import httpx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.providers import StubProvider
from app.knowledge import KnowledgeService
from app.knowledge.client import KnowledgeClient
from app.models.agent import Agent, AgentControl, AgentRun, AgentStep
from app.models.audit import AuditBlock
from app.models.solution import IncidentSolution
from app.settings.model import ModelConfig
from app.solution.activities import SolutionActivities
from app.solution.draft import TASK, stub_draft
from app.solution.types import SolutionOutcome, SolutionRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident, timeline_types
from tests.test_plan_proposals import OBJECT, f04

CONFIG = ModelConfig("stub", "", "", None, 20, 40, 24_000, 3, 60)


def refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def activities(
    session_factory: async_sessionmaker[AsyncSession], provider: StubProvider | None = None
) -> SolutionActivities:
    return SolutionActivities(
        session_factory,
        llm=LLMGateway(CONFIG, provider=provider or StubProvider(responders={TASK: stub_draft})),
        knowledge=KnowledgeService(
            session_factory,
            client=KnowledgeClient(
                base_url="http://kb.test", transport=httpx.MockTransport(refuse)
            ),
            timeout_seconds=1,
        ),
        budget_seconds=60,
        min_citations=2,
    )


async def draft(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    provider: StubProvider | None = None,
) -> SolutionOutcome:
    outcome: SolutionOutcome = await run_activity(
        activities(session_factory, provider).draft_solution,
        SolutionRequest(incident_id=incident_id),
    )
    return outcome


async def solutions(session_factory: async_sessionmaker[AsyncSession]) -> list[IncidentSolution]:
    async with session_factory() as session:
        rows = await session.execute(select(IncidentSolution).order_by(IncidentSolution.version))
        return list(rows.scalars())


async def blocks(session_factory: async_sessionmaker[AsyncSession], event: str) -> list[Any]:
    async with session_factory() as session:
        rows = await session.execute(select(AuditBlock).where(AuditBlock.event_type == event))
        return [b.payload for b in rows.scalars()]


async def test_a_known_fault_gets_a_cited_solution_recommending_its_plan(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())

    outcome = await draft(session_factory, incident_id)

    assert (outcome.recorded, outcome.version, outcome.source, outcome.rejected) == (
        True,
        1,
        "agent",
        False,
    )
    [solution] = await solutions(session_factory)
    assert (solution.path, solution.thin_evidence, solution.rejected) == ("straight", False, False)
    assert [c["ref"] for c in solution.citations] == ["F04", "fault-runbook.md#F04"]
    # Each citation keeps what its passage says, so the page can open it (story 26).
    assert "ConverRite folder" in solution.citations[1]["content"]
    assert [(s["code"], s["parameters"]) for s in solution.recommended_plan] == [
        ("A02", {"table": "PO_HEADERS_ALL", "object": OBJECT}),
        ("A03", {"table": "PO_HEADERS_ALL"}),
    ]
    assert all(check["ok"] for check in solution.validation)
    assert "SOLUTION_PROPOSED" in await timeline_types(session_factory, incident_id)
    [block] = await blocks(session_factory, "SOLUTION_PROPOSED")
    assert (block["source"], block["recommended"]) == ("agent", ["A02", "A03"])
    async with session_factory() as session:
        run = (
            await session.execute(
                select(AgentRun)
                .join(Agent, Agent.id == AgentRun.agent_id)
                .where(Agent.key == "diagnose")
            )
        ).scalar_one()
        steps = (
            (
                await session.execute(
                    select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.seq)
                )
            )
            .scalars()
            .all()
        )
    assert (run.capability, run.status) == ("draft_solution", "completed")
    # The draft's cause summary is the reasoning kept beside the model step.
    drafted = {s.step_type: s.rationale for s in steps}
    assert drafted["model_draft"] == solution.cause
    assert drafted["validate"] is None


async def test_with_the_model_unavailable_the_catalog_workaround_is_shown(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())

    outcome = await draft(session_factory, incident_id, StubProvider(["not json"] * 4))

    assert (outcome.source, outcome.reason) == ("catalog", "invalid_output")
    [solution] = await solutions(session_factory)
    assert solution.note == "AI explanation unavailable (invalid_output)"
    assert "Delete that exact .xdm" in solution.steps[0]
    # The plan still comes from the catalog (AC6 holds with the model off).
    assert [s["code"] for s in solution.recommended_plan] == ["A02", "A03"]


async def test_a_draft_failing_validation_twice_is_rejected_and_never_shown(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    """AC8: a draft recommending an action outside the plan, once and again."""
    incident_id, _ = await raise_incident(session_factory, **f04())
    bad = {
        "cause": "Something went wrong with the data model of the table.",
        "steps": ["Restart everything"],
        "risks": [],
        "recommended_actions": ["A99"],
        "confidence": 0.9,
        "citations": ["c1"],
    }

    outcome = await draft(session_factory, incident_id, StubProvider([bad, bad]))

    assert (outcome.rejected, outcome.source, outcome.version) == (True, "catalog", 2)
    rejected, shown = await solutions(session_factory)
    assert (rejected.rejected, rejected.version, rejected.source) == (True, 1, "agent")
    assert "A99" in (rejected.note or "")
    assert (shown.rejected, shown.source) == (False, "catalog")
    [block] = await blocks(session_factory, "SOLUTION_REJECTED")
    assert block["version"] == 1
    types = await timeline_types(session_factory, incident_id)
    assert types.index("SOLUTION_REJECTED") < types.index("SOLUTION_PROPOSED")


async def test_a_suspected_incident_waits_for_a_person(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04(suspected=True))
    outcome = await draft(session_factory, incident_id)
    assert (outcome.recorded, outcome.reason) == (False, "suspected")
    assert await solutions(session_factory) == []


async def test_a_paused_solution_agent_shows_the_catalog(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    async with session_factory() as session:
        agent = (await session.execute(select(Agent).where(Agent.key == "diagnose"))).scalar_one()
        session.add(
            AgentControl(
                agent_id=agent.id,
                product_id=None,
                environment_id=None,
                paused=True,
                forced_shadow=False,
                allow_list=[],
                limits={
                    "per_hour": None,
                    "per_action_entities": None,
                    "windows": [],
                    "freezes": [],
                },
                updated_by="admin@aegis.test",
            )
        )
        await session.commit()
    incident_id, _ = await raise_incident(session_factory, **f04())
    provider = StubProvider(responders={TASK: stub_draft})

    outcome = await draft(session_factory, incident_id, provider)

    assert (outcome.source, outcome.reason) == ("catalog", "paused")
    assert not provider.requests  # the model isn't asked


async def test_drafting_again_adds_a_version(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())
    await draft(session_factory, incident_id)
    again = await draft(session_factory, incident_id)
    assert again.version == 2
    assert [s.version for s in await solutions(session_factory)] == [1, 2]


async def test_the_console_reads_the_solution_shown_and_every_draft(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())
    headers = await auth_headers(db_client, "OnCall")
    url = f"/api/v1/incidents/{incident_id}"
    early = await db_client.get(f"{url}/solution", headers=headers)
    assert (early.status_code, early.json()["error"]["code"]) == (404, "SOLUTION_NOT_READY")

    bad = {
        "cause": "Something went wrong with the data model of the table.",
        "steps": ["Restart everything"],
        "risks": [],
        "recommended_actions": ["A99"],
        "confidence": 0.9,
        "citations": [],
    }
    await draft(session_factory, incident_id, StubProvider([bad, bad]))

    shown = (await db_client.get(f"{url}/solution", headers=headers)).json()["data"]
    assert (shown["version"], shown["source"], shown["rejected"]) == (2, "catalog", False)
    every = (await db_client.get(f"{url}/solutions", headers=headers)).json()["data"]
    assert [(s["version"], s["rejected"]) for s in every] == [(1, True), (2, False)]
