"""Builders shared by the Verify tests (Aegis v2 B6)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.ai.gateway import LLMGateway
from app.ai.models import stand_in
from app.ai.providers import StubProvider
from app.models.action_run import ActionRun
from app.models.incident_event import IncidentEvent
from app.models.verification import FixRecord, IncidentVerification
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.verify.activities import VerifyActivities
from app.verify.types import (
    StartVerifyRequest,
    VerifyRequest,
    VerifyResult,
    VerifyStarted,
)
from app.workflows.types import Detection, RepeatRequest
from tests.fakes import run_activity
from tests.incident_helpers import detection, raise_incident


async def add_run(
    factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    *,
    attempt: int = 1,
    code: str = "A01",
    parameters: dict[str, Any] | None = None,
    status: str = "succeeded",
) -> str:
    """An action run of the incident, as the executor leaves one the product said worked."""
    async with factory() as session:
        incident_uuid = uuid.UUID(incident_id)
        now = datetime.now(UTC)
        run = ActionRun(
            id=uuid.uuid4(),
            incident_id=incident_uuid,
            attempt=attempt,
            step=0,
            action_code=code,
            product="RITESYNC",
            environment="LOCAL_STACK",
            entity="STG_O2C_ORDERS",
            parameters=parameters or {"table": "STG_O2C_ORDERS"},
            idempotency_key=f"action:{incident_id}:{attempt}",
            status=status,
            started_at=now,
            finished_at=now,
        )
        session.add(run)
        await session.commit()
        return str(run.id)


async def verifiable(factory: async_sessionmaker[AsyncSession], **changes: Any) -> tuple[str, str]:
    """An open incident and the action run whose success starts its verification."""
    incident_id, _ = await raise_incident(factory, **changes)
    return incident_id, await add_run(factory, incident_id)


def activities(
    factory: async_sessionmaker[AsyncSession], *answers: dict[str, Any]
) -> VerifyActivities:
    """Verify's activities on the stand-in model, which gives `answers` in turn."""
    return VerifyActivities(
        factory, llm=LLMGateway(stand_in().config, provider=StubProvider(replies=list(answers)))
    )


async def start(verify: VerifyActivities, incident_id: str, run_id: str) -> VerifyStarted:
    started: VerifyStarted = await run_activity(
        verify.start_verification,
        StartVerifyRequest(incident_id=incident_id, action_run_id=run_id),
    )
    return started


async def check(verify: VerifyActivities, incident_id: str, verification_id: str) -> VerifyResult:
    result: VerifyResult = await run_activity(
        verify.run_verification,
        VerifyRequest(incident_id=incident_id, verification_id=verification_id),
    )
    return result


async def repeat(
    factory: async_sessionmaker[AsyncSession], incident_id: str, **changes: Any
) -> Detection:
    """The rule fires again on the open incident: a repeat detection joins it."""
    again = detection(**changes)
    await run_activity(
        IncidentActivities(factory).record_repeat,
        RepeatRequest(incident_id=incident_id, detection=again),
    )
    return again


async def verifications(
    factory: async_sessionmaker[AsyncSession], incident_id: str
) -> list[IncidentVerification]:
    async with factory() as session:
        rows = await session.execute(
            select(IncidentVerification)
            .where(IncidentVerification.incident_id == uuid.UUID(incident_id))
            .order_by(IncidentVerification.attempt)
        )
        return list(rows.scalars())


async def fix_record(
    factory: async_sessionmaker[AsyncSession], incident_id: str
) -> FixRecord | None:
    async with factory() as session:
        found: FixRecord | None = await session.scalar(
            select(FixRecord).where(FixRecord.incident_id == uuid.UUID(incident_id))
        )
        return found


async def events(
    factory: async_sessionmaker[AsyncSession], incident_id: str, event_type: str
) -> list[IncidentEvent]:
    async with factory() as session:
        rows = await IncidentTimeline(session).list_for(uuid.UUID(incident_id))
        return [e for e in rows if e.type == event_type]


async def add_event(
    factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    event_type: str,
    data: dict[str, Any] | None = None,
    *,
    ago_seconds: int = 0,
) -> None:
    async with factory() as session:
        timeline = IncidentTimeline(session)
        await timeline.lock(uuid.UUID(incident_id))
        await timeline.append(
            uuid.UUID(incident_id),
            event_type,
            actor=AuditActor.system("test"),
            data=data or {},
            occurred_at=datetime.now(UTC) - timedelta(seconds=ago_seconds),
        )
        await session.commit()


def fix_answer(**changes: Any) -> dict[str, Any]:
    """A good answer to the fix record call."""
    found: dict[str, Any] = {
        "title": "Extraction delay on STG_O2C_ORDERS cleared by a restart",
        "root_cause": "The extraction hung on a stale lock; the evidence shows ORA-00054.",
        "resolution": "Restarted the extraction for STG_O2C_ORDERS; no repeat in the window.",
        "evidence_summary": "The lock error stopped and the box answers after the window.",
        "reasoning": "The explanation names the lock and the checks passed afterwards.",
    }
    return found | changes
