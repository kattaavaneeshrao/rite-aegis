"""Incident page UX: the display title from a diagnosis, why an incident was logged only, and
asking for a code fix anyway (`POST /incidents/{id}/code-fix:request`).

The title helper needs no database; the rest are database tests, skipped without
TEST_DATABASE_URL and run in CI.
"""

import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.services.logged_only import explain
from app.solution.titles import MAX_TITLE, display_title
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.sdlc_s5_helpers import (  # noqa: F401  (the fixtures)
    FakeSdlcService,
    awaiting_code_fix,
    code_fix_wiring,
    fake_service,
    sdlc_settings,
)

ASKER = "asker@aegis.test"
OTHER = "other.approver@aegis.test"
REASON = {"reason": "Diagnose found the cause in the code"}


def path(incident_id: str) -> str:
    return f"/api/v1/incidents/{incident_id}/code-fix:request"


# --- the display title ---


def test_the_title_is_the_first_sentence_of_the_cause() -> None:
    cause = "the total drops the last item. The app never adds it to the sum."
    assert display_title(cause) == "The total drops the last item"


def test_a_long_cause_is_cut_at_a_word_within_the_limit() -> None:
    title = display_title("word " * 60)
    assert title is not None and len(title) <= MAX_TITLE
    assert title.endswith("…") and not title.endswith(" …")


@pytest.mark.parametrize("cause", [None, "", "   ", "..."])
def test_an_empty_cause_gives_no_title(cause: str | None) -> None:
    assert display_title(cause) is None


def test_the_reason_for_no_plan_is_the_plans_own() -> None:
    row = ActionDecision(
        plan_kind="no_plan",
        no_plan_reason="The evidence is too thin to name a fix.",
        outcome="NO_ACTION",
    )
    assert explain(row) == "No plan: The evidence is too thin to name a fix."


def test_a_gate_answer_without_a_plan_reason_is_put_in_words() -> None:
    row = ActionDecision(plan_kind=None, reason="no_mapped_action", outcome="NO_ACTION", check_no=0)
    assert explain(row) == "No automatic action: no action is mapped to this fault."
    assert "recorded" in explain(None)


# --- the detail route ---


async def logged_only(session_factory: async_sessionmaker[AsyncSession]) -> str:
    incident_id, _ = await raise_incident(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(Incident)
            .where(Incident.id == uuid.UUID(incident_id))
            .values(status="LOGGED_ONLY")
        )
        session.add(
            ActionDecision(
                id=uuid.uuid4(),
                incident_id=uuid.UUID(incident_id),
                decision_seq=1,
                agent_key="planning",
                entity="STG_O2C_ORDERS",
                phase="proposal",
                outcome="NO_ACTION",
                check_no=0,
                reason="no_plan",
                policy_version="test",
                evaluated_at=datetime.now(UTC),
                latency_ms=1,
                plan_kind="no_plan",
                no_plan_reason="Nothing in the knowledge base fits this fault.",
                round=1,
            )
        )
        await session.commit()
    return incident_id


@pytest.mark.usefixtures("seeded_catalog")
async def test_a_logged_only_incident_says_why_and_keeps_both_titles(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    incident_id = await logged_only(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(Incident)
            .where(Incident.id == uuid.UUID(incident_id))
            .values(display_title="The total drops the last item")
        )
        await session.commit()
    headers = await auth_headers(db_client, "Operator", email=ASKER)

    data = (await db_client.get(f"/api/v1/incidents/{incident_id}", headers=headers)).json()["data"]

    assert data["logged_only_reason"] == "No plan: Nothing in the knowledge base fits this fault."
    assert data["display_title"] == "The total drops the last item"
    assert data["detection_title"] == data["title"] != data["display_title"]


@pytest.mark.usefixtures("seeded_catalog")
async def test_another_state_has_no_logged_only_reason(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    headers = await auth_headers(db_client, "Operator", email=ASKER)
    data = (await db_client.get(f"/api/v1/incidents/{incident_id}", headers=headers)).json()["data"]
    assert data["logged_only_reason"] is None and data["display_title"] is None


# --- asking for a code fix anyway ---


@pytest.mark.usefixtures("seeded_catalog")
async def test_asking_moves_the_incident_onto_the_code_fix_path_and_is_audited(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await logged_only(session_factory)
    headers = await auth_headers(db_client, "Operator", email=ASKER)

    response = await db_client.post(path(incident_id), json=REASON, headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"incident_id": incident_id, "status": "AWAITING_CODE_FIX"}
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None and incident.status == "AWAITING_CODE_FIX"
        latest = await session.scalar(
            select(ActionDecision)
            .where(ActionDecision.incident_id == incident.id)
            .order_by(ActionDecision.decision_seq.desc())
        )
        assert latest is not None
        assert (latest.decision_seq, latest.plan_kind, latest.requested_by) == (
            2,
            "code_change_needed",
            ASKER,
        )
        event = await session.scalar(
            select(IncidentEvent).where(
                IncidentEvent.incident_id == incident.id,
                IncidentEvent.type == "CODE_CHANGE_NEEDED",
            )
        )
        assert event is not None and event.actor == ASKER
        assert event.data["asked_anyway"] is True and event.data["reason"] == REASON["reason"]
        block = await session.scalar(
            select(AuditBlock).where(
                AuditBlock.event_type == "CODE_CHANGE_NEEDED", AuditBlock.target_id == incident_id
            )
        )
        assert block is not None and (block.actor, block.reason) == (ASKER, REASON["reason"])

    # The asker cannot approve it; someone else can (the same rule as for a plan).
    approve = f"/api/v1/incidents/{incident_id}/code-fix:approve"
    own = await db_client.post(approve, json=REASON, headers=headers)
    assert own.status_code == 403 and own.json()["error"]["code"] == "SELF_APPROVAL"
    other = await auth_headers(db_client, "Operator", email=OTHER)
    approved = await db_client.post(approve, json=REASON, headers=other)
    assert approved.status_code == 202, approved.text


@pytest.mark.usefixtures("seeded_catalog")
async def test_only_a_logged_only_incident_can_be_asked_for(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    headers = await auth_headers(db_client, "Operator", email=ASKER)
    response = await db_client.post(path(incident_id), json=REASON, headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "NOT_LOGGED_ONLY"


@pytest.mark.usefixtures("seeded_catalog")
async def test_a_viewer_cannot_ask_and_a_reason_is_needed(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    incident_id = await logged_only(session_factory)
    viewer = await auth_headers(db_client, "Viewer", email="viewer@aegis.test")
    assert (await db_client.post(path(incident_id), json=REASON, headers=viewer)).status_code == 403
    headers = await auth_headers(db_client, "Operator", email=ASKER)
    blank = await db_client.post(path(incident_id), json={"reason": " "}, headers=headers)
    assert blank.status_code == 422
    unknown = await db_client.post(path(str(uuid.uuid4())), json=REASON, headers=headers)
    assert unknown.status_code == 404
