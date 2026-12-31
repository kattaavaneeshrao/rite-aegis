"""The knowledge-base backfill: past RESOLVED and CLOSED incidents written once, in batches, with a
dry run, audited, through the same push the 7-day watch and Confirm resolved use.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.kb_backfill import KbBackfillMarker
from app.models.solution import IncidentSolution
from app.schemas.audit import AuditActor
from app.services.kb_backfill import BackfillResult, backfill
from tests.fake_knowledge import FakeKnowledgeAdmin
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count, execute_sql, raise_incident

pytestmark = pytest.mark.usefixtures("seeded_catalog")

ACTOR = AuditActor.user("admin@aegis.test")


async def past_incident(
    factory: async_sessionmaker[AsyncSession],
    n: int,
    *,
    status: str = "RESOLVED",
    close_reason: str | None = "action_verified",
    with_diagnosis: bool = True,
) -> str:
    incident_id, _ = await raise_incident(
        factory, entity=f"TABLE_{n}", event_id=f"evt-bf-{n}-{uuid.uuid4().hex[:6]}"
    )
    first_seen = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=n)
    await execute_sql(
        factory,
        "UPDATE incidents SET status = :status, close_reason = :reason, first_seen_at = :seen,"
        " closed_at = :closed WHERE id = :id",
        status=status,
        reason=close_reason,
        seen=first_seen,
        closed=first_seen + timedelta(hours=2),
        id=uuid.UUID(incident_id),
    )
    if with_diagnosis:
        async with factory() as session:
            session.add(
                IncidentSolution(
                    id=uuid.uuid4(),
                    incident_id=uuid.UUID(incident_id),
                    version=1,
                    source="agent",
                    cause=f"The loader stalled on TABLE_{n}.",
                    steps=["Re-queue the extraction"],
                    risks=[],
                    confidence=0.8,
                    citations=[],
                    recommended_plan=[{"code": "A01"}],
                    validation=[],
                    thin_evidence=False,
                    rejected=False,
                    path="straight",
                    latency_ms=100,
                    created_at=first_seen,
                )
            )
            await session.commit()
    return incident_id


async def run(
    factory: async_sessionmaker[AsyncSession],
    kb: FakeKnowledgeAdmin,
    *,
    limit: int = 50,
    dry_run: bool = False,
) -> BackfillResult:
    async with factory() as session:
        return await backfill(
            session, kb, actor=ACTOR, reason="Backfill the past", limit=limit, dry_run=dry_run
        )


async def test_resolved_and_closed_incidents_are_written_once(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    await past_incident(session_factory, 1)
    await past_incident(session_factory, 2, status="CLOSED", close_reason="manual_fix")
    await past_incident(session_factory, 3, status="CLOSED", close_reason="dismissed")
    first = await run(session_factory, fake_kb)
    assert len(first.written) == 2 and first.remaining == 0
    assert len(fake_kb.fixes) == 2
    record = fake_kb.fixes[0]
    assert record["fix_id"].endswith(":backfill")
    assert "stalled on TABLE_1" in record["root_cause"]
    assert "Re-queue the extraction" in record["resolution"]
    assert record["resolution_type"] == "manual" and record["verification_outcome"] == "verified"
    assert record["time_to_fix_minutes"] == 120

    again = await run(session_factory, fake_kb)
    assert again.written == [] and len(fake_kb.fixes) == 2
    async with session_factory() as session:
        markers = (await session.scalars(select(KbBackfillMarker))).all()
    assert len(markers) == 2
    assert await audit_count(session_factory, "KB_BACKFILL_RUN") == 2


async def test_a_batch_is_limited_and_the_next_run_continues(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    for n in range(1, 5):
        await past_incident(session_factory, n)
    first = await run(session_factory, fake_kb, limit=3)
    assert len(first.written) == 3 and first.remaining == 1
    second = await run(session_factory, fake_kb, limit=3)
    assert len(second.written) == 1 and second.remaining == 0
    assert len({f["fix_id"] for f in fake_kb.fixes}) == 4


async def test_a_dry_run_sends_and_marks_nothing(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    await past_incident(session_factory, 1)
    dry = await run(session_factory, fake_kb, dry_run=True)
    assert len(dry.written) == 1 and dry.dry_run
    assert fake_kb.fixes == []
    async with session_factory() as session:
        assert (await session.scalars(select(KbBackfillMarker))).all() == []
    assert await audit_count(session_factory, "KB_BACKFILL_RUN") == 1
    real = await run(session_factory, fake_kb)
    assert len(real.written) == 1 and len(fake_kb.fixes) == 1


async def test_an_incident_with_nothing_to_write_is_marked_and_skipped(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    await past_incident(session_factory, 1, with_diagnosis=False)
    done = await run(session_factory, fake_kb)
    assert done.written == [] and len(done.skipped_no_detail) == 1
    assert fake_kb.fixes == []
    assert (await run(session_factory, fake_kb)).skipped_no_detail == []


async def test_a_watched_incident_the_watch_already_wrote_is_skipped(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    incident_id = await past_incident(session_factory, 1)
    await execute_sql(
        session_factory,
        "INSERT INTO fix_records (id, incident_id, incident_ref, product, environment, title,"
        " root_cause, resolution, resolution_type, verification_outcome, actions, evidence_summary,"
        " drafted_by, drafted_at, status, decided_by, decided_at, kb_pushed, kb_attempts,"
        " created_at, updated_at) SELECT gen_random_uuid(), id, incident_key, product, environment,"
        " title, 'c', 'r', 'manual', 'verified', '[]'::jsonb, '', 'verify', now(), 'approved',"
        " 'a@b.c', now(), true, 1, now(), now() FROM incidents WHERE id = :id",
        id=uuid.UUID(incident_id),
    )
    done = await run(session_factory, fake_kb)
    assert done.written == [] and done.already_in_kb == 1
    assert fake_kb.fixes == []


async def test_a_knowledge_base_that_is_down_stops_the_run_and_marks_nothing(
    session_factory: async_sessionmaker[AsyncSession], fake_kb: FakeKnowledgeAdmin
) -> None:
    await past_incident(session_factory, 1)
    await past_incident(session_factory, 2)
    fake_kb.down = True
    done = await run(session_factory, fake_kb)
    assert done.written == [] and len(done.failed) == 1 and done.error
    fake_kb.down = False
    after = await run(session_factory, fake_kb)
    assert len(after.written) == 2


async def test_the_admin_endpoint_runs_a_dry_run_then_the_batch(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    admin = await auth_headers(db_client, "Admin")
    await past_incident(session_factory, 1)
    dry = await db_client.post(
        "/api/v1/knowledge-base:backfill",
        json={"reason": "Check first", "dry_run": True},
        headers=admin,
    )
    assert dry.status_code == 200, dry.text
    assert len(dry.json()["data"]["written"]) == 1 and fake_kb.fixes == []
    real = await db_client.post(
        "/api/v1/knowledge-base:backfill", json={"reason": "Do it", "limit": 10}, headers=admin
    )
    assert real.json()["data"]["written"] == dry.json()["data"]["written"]
    assert len(fake_kb.fixes) == 1
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.post(
        "/api/v1/knowledge-base:backfill", json={"reason": "Not allowed"}, headers=operator
    )
    assert refused.status_code == 403
    missing = await db_client.post(
        "/api/v1/knowledge-base:backfill", json={"reason": "x"}, headers=admin
    )
    assert missing.status_code == 422
