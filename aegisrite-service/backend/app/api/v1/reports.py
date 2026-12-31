"""Shift reports (story C-08, plan C7): the Assistant agent's handover per environment, on its
schedule or when an Admin or Operator asks. Reading is for anyone signed in."""

import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.config import settings
from app.core.core_client import SYSTEM_TASK_QUEUE
from app.core.errors import AppError
from app.models.narrative import ShiftReport
from app.narratives.types import ReportRequest
from app.repositories.audit_repo import AuditRepository
from app.repositories.product_repo import ProductRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse

router = APIRouter(prefix="/reports", tags=["reports"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
KEY = r"^[A-Z][A-Z0-9_]{0,31}$"

# (workflow id, request) -> started.
ReportStarter = Callable[[str, ReportRequest], Awaitable[None]]


async def _start_report(workflow_id: str, request: ReportRequest) -> None:
    from app.core.core_client import get_core_client
    from app.workflows.narratives import ShiftReportWorkflow

    client = await get_core_client()
    await client.start_workflow(
        ShiftReportWorkflow.run, request, id=workflow_id, task_queue=SYSTEM_TASK_QUEUE
    )


def get_report_starter() -> ReportStarter:
    """Starts a report on Core; tests replace it."""
    return _start_report


class ShiftReportRead(BaseModel):
    id: uuid.UUID
    product: str
    environment: str
    period_start: datetime
    period_end: datetime
    status: str  # written, unavailable, paused
    summary: str | None
    action_items: list[str]
    facts: dict[str, Any]
    model: str | None
    reason: str | None
    requested_by: str | None
    created_at: datetime


class GenerateIn(BaseModel):
    product: str
    environment: str


class GenerateStarted(BaseModel):
    workflow_id: str
    period_hours: int


@router.get("", response_model=APIResponse[list[ShiftReportRead]])
async def list_reports(
    session: Session,
    product: Annotated[str, Query(pattern=KEY)],
    environment: Annotated[str | None, Query(pattern=KEY)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> APIResponse[list[ShiftReportRead]]:
    """The newest reports first."""
    stmt = select(ShiftReport).where(ShiftReport.product == product)
    if environment:
        stmt = stmt.where(ShiftReport.environment == environment)
    rows = await session.execute(stmt.order_by(ShiftReport.created_at.desc()).limit(limit))
    return APIResponse(
        success=True,
        data=[ShiftReportRead.model_validate(r, from_attributes=True) for r in rows.scalars()],
    )


@router.post(":generate", response_model=APIResponse[GenerateStarted], status_code=202)
async def generate_report(
    body: GenerateIn,
    session: Session,
    user: Annotated[CurrentUser, Depends(require_any_role("Admin", "Operator"))],
    start: Annotated[ReportStarter, Depends(get_report_starter)],
) -> APIResponse[GenerateStarted]:
    """Write a report for the last SHIFT_REPORT_EVERY_HOURS now; it appears in the list when the
    Assistant agent has written it (or says why it couldn't)."""
    if await ProductRepository(session).get_environment(body.product, body.environment) is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"Aegis has no environment {body.environment} for {body.product}",
        )
    workflow_id = (
        f"shift-report-{body.product.lower()}-{body.environment.lower()}-{uuid.uuid4().hex[:8]}"
    )
    hours = settings.shift_report_every_hours
    await start(
        workflow_id,
        ReportRequest(
            product=body.product,
            environment=body.environment,
            period_hours=hours,
            requested_by=user.email,
        ),
    )
    await AuditRepository(session).append_block(
        "SHIFT_REPORT_REQUESTED",
        {"product": body.product, "environment": body.environment, "hours": hours},
        actor=AuditActor.user(user.email),
        target_type="environment",
        target_id=f"{body.product}/{body.environment}",
        reason="A shift report was asked for",
    )
    await session.commit()
    return APIResponse(
        success=True, data=GenerateStarted(workflow_id=workflow_id, period_hours=hours)
    )
