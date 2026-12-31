"""The incident list shows how often each incident was seen, with a per-hour series, and
group=storm folds the anomalies a storm absorbed into the storm's row."""

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.models.incident import Incident
from app.workflows.types import RepeatRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import detection, raise_incident


async def test_list_carries_occurrences_and_hourly_series(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    now = datetime.now(UTC)
    incident_id, first = await raise_incident(
        session_factory, entity="STG_O2C_ORDERS", occurred_at=now.isoformat()
    )
    for ago in (timedelta(minutes=1), timedelta(hours=3)):
        repeat = detection(entity="STG_O2C_ORDERS", occurred_at=(now - ago).isoformat())
        await run_activity(
            IncidentActivities(session_factory).record_repeat,
            RepeatRequest(incident_id=incident_id, detection=repeat),
        )
    other_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")
    headers = await auth_headers(db_client, "CodeOwner")

    rows = (await db_client.get("/api/v1/incidents", headers=headers)).json()["data"]
    by_id = {r["id"]: r for r in rows}
    row = by_id[incident_id]
    assert row["occurrences"] == 3 == row["detection_count"]
    series = row["occurrence_series"]
    assert len(series) == 24 and sum(series) == 3
    assert series[-1] >= 1  # the current hour (or the last, right after the hour turns)
    assert by_id[other_id]["occurrences"] == 1
    assert sum(by_id[other_id]["occurrence_series"]) == 1
    assert row["members"] == [] and row["affected_components"] == []
    assert first.event_id


async def _set_span(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str, first: datetime
) -> None:
    async with session_factory() as session, session.begin():
        await session.execute(
            update(Incident)
            .where(Incident.id == uuid.UUID(incident_id))
            .values(first_seen_at=first, last_seen_at=first + timedelta(minutes=5))
        )


async def test_group_storm_folds_anomalies_into_the_storm_row(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    now = datetime.now(UTC)
    storm_id, _ = await raise_incident(session_factory, rule="U02", entity="RITESYNC")
    await _set_span(session_factory, storm_id, now - timedelta(minutes=10))
    members = []
    for component in ("map-ctl", "map-ui"):
        member_id, _ = await raise_incident(session_factory, rule="U01", entity=component)
        await _set_span(session_factory, member_id, now - timedelta(minutes=20))
        members.append(member_id)
    # An anomaly from long before the storm stays its own row, as does an unrelated fault.
    old_id, _ = await raise_incident(session_factory, rule="U01", entity="old-box")
    await _set_span(session_factory, old_id, now - timedelta(hours=6))
    plain_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")
    headers = await auth_headers(db_client, "CodeOwner")

    flat = (await db_client.get("/api/v1/incidents", headers=headers)).json()["data"]
    assert len(flat) == 5
    assert all(r["members"] == [] for r in flat)

    grouped = (await db_client.get("/api/v1/incidents?group=storm", headers=headers)).json()["data"]
    assert {r["id"] for r in grouped} == {storm_id, old_id, plain_id}
    storm = next(r for r in grouped if r["id"] == storm_id)
    assert sorted(m["id"] for m in storm["members"]) == sorted(members)
    assert storm["affected_components"] == ["map-ctl", "map-ui"]
    assert next(r for r in grouped if r["id"] == plain_id)["members"] == []

    bad = await db_client.get("/api/v1/incidents?group=nope", headers=headers)
    assert bad.status_code == 422
