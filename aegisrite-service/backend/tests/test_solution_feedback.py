"""Feedback on a suggested solution, and its export to the evaluation set (story 26, G32)."""

import uuid
from datetime import UTC, datetime
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.models.incident import Incident
from app.models.solution import IncidentSolution, SolutionFeedback
from app.solution.feedback import evaluation_case, export_cases
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.test_plan_proposals import f04
from tests.test_requested_plans import solution


def feedback(**changes: Any) -> SolutionFeedback:
    fields: dict[str, Any] = {
        "version": 1,
        "verdict": "accept",
        "edited_text": None,
        "note": "Right fix",
        "expected_plan": None,
        "given_by": "operator@aegis.test",
        "given_at": datetime(2026, 10, 15, tzinfo=UTC),
    }
    return SolutionFeedback(**(fields | changes))


def incident() -> Incident:
    return Incident(
        id=uuid.uuid4(),
        incident_key="INC-7",
        rule_id="F04",
        entity="PO_HEADERS_ALL",
        summary="Leftover data model",
        diagnostic_pack={"evidence": [{"line": "already exists", "component": "ritesync-loader"}]},
    )


def drafted() -> IncidentSolution:
    return IncidentSolution(recommended_plan=[{"code": "A02"}, {"code": "A03"}])


def test_an_accepted_solution_becomes_a_case_expecting_its_plan() -> None:
    case = evaluation_case(feedback(), drafted(), incident())
    assert case is not None
    assert case["expected"] == {"plan": ["A02", "A03"]}
    assert (case["rule"], case["component"], case["lines"]) == (
        "F04",
        "ritesync-loader",
        ["already exists"],
    )
    assert case["source"].startswith("solution feedback (accept) by operator@aegis.test")


def test_an_edit_or_rejection_counts_only_with_the_plan_the_person_gave() -> None:
    told = evaluation_case(feedback(verdict="reject", expected_plan=[]), drafted(), incident())
    assert told is not None and told["expected"] == {"plan": []}
    assert evaluation_case(feedback(verdict="reject"), drafted(), incident()) is None
    assert evaluation_case(feedback(verdict="edit", edited_text="x"), drafted(), incident()) is None


# --- against PostgreSQL -----------------------------------------------------------------------


async def test_feedback_is_recorded_listed_and_audited(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())
    await solution(session_factory, incident_id)
    headers = await auth_headers(db_client, "OnCall")  # any role may give feedback
    url = f"/api/v1/incidents/{incident_id}/solution/feedback"

    missing = await db_client.post(url, json={"version": 9, "verdict": "accept"}, headers=headers)
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "SOLUTION_NOT_FOUND")
    no_text = await db_client.post(url, json={"version": 1, "verdict": "edit"}, headers=headers)
    assert (no_text.status_code, no_text.json()["error"]["code"]) == (422, "INVALID_FEEDBACK")
    no_action = await db_client.post(
        url, json={"version": 1, "verdict": "reject", "expected_plan": ["A99"]}, headers=headers
    )
    assert no_action.status_code == 422 and "A99" in no_action.json()["error"]["message"]

    accepted = await db_client.post(
        url, json={"version": 1, "verdict": "accept", "note": "Right fix"}, headers=headers
    )
    assert accepted.status_code == 201, accepted.text
    edited = await db_client.post(
        url,
        json={"version": 1, "verdict": "edit", "edited_text": "Re-queue it first", "note": "Order"},
        headers=headers,
    )
    assert edited.json()["data"]["edited_text"] == "Re-queue it first"

    listed = (await db_client.get(url, headers=headers)).json()["data"]
    assert [f["verdict"] for f in listed] == ["accept", "edit"]
    async with session_factory() as session:
        blocks = (
            (
                await session.execute(
                    select(AuditBlock).where(AuditBlock.event_type == "SOLUTION_FEEDBACK")
                )
            )
            .scalars()
            .all()
        )
    assert [b.payload["verdict"] for b in blocks] == ["accept", "edit"]


async def test_the_export_takes_the_latest_feedback_per_solution_with_a_plan(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    first_id, _ = await raise_incident(session_factory, **f04())
    second_id, _ = await raise_incident(session_factory, **f04(entity="GL_BALANCES"))
    await solution(session_factory, first_id)
    await solution(session_factory, second_id)
    headers = await auth_headers(db_client)
    for incident_id, body in (
        (first_id, {"version": 1, "verdict": "reject", "expected_plan": ["A02", "A03"]}),
        (first_id, {"version": 1, "verdict": "accept"}),
        (second_id, {"version": 1, "verdict": "reject", "note": "Wrong, but I can't say what"}),
    ):
        resp = await db_client.post(
            f"/api/v1/incidents/{incident_id}/solution/feedback", json=body, headers=headers
        )
        assert resp.status_code == 201, resp.text

    async with session_factory() as session:
        [case] = await export_cases(session, product="RITESYNC")
        assert await export_cases(session, product="OTHERAPP") == []
    # The later accept wins over the earlier reject; the second says no plan, so it's left out.
    assert case["expected"] == {"plan": ["A01"]}  # what the stored solution recommended
    assert case["source"].startswith("solution feedback (accept)")
