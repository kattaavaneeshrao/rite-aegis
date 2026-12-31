"""Do it myself (story 29, G31), against PostgreSQL: in hand, then closed as fixed by hand,
with the note as its record, eligible as fix knowledge (D5)."""

import uuid

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.models.fix_history import FixHistory
from app.workflows.types import CloseIncidentRequest, CloseRequest, TakeManuallyRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import load_incident, raise_incident, timeline_types
from tests.test_suspected_incidents import _Signals, core  # noqa: F401  (the fixture)


async def test_in_hand_then_done_is_a_manual_fix_kept_as_knowledge(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    activities = IncidentActivities(session_factory)
    taken = await run_activity(
        activities.take_manually,
        TakeManuallyRequest(
            incident_id=incident_id, actor="dba@aegis.test", actor_type="user", reason="DBA job"
        ),
    )
    assert taken is True
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("OPEN", "in_hand")
    assert "MANUAL_TAKEN" in await timeline_types(session_factory, incident_id)

    await run_activity(
        activities.close_incident,
        CloseIncidentRequest(
            incident_id=incident_id,
            close_reason="manual_fix",
            actor="dba@aegis.test",
            actor_type="user",
            reason="Rebuilt the index, then re-queued it",
        ),
    )

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.close_reason) == ("CLOSED", "manual_fix")
    async with session_factory() as session:
        record = (
            await session.execute(
                select(FixHistory).where(FixHistory.incident_id == uuid.UUID(incident_id))
            )
        ).scalar_one()
    assert (record.resolution_type, record.category, record.review_status) == (
        "manual",
        "fixed_manually",
        "categorised",
    )
    assert record.category_note == "Rebuilt the index, then re-queued it"
    assert record.knowledge_eligible is True


async def test_the_api_takes_it_on_and_says_done_only_once_in_hand(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Signals,  # noqa: F811
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    headers = await auth_headers(db_client, "CodeOwner")  # an approving role (G29)
    url = f"/api/v1/incidents/{incident_id}"

    early = await db_client.post(f"{url}:done", json={"reason": "Fixed"}, headers=headers)
    assert (early.status_code, early.json()["error"]["code"]) == (409, "NOT_IN_HAND")

    taken = await db_client.post(
        f"{url}:do-it-myself", json={"reason": "Quicker by hand"}, headers=headers
    )
    assert taken.status_code == 202, taken.text
    await run_activity(
        IncidentActivities(session_factory).take_manually,
        TakeManuallyRequest(
            incident_id=incident_id,
            actor="codeowner@aegis.test",
            actor_type="user",
            reason="Quicker by hand",
        ),
    )
    done = await db_client.post(f"{url}:done", json={"reason": "Re-queued it"}, headers=headers)
    assert done.status_code == 202, done.text
    assert [(name, arg) for _, name, arg in core.sent] == [
        (
            "do_it_myself",
            CloseRequest(actor="codeowner@aegis.test", actor_type="user", reason="Quicker by hand"),
        ),
        (
            "manual_done",
            CloseRequest(actor="codeowner@aegis.test", actor_type="user", reason="Re-queued it"),
        ),
    ]


async def test_a_blank_or_long_note_still_closes_the_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    """Review S1-02: a note the record's check or the ledger's column would refuse closes the
    incident anyway (the API refuses both first) instead of retrying for ever."""
    from app.activities.incidents import NO_NOTE
    from app.models.audit import AuditBlock

    activities = IncidentActivities(session_factory)
    long_note = "Rebuilt the index. " * 40  # 760 characters, over the ledger's 500
    for note, expected in (("   ", NO_NOTE), (long_note, long_note.strip())):
        incident_id, _ = await raise_incident(session_factory, entity=f"T_{uuid.uuid4().hex[:6]}")
        await run_activity(
            activities.close_incident,
            CloseIncidentRequest(
                incident_id=incident_id,
                close_reason="manual_fix",
                actor="dba@aegis.test",
                actor_type="user",
                reason=note,
            ),
        )
        assert (await load_incident(session_factory, incident_id)).status == "CLOSED"
        async with session_factory() as session:
            record = (
                await session.execute(
                    select(FixHistory).where(FixHistory.incident_id == uuid.UUID(incident_id))
                )
            ).scalar_one()
            reasons = [
                b.reason
                for b in (
                    await session.execute(
                        select(AuditBlock).where(AuditBlock.target_id == incident_id)
                    )
                ).scalars()
                if b.reason
            ]
        assert record.category_note == expected
        assert all(len(r) <= 500 for r in reasons)
    assert any(r.endswith(" [cut]") for r in reasons)


async def test_the_api_refuses_a_blank_or_overlong_note(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Signals,  # noqa: F811
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    headers = await auth_headers(db_client, "CodeOwner")
    url = f"/api/v1/incidents/{incident_id}"
    for body in ({"reason": "   "}, {"reason": "ab "}, {"reason": "x" * 501}):
        for action in (":do-it-myself", ":done"):
            resp = await db_client.post(f"{url}{action}", json=body, headers=headers)
            assert resp.status_code == 422, (action, body, resp.text)
    assert core.sent == []
