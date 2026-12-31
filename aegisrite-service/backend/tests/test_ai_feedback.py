"""Thumbs on the diagnosis, the fix and the code review, and the Accuracy view (Aegis wave 3)."""

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.models.solution import SolutionFeedback
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.test_plan_proposals import f04
from tests.test_requested_plans import solution


async def test_thumbs_are_stored_audited_and_added_up_per_agent(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory, **f04())
    await solution(session_factory, incident_id)
    headers = await auth_headers(db_client, "OnCall")
    url = f"/api/v1/incidents/{incident_id}/ai-feedback"

    no_version = await db_client.post(
        url, json={"subject": "diagnosis", "verdict": "up"}, headers=headers
    )
    assert (no_version.status_code, no_version.json()["error"]["code"]) == (422, "INVALID_FEEDBACK")
    missing = await db_client.post(
        url, json={"subject": "diagnosis", "verdict": "up", "ref": "9"}, headers=headers
    )
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "SOLUTION_NOT_FOUND")

    for body in (
        {"subject": "diagnosis", "verdict": "up", "ref": "1"},
        {"subject": "diagnosis", "verdict": "down", "ref": "1", "reason": "Wrong table"},
        {"subject": "fix", "verdict": "up"},
        {"subject": "code_review", "verdict": "down", "reason": "Missed a null check", "ref": "7"},
    ):
        resp = await db_client.post(url, json=body, headers=headers)
        assert resp.status_code == 201, resp.text

    listed = (await db_client.get(url, headers=headers)).json()["data"]
    assert [(f["subject"], f["agent_key"], f["verdict"]) for f in listed] == [
        ("diagnosis", "diagnose", "up"),
        ("diagnosis", "diagnose", "down"),
        ("fix", "planning", "up"),
        ("code_review", "sdlc_reviewer", "down"),
    ]
    async with session_factory() as session:
        kept = (await session.execute(select(SolutionFeedback.verdict))).scalars().all()
        events = (await session.execute(select(AuditBlock.event_type))).scalars().all()
    assert sorted(kept) == [
        "accept",
        "reject",
    ]  # the evaluation set still gets the diagnosis thumbs
    assert events.count("AI_FEEDBACK") == 2

    accuracy = (await db_client.get("/api/v1/feedback/accuracy", headers=headers)).json()["data"]
    by_key = {a["agent_key"]: a for a in accuracy}
    # The same person's later thumb on the same thing replaces the earlier one.
    assert by_key["diagnose"]["days_30"] == {"up": 0, "down": 1, "percent_up": 0.0}
    assert by_key["planning"]["days_90"] == {"up": 1, "down": 0, "percent_up": 100.0}
    assert by_key["diagnose"]["latest_down"][0]["reason"] == "Wrong table"
    assert by_key["sdlc_reviewer"]["latest_down"][0]["reason"] == "Missed a null check"
