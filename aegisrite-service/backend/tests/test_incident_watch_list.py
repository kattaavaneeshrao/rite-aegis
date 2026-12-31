"""The incident list shows an incident's Oversight watch and filters on state=watching."""

import uuid
from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.sdlc import SdlcWatch, SdlcWorkItem
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.sdlc_s7_helpers import Fix, approved_fix


async def add_watch(
    factory: async_sessionmaker[AsyncSession],
    fix: Fix,
    status: str,
    until: datetime,
    *,
    created: datetime | None = None,
) -> None:
    async with factory() as session, session.begin():
        session.add(
            SdlcWatch(
                id=uuid.uuid4(),
                incident_id=uuid.UUID(fix.incident_id),
                sdlc_work_item_id=fix.item_id,
                workflow_id=f"oversight-watch-{uuid.uuid4()}",
                status=status,
                started_at=until - timedelta(days=7),
                watch_until=until,
                check_every_seconds=86_400,
                created_at=created or datetime.now(UTC),
            )
        )


async def test_watching_incidents_carry_their_watch_and_filter(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    plain_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")
    watched = await approved_fix(session_factory, entity="STG_O2C_ORDERS", work_item_id="wi-w")
    until = datetime.now(UTC) + timedelta(days=4, hours=3)
    await add_watch(session_factory, watched, "watching", until)
    back = await approved_fix(session_factory, entity="STG_O2C_ORDERS_2", work_item_id="wi-b")
    await add_watch(session_factory, back, "reopened", until)
    headers = await auth_headers(db_client, "CodeOwner")

    everything = (await db_client.get("/api/v1/incidents", headers=headers)).json()["data"]
    by_id = {r["id"]: r for r in everything}
    assert len(everything) == 3
    assert by_id[plain_id]["watch_status"] is None and by_id[plain_id]["watch_until"] is None
    assert by_id[watched.incident_id]["watch_status"] == "watching"
    assert by_id[watched.incident_id]["watch_until"] is not None
    assert by_id[back.incident_id]["watch_status"] == "reopened"

    only = (await db_client.get("/api/v1/incidents?state=watching", headers=headers)).json()
    assert [r["id"] for r in only["data"]] == [watched.incident_id]


async def test_only_the_latest_watch_counts_and_rows_do_not_repeat(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    fix = await approved_fix(session_factory)
    now = datetime.now(UTC)
    # An earlier watch that ended in a reopen, then the current one on the same incident.
    await add_watch(
        session_factory, fix, "reopened", now - timedelta(days=1), created=now - timedelta(days=8)
    )
    async with session_factory() as session, session.begin():
        second = SdlcWorkItem(
            id=uuid.uuid4(),
            incident_id=uuid.UUID(fix.incident_id),
            approval_id=uuid.uuid4(),
            work_item_id="wi-second",
            idempotency_key="k-second",
            status="RESOLVED",
            round=2,
            approver="a",
            requester="r",
            approval_reason="again",
            repository="rite/ritesync",
            base_branch="main",
            request={},
            attempts=0,
            last_event_seq=0,
        )
        session.add(second)
        await session.flush()
        session.add(
            SdlcWatch(
                id=uuid.uuid4(),
                incident_id=second.incident_id,
                sdlc_work_item_id=second.id,
                workflow_id="oversight-watch-second",
                status="watching",
                started_at=now,
                watch_until=now + timedelta(days=7),
                check_every_seconds=86_400,
            )
        )
    headers = await auth_headers(db_client, "CodeOwner")
    rows = (await db_client.get("/api/v1/incidents?state=watching", headers=headers)).json()["data"]
    assert [r["id"] for r in rows] == [fix.incident_id]
    assert rows[0]["watch_status"] == "watching"
