"""The candidates consumer (story 08): `candidates.<product>` -> DetectionWorkflow.

For each candidate it records the candidate (once, with a CANDIDATE_RAISED block carrying the
ids of its evidence signals: decision G14, signals themselves aren't audited), then starts or
signals the Detection workflow for its group. Runs in the worker, on the same at-least-once
consumer as detections: a redelivered candidate is recorded once and decided once.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from app.core.config import settings
from app.core.core_client import get_core_client
from app.core.database import async_session_factory
from app.detection.types import CandidateRef, DetectionInput
from app.detection.workflow import DetectionWorkflow
from app.models.detection import DetectionCandidate
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.signals import Candidate
from app.services.event_bus import PoisonMessageError
from app.workflows import lifecycle

CONSUMER_ACTOR = AuditActor.system("candidates-consumer")
DetectionStarter = Callable[[str, str, CandidateRef, DetectionInput], Awaitable[None]]


async def start_detection_workflow(
    workflow_id: str, task_queue: str, ref: CandidateRef, start: DetectionInput
) -> None:
    client = await get_core_client()
    await client.start_workflow(
        DetectionWorkflow.run,
        start,
        id=workflow_id,
        task_queue=task_queue,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="candidate",
        start_signal_args=[ref],
    )


async def record_candidate(
    session_factory: async_sessionmaker[AsyncSession], candidate: Candidate, workflow_id: str
) -> bool:
    """Write the candidate and its CANDIDATE_RAISED block once. True if it was new."""
    async with session_factory() as session:
        inserted = (
            await session.execute(
                insert(DetectionCandidate)
                .values(
                    id=candidate.id,
                    product=candidate.product,
                    environment=candidate.environment,
                    kind=candidate.kind,
                    rule_code=candidate.rule_code,
                    match=candidate.match,
                    component=candidate.component,
                    entity=candidate.entity,
                    group_key=candidate.group_key,
                    first_seen=candidate.first_seen,
                    last_seen=candidate.last_seen,
                    persisted_minutes=candidate.persisted_minutes,
                    body=candidate.model_dump(mode="json"),
                    status="pending",
                    workflow_id=workflow_id,
                    raised_at=candidate.raised_at,
                    received_at=datetime.now(UTC),
                )
                .on_conflict_do_nothing(index_elements=["id"])
                .returning(DetectionCandidate.id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            return False
        await AuditRepository(session).append_block(
            "CANDIDATE_RAISED",
            {
                "candidate_id": candidate.id,
                "product": candidate.product,
                "environment": candidate.environment,
                "kind": candidate.kind,
                "rule_id": candidate.rule_code,
                "match": candidate.match,
                "component": candidate.component,
                "entity": candidate.entity,
                "persisted_minutes": candidate.persisted_minutes,
                # The signals behind it, by id (G14): enough to find them on signals.norm.
                "signal_ids": [line.signal_id for line in candidate.evidence],
            },
            actor=CONSUMER_ACTOR,
            target_type="candidate",
            target_id=candidate.id,
        )
        await session.commit()
        return True


async def handle_candidate_message(
    raw: bytes | None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    starter: DetectionStarter | None = None,
) -> None:
    try:
        candidate = Candidate.model_validate_json(raw or b"")
    except ValidationError as exc:
        raise PoisonMessageError(f"not a candidate: {exc.errors()[0]['msg']}") from exc
    workflow_id = lifecycle.detection_workflow_id(
        candidate.product, candidate.environment, candidate.group_key
    )
    await record_candidate(session_factory or async_session_factory, candidate, workflow_id)
    await (starter or start_detection_workflow)(
        workflow_id,
        lifecycle.detection_task_queue(candidate.product),
        CandidateRef(candidate.id, candidate.product, candidate.environment, candidate.group_key),
        DetectionInput(
            product=candidate.product,
            idle_seconds=settings.anomaly_group_minutes * 60,
            agent_timeout_seconds=settings.detection_agent_timeout_seconds,
        ),
    )


async def candidate_status(
    session_factory: async_sessionmaker[AsyncSession], candidate_id: str
) -> str | None:
    async with session_factory() as session:
        return (
            await session.execute(
                select(DetectionCandidate.status).where(DetectionCandidate.id == candidate_id)
            )
        ).scalar_one_or_none()
