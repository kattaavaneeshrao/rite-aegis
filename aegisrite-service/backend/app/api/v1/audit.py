import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_audit_repo, get_current_user, get_db, require_any_role
from app.core.core_client import SYSTEM_TASK_QUEUE
from app.core.errors import AppError
from app.models.audit_review import AuditFinding, AuditReport, AuditReportItem
from app.oversight.types import AuditReviewRequest
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor, AuditBlockRead, AuditVerifyResponse
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, Reason
from app.services.audit_service import verify_chain_integrity
from app.services.retention import latest_checkpoint

# Read-only. Blocks are written only by services, inside the transaction that makes the
# change they record.
router = APIRouter(prefix="/audit", tags=["audit"], dependencies=[Depends(get_current_user)])


@router.get(
    "/blocks",
    response_model=APIResponse[list[AuditBlockRead]],
    status_code=status.HTTP_200_OK,
)
async def list_audit_blocks(
    audit_repo: Annotated[AuditRepository, Depends(get_audit_repo)],
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> APIResponse[list[AuditBlockRead]]:
    """List audit blocks from the cryptographic ledger in descending order."""
    blocks = await audit_repo.list_blocks(limit=limit, offset=offset)
    data = [AuditBlockRead.model_validate(b) for b in blocks]
    return APIResponse(success=True, data=data)


@router.get(
    "/verify",
    response_model=APIResponse[AuditVerifyResponse],
    status_code=status.HTTP_200_OK,
)
async def verify_audit_ledger(
    audit_repo: Annotated[AuditRepository, Depends(get_audit_repo)],
) -> APIResponse[AuditVerifyResponse]:
    """Cryptographically verify the SHA-256 hash continuity of the entire audit chain."""
    all_blocks = await audit_repo.get_all_ordered()
    checkpoint = await latest_checkpoint(audit_repo.session)
    anchor = (checkpoint.sequence_number, checkpoint.block_hash) if checkpoint else None
    verification = verify_chain_integrity(all_blocks, anchor=anchor)
    return APIResponse(success=True, data=verification)


# --- The Audit agent's interval reviews (Aegis v2 B7) -----------------------------------------

# (workflow id, request) -> True when started, False when a review is still running.
AuditReviewStarter = Callable[[str, AuditReviewRequest], Awaitable[bool]]


async def _start_review(workflow_id: str, request: AuditReviewRequest) -> bool:
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from app.core.core_client import get_core_client
    from app.workflows.audit_review import AuditReviewWorkflow

    client = await get_core_client()
    try:
        await client.start_workflow(
            AuditReviewWorkflow.run, request, id=workflow_id, task_queue=SYSTEM_TASK_QUEUE
        )
    except WorkflowAlreadyStartedError:
        return False
    return True


def get_audit_review_starter() -> AuditReviewStarter:
    """Starts an audit review on Core; tests replace it."""
    return _start_review


Session = Annotated[AsyncSession, Depends(get_db)]


class AuditReportRead(BaseModel):
    id: uuid.UUID
    period_start: datetime
    period_end: datetime
    created_at: datetime
    sample_size: int
    findings_count: int
    summary: str
    status: str  # complete or partial


class FindingRead(BaseModel):
    severity: str  # info, concern or serious
    title: str
    detail: str
    incident_ids: list[str]
    audit_block_ids: list[str]


class SampleRead(BaseModel):
    incident_id: uuid.UUID | None
    incident_ref: str | None
    outcome: str
    note: str


class OtherItemRead(BaseModel):
    kind: str  # dismissal or oversight_review
    ref: str | None
    outcome: str
    note: str


class AuditReportDetail(AuditReportRead):
    findings: list[FindingRead]
    sample: list[SampleRead]
    # Beyond the first console contract (additive): who asked, the model, why a partial report is
    # partial, what the run counted, and the other things it looked at (Detect's dismissals and
    # the Oversight reviews it weighed).
    trigger: str
    requested_by: str | None
    model: str | None
    reason: str | None
    stats: dict[str, object]
    other_items: list[OtherItemRead]


class RunIn(BaseModel):
    reason: Reason


class RunStarted(BaseModel):
    started: bool
    workflow_id: str


@router.get("/reports", response_model=APIResponse[list[AuditReportRead]])
async def list_reports(
    session: Session,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> APIResponse[list[AuditReportRead]]:
    """The interval reviews, newest first."""
    rows = await session.execute(
        select(AuditReport).order_by(AuditReport.created_at.desc()).limit(limit).offset(offset)
    )
    return APIResponse(
        success=True,
        data=[AuditReportRead.model_validate(r, from_attributes=True) for r in rows.scalars()],
    )


@router.get("/reports/{report_id}", response_model=APIResponse[AuditReportDetail])
async def get_report(report_id: uuid.UUID, session: Session) -> APIResponse[AuditReportDetail]:
    """One review: its findings, and the incidents it sampled."""
    report = await session.get(AuditReport, report_id)
    if report is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="REPORT_NOT_FOUND",
            message="There is no such audit report",
        )
    findings = (
        await session.scalars(
            select(AuditFinding)
            .where(AuditFinding.report_id == report.id)
            .order_by(AuditFinding.seq)
        )
    ).all()
    items = (
        await session.scalars(
            select(AuditReportItem)
            .where(AuditReportItem.report_id == report.id)
            .order_by(AuditReportItem.seq)
        )
    ).all()
    detail = AuditReportDetail(
        **AuditReportRead.model_validate(report, from_attributes=True).model_dump(),
        findings=[FindingRead.model_validate(f, from_attributes=True) for f in findings],
        sample=[
            SampleRead(
                incident_id=i.incident_id, incident_ref=i.ref, outcome=i.outcome, note=i.note
            )
            for i in items
            if i.kind == "incident"
        ],
        trigger=report.trigger,
        requested_by=report.requested_by,
        model=report.model,
        reason=report.reason,
        stats=report.stats,
        other_items=[
            OtherItemRead(kind=i.kind, ref=i.ref, outcome=i.outcome, note=i.note)
            for i in items
            if i.kind != "incident"
        ],
    )
    return APIResponse(success=True, data=detail)


@router.post(
    "/reports:run", response_model=APIResponse[RunStarted], status_code=status.HTTP_202_ACCEPTED
)
async def run_review(
    body: RunIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role("Admin"))],
    start: Annotated[AuditReviewStarter, Depends(get_audit_review_starter)],
) -> APIResponse[RunStarted]:
    """Run an interval review now: it appears in the list when the Audit agent has written it."""
    from app.workflows.audit_review import AUDIT_REVIEW_RUN_ID

    started = await start(
        AUDIT_REVIEW_RUN_ID, AuditReviewRequest(requested_by=user.email, reason=body.reason)
    )
    if not started:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_RUNNING",
            message="An audit review is already running; it will appear in the list when done",
        )
    await AuditRepository(session).append_block(
        "AUDIT_REVIEW_REQUESTED",
        {"workflow_id": AUDIT_REVIEW_RUN_ID},
        actor=AuditActor.user(user.email),
        target_type="audit_review",
        target_id=AUDIT_REVIEW_RUN_ID,
        reason=body.reason,
    )
    await session.commit()
    return APIResponse(success=True, data=RunStarted(started=True, workflow_id=AUDIT_REVIEW_RUN_ID))
