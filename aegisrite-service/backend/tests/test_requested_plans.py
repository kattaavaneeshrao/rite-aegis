"""Story 23's two gaps, against PostgreSQL:

- an unknown anomaly with no recommended action is routed to the owner of its box on the
  environment's System Map (story M-08);
- a person asks for a solution's recommended plan: it is proposed at tier `approve`, goes
  through the gate and an approval like any plan, and that person can't approve it (G30).
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.remediation import RemediationActivities
from app.ai.providers import StubProvider
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.models.product import Environment, Product
from app.models.solution import IncidentSolution
from app.models.system_map import MapVersion
from app.services.owners import Owner
from app.solution.draft import STUB_RESPONDERS
from app.workflows.types import (
    ActionRequest,
    PlanRequest,
    PrepareResult,
    ProposalRequest,
    ProposeRequest,
    ProposeResult,
)
from tests.fakes import OracleGate, run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import load_incident, raise_incident, set_mode, timeline_types
from tests.test_approve_and_run import approval_row, decide, execute, make_executor
from tests.test_solution_activity import draft
from tests.test_solution_investigation import anomaly
from tests.test_suspected_incidents import _Signals, core  # noqa: F401  (the fixture)

ASKER = "operator2@aegis.test"
LOADER = Owner(name="Loader team", contact="loader-team@rite.digital")


async def solution(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    *,
    version: int = 1,
    plan: list[dict[str, Any]] | None = None,
) -> None:
    async with session_factory() as session:
        session.add(
            IncidentSolution(
                id=uuid.uuid4(),
                incident_id=uuid.UUID(incident_id),
                version=version,
                source="agent",
                cause="The loader stalled on GL_JE_LINES.",
                steps=["Re-queue the table"],
                risks=[],
                confidence=0.6,
                citations=[],
                recommended_plan=plan
                if plan is not None
                else [
                    {
                        "code": "A01",
                        "parameters": {"table": "GL_JE_LINES"},
                        "preview": "Re-queue GL_JE_LINES",
                        "needs_approval": True,
                    }
                ],
                validation=[],
                thin_evidence=False,
                rejected=False,
                path="investigate",
                latency_ms=1,
            )
        )
        await session.commit()


async def propose(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str, seq: int, **asked: Any
) -> ProposeResult:
    result: ProposeResult = await run_activity(
        RemediationActivities(session_factory, OracleGate().gate).propose_action,
        ProposeRequest(incident_id=incident_id, decision_seq=seq, **asked),
    )
    return result


# --- routing ----------------------------------------------------------------------------------


async def save_map(
    session_factory: async_sessionmaker[AsyncSession], components: list[dict[str, Any]]
) -> None:
    """LOCAL_STACK's saved System Map, as an Admin would have saved it."""
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body={"components": components, "links": []},
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Who owns what",
            )
        )
        await session.commit()


