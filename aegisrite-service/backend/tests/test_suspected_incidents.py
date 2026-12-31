"""Suspected incidents (story 11, decision G10): opened with low confidence, then confirmed or
dismissed by a person. The workflow side is in test_incident_workflow.py."""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.core.config import settings
from app.models.audit import AuditBlock
from app.models.fix_history import FixHistory
from app.schemas.incident import DetectionEventIn
from app.services import incident_control
from app.services.audit_service import verify_chain_integrity
from app.services.incident_service import is_suspected
from app.workflows.types import CloseIncidentRequest, ConfirmIncidentRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count, load_incident, raise_incident, timeline_types

EVENT = {
    "event_id": "evt-1",
    "rule_id": "U01",
    "product": "RITESYNC",
    "environment": "LOCAL_STACK",
    "entity": "ritesync-loader",
    "summary": "New error type on ritesync-loader",
}


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, False),  # a rule match without a confidence
        ({"confidence": 0.9}, False),
        ({"confidence": settings.suspected_confidence_below}, False),  # "below" is strict
        ({"confidence": settings.suspected_confidence_below - 0.01}, True),
        ({"suspected": True, "confidence": 0.95}, True),  # the decider said so
    ],
)
def test_low_confidence_or_the_deciders_word_makes_it_suspected(
    changes: dict[str, Any], expected: bool
) -> None:
    assert is_suspected(DetectionEventIn.model_validate(EVENT | changes)) is expected


# --- against PostgreSQL ------------------------------------------------------------------------


async def test_a_suspected_detection_opens_a_suspected_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, suspected=True)
    incident = await load_incident(session_factory, incident_id)
    assert incident.status == "SUSPECTED"


async def test_confirming_makes_it_open_once_and_is_audited(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, suspected=True)
    activities = IncidentActivities(session_factory)
    request = ConfirmIncidentRequest(incident_id, "operator@aegis.test", "user", "Real fault")

    assert await run_activity(activities.confirm_incident, request) is True
    assert await run_activity(activities.confirm_incident, request) is False  # a retry

    incident = await load_incident(session_factory, incident_id)
    assert incident.status == "OPEN"
    assert await timeline_types(session_factory, incident_id) == ["DETECTED", "CONFIRMED"]
    assert await audit_count(session_factory, "INCIDENT_CONFIRMED") == 1


async def test_dismissing_closes_it_as_a_false_positive_with_the_reason(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, suspected=True)
    await run_activity(
        IncidentActivities(session_factory).close_incident,
        CloseIncidentRequest(
            incident_id, "dismissed", "operator@aegis.test", "user", "A test load, not a fault"
        ),
    )

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.close_reason) == ("CLOSED", "dismissed")
    async with session_factory() as session:
        record = (
            await session.execute(
                select(FixHistory).where(FixHistory.incident_id == uuid.UUID(incident_id))
            )
        ).scalar_one()
        chain = list(
            (
                await session.execute(select(AuditBlock).order_by(AuditBlock.sequence_number))
            ).scalars()
        )
    assert (record.category, record.category_note, record.review_status, record.outcome) == (
        "false_positive",
        "A test load, not a fault",
        "categorised",
        "dismissed",
    )
    assert record.categorised_by == "operator@aegis.test"
    assert await audit_count(session_factory, "SUSPECTED_DISMISSED") == 1
    assert verify_chain_integrity(chain).valid


class _Signals:
    """Stands in for Core: records the signals the API sends to incident workflows."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, Any]] = []

    def get_workflow_handle(self, workflow_id: str) -> "_Signals._Handle":
        return _Signals._Handle(self, workflow_id)

    class _Handle:
        def __init__(self, owner: "_Signals", workflow_id: str) -> None:
            self.owner, self.workflow_id = owner, workflow_id

        async def signal(self, name: str, arg: Any = None) -> None:
            self.owner.sent.append((self.workflow_id, name, arg))


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> _Signals:
    signals = _Signals()

    async def client() -> _Signals:
        return signals

    monkeypatch.setattr(incident_control, "get_core_client", client)
    return signals


async def test_the_api_confirms_and_dismisses_only_suspected_incidents(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Signals,
) -> None:
    suspected_id, _ = await raise_incident(session_factory, suspected=True)
    open_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")
    headers = await auth_headers(db_client)

    confirmed = await db_client.post(
        f"/api/v1/incidents/{suspected_id}:confirm", json={}, headers=headers
    )
    assert confirmed.status_code == 202
    assert confirmed.json()["data"]["status"] == "confirming"
    dismissed = await db_client.post(
        f"/api/v1/incidents/{suspected_id}:dismiss",
        json={"reason": "A test load"},
        headers=headers,
    )
    assert dismissed.status_code == 202
    [(_, first, confirm), (_, second, dismiss)] = core.sent
    assert (first, confirm.actor, confirm.reason) == (
        "confirm",
        "operator@aegis.test",
        "Confirmed as a real fault",
    )
    assert (second, dismiss.reason) == ("dismiss", "A test load")

    not_suspected = await db_client.post(
        f"/api/v1/incidents/{open_id}:dismiss", json={"reason": "A test load"}, headers=headers
    )
    assert not_suspected.status_code == 409
    assert not_suspected.json()["error"]["code"] == "NOT_SUSPECTED"
    no_reason = await db_client.post(
        f"/api/v1/incidents/{suspected_id}:dismiss", json={}, headers=headers
    )
    assert no_reason.status_code == 422


async def test_only_operators_and_admins_confirm(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Signals,
) -> None:
    suspected_id, _ = await raise_incident(session_factory, suspected=True)
    headers = await auth_headers(db_client, "OnCall")
    resp = await db_client.post(
        f"/api/v1/incidents/{suspected_id}:confirm", json={}, headers=headers
    )
    assert resp.status_code == 403
    assert core.sent == []


async def test_the_list_filters_suspected_incidents(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    suspected_id, _ = await raise_incident(session_factory, suspected=True)
    await raise_incident(session_factory, entity="STG_AR_INVOICES")
    headers = await auth_headers(db_client)
    rows = (await db_client.get("/api/v1/incidents?state=suspected", headers=headers)).json()
    assert [row["id"] for row in rows["data"]] == [suspected_id]
    assert rows["data"][0]["status"] == "SUSPECTED"