def box(cid: str, type_: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": type_, "name": cid.title(), "x": 1, "y": 1, "values": values}


async def test_an_unknown_anomaly_with_no_action_goes_to_its_boxs_owner(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await save_map(
        session_factory,
        [
            box("aegis", "aegis"),
            box(
                "loader",
                "backend",
                components=["ritesync-loader"],
                owner=LOADER.name,
                owner_contact=LOADER.contact,
            ),
        ],
    )
    incident_id, _ = await raise_incident(session_factory, **anomaly())

    await draft(session_factory, incident_id, StubProvider(responders=STUB_RESPONDERS))

    incident = await load_incident(session_factory, incident_id)
    assert (incident.owner, incident.owner_contact) == (LOADER.name, LOADER.contact)
    assert "INCIDENT_ROUTED" in await timeline_types(session_factory, incident_id)
    async with session_factory() as session:
        shown = (await session.execute(select(IncidentSolution))).scalar_one()
    assert shown.note is not None and "Loader team (loader-team@rite.digital)" in shown.note

    # Drafted again, it isn't routed twice.
    await draft(session_factory, incident_id, StubProvider(responders=STUB_RESPONDERS))
    assert (await timeline_types(session_factory, incident_id)).count("INCIDENT_ROUTED") == 1


# --- a plan a person asks for ----------------------------------------------------------------


async def test_an_unknown_anomaly_proposes_nothing_on_its_own(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    result = await propose(session_factory, incident_id, 1)
    assert (result.outcome, result.next_step) == ("NO_ACTION", "none")


async def test_the_plan_a_person_asks_for_is_approved_by_someone_else_and_runs(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    await solution(session_factory, incident_id)

    result = await propose(
        session_factory, incident_id, 1, solution_version=1, requested_by=ASKER, reason="Re-queue"
    )

    # Tier approve, not the anomaly's investigate (which no approval releases, check 9).
    assert (result.outcome, result.check, result.next_step) == (
        "NEEDS_APPROVAL",
        8,
        "request_approval",
    )
    async with session_factory() as session:
        decision = (await session.execute(select(ActionDecision))).scalar_one()
    assert (decision.requested_by, decision.solution_version, decision.action_code) == (
        ASKER,
        1,
        "A01",
    )
    assert decision.input is not None and decision.input["tier"] == "approve"
    assert "PLAN_REQUESTED" in await timeline_types(session_factory, incident_id)

    executor = make_executor(session_factory)
    prepared: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )
    assert prepared.approval is not None
    assert ASKER in prepared.approval.barred  # the requester can't approve it (G30)
    approval = await approval_row(session_factory, prepared)
    assert (approval.requested_by, approval.parameters) == (ASKER, {"table": "GL_JE_LINES"})

    await decide(session_factory, prepared)  # by admin@aegis.test
    started = await execute(executor, prepared)
    assert started.status == "started", started  # the last check kept tier approve


async def test_a_solution_recommending_nothing_proposes_nothing(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    await solution(session_factory, incident_id, plan=[])
    result = await propose(session_factory, incident_id, 1, solution_version=1, requested_by=ASKER)
    assert (result.outcome, result.reason) == ("NO_ACTION", "no_recommended_plan")


async def test_the_api_asks_for_the_shown_solutions_plan_only(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Signals,  # noqa: F811
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    headers = await auth_headers(db_client)
    url = f"/api/v1/incidents/{incident_id}/solution:propose"
    body = {"version": 1, "reason": "Re-queue it"}

    none = await db_client.post(url, json=body, headers=headers)
    assert (none.status_code, none.json()["error"]["code"]) == (404, "SOLUTION_NOT_FOUND")

    await solution(session_factory, incident_id, version=1, plan=[])
    nothing = await db_client.post(url, json=body, headers=headers)
    assert (nothing.status_code, nothing.json()["error"]["code"]) == (409, "NO_RECOMMENDED_ACTION")

    await solution(session_factory, incident_id, version=2)
    replaced = await db_client.post(url, json=body, headers=headers)
    assert (replaced.status_code, replaced.json()["error"]["code"]) == (409, "SOLUTION_REPLACED")

    asked = await db_client.post(url, json={"version": 2, "reason": "Re-queue it"}, headers=headers)
    assert asked.status_code == 202, asked.text
    [(_, name, request)] = core.sent
    assert name == "propose_solution_plan"
    assert request == PlanRequest(
        actor="operator@aegis.test", actor_type="user", version=2, reason="Re-queue it"
    )


async def test_the_api_asks_for_another_proposal_only_when_none_is_in_flight(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Signals,  # noqa: F811
) -> None:
    """G28: after a rejection, a person asks for another proposal; they become its requester."""
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    headers = await auth_headers(db_client)
    url = f"/api/v1/incidents/{incident_id}:repropose"

    asked = await db_client.post(url, json={"reason": "The load moved"}, headers=headers)
    assert asked.status_code == 202, asked.text
    [(_, name, request)] = core.sent
    assert (name, request) == (
        "repropose",
        ProposalRequest(actor="operator@aegis.test", actor_type="user", reason="The load moved"),
    )

    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        incident.status = "AWAITING_APPROVAL"
        await session.commit()
    busy = await db_client.post(url, json={"reason": "Again"}, headers=headers)
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "ACTION_IN_PROGRESS")
