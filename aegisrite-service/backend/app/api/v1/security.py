"""Security (story S-01): the findings of Aegis's own checks, what each check covers per
environment, and what people decided. Anyone signed in reads; who decides is
app.security.decisions.may_decide (every role, until RBAC permissions)."""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.core.errors import AppError
from app.models.product import Environment, Product
from app.models.security import SecurityCheck, SecurityFinding, SecurityFindingEvent
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.security import (
    ActivityRead,
    CheckRead,
    DecisionIn,
    FindingEventRead,
    FindingRead,
)
from app.security.decisions import DecisionError, decide
from app.security.detections import DETECTIONS

router = APIRouter(prefix="/security", tags=["security"])

Session = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]
KEY = r"^[A-Z][A-Z0-9_]{0,31}$"
# Open first, the most severe first, then the latest.
SEVERITY_ORDER = case(
    {"critical": 0, "high": 1, "medium": 2, "low": 3}, value=SecurityFinding.severity, else_=4
)


async def _events(session: AsyncSession, finding_id: uuid.UUID) -> list[FindingEventRead]:
    rows = await session.execute(
        select(SecurityFindingEvent)
        .where(SecurityFindingEvent.finding_id == finding_id)
        .order_by(SecurityFindingEvent.seq)
    )
    return [FindingEventRead.model_validate(e) for e in rows.scalars()]


@router.get("/findings", response_model=APIResponse[list[FindingRead]])
async def list_findings(
    session: Session,
    _: SignedIn,
    product: Annotated[str | None, Query(pattern=KEY)] = None,
    environment: Annotated[str | None, Query(pattern=KEY)] = None,
    state: Literal["open", "closed", "all"] = "open",
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> APIResponse[list[FindingRead]]:
    stmt = select(SecurityFinding)
    if product:
        stmt = stmt.where(SecurityFinding.product == product)
    if environment:
        stmt = stmt.where(SecurityFinding.environment == environment)
    if state != "all":
        stmt = stmt.where(SecurityFinding.status == state)
    rows = await session.execute(
        stmt.order_by(
            (SecurityFinding.status != "open"), SEVERITY_ORDER, SecurityFinding.last_seen.desc()
        ).limit(limit)
    )
    return APIResponse(success=True, data=[FindingRead.model_validate(f) for f in rows.scalars()])


@router.get("/findings/{finding_id}", response_model=APIResponse[FindingRead])
async def get_finding(
    finding_id: Annotated[uuid.UUID, Path()], session: Session, _: SignedIn
) -> APIResponse[FindingRead]:
    finding = await session.get(SecurityFinding, finding_id)
    if finding is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="FINDING_NOT_FOUND",
            message="There is no such finding",
        )
    read = FindingRead.model_validate(finding)
    read.events = await _events(session, finding.id)
    return APIResponse(success=True, data=read)


@router.post("/findings/{finding_id}:decide", response_model=APIResponse[FindingRead])
async def decide_finding(
    finding_id: Annotated[uuid.UUID, Path()], body: DecisionIn, session: Session, user: SignedIn
) -> APIResponse[FindingRead]:
    """Assign, note, escalate (one severity up), close or reopen a finding. Audited."""
    try:
        finding = await decide(session, finding_id, body.action, body.text, user)
    except DecisionError as exc:
        raise AppError(status_code=exc.status, code=exc.code, message=str(exc)) from exc
    await session.commit()
    read = FindingRead.model_validate(finding)
    read.events = await _events(session, finding.id)
    return APIResponse(success=True, data=read)


@router.get("/coverage", response_model=APIResponse[list[CheckRead]])
async def coverage(
    session: Session, _: SignedIn, product: Annotated[str, Query(pattern=KEY)]
) -> APIResponse[list[CheckRead]]:
    """Each check in each of the product's environments: what it read and when; `pending`
    where it hasn't run yet."""
    environments = list(
        (
            await session.execute(
                select(Environment.key)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == product)
                .order_by(Environment.display_order)
            )
        ).scalars()
    )
    rows = {
        (c.environment, c.detection): c
        for c in (
            await session.execute(select(SecurityCheck).where(SecurityCheck.product == product))
        ).scalars()
    }
    data: list[CheckRead] = []
    for env in environments:
        for detection, (name, description) in DETECTIONS.items():
            row = rows.get((env, detection))
            data.append(
                CheckRead(
                    environment=env,
                    detection=detection,
                    name=name,
                    description=description,
                    state=row.state if row else "pending",
                    detail=row.detail if row else "Not run here yet",
                    checked_at=row.checked_at if row else None,
                )
            )
    return APIResponse(success=True, data=data)


@router.get("/activity", response_model=APIResponse[list[ActivityRead]])
async def activity(
    session: Session,
    _: SignedIn,
    product: Annotated[str, Query(pattern=KEY)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> APIResponse[list[ActivityRead]]:
    """What happened to the product's findings, newest first."""
    rows = await session.execute(
        select(SecurityFindingEvent, SecurityFinding)
        .join(SecurityFinding, SecurityFinding.id == SecurityFindingEvent.finding_id)
        .where(SecurityFinding.product == product)
        .order_by(SecurityFindingEvent.at.desc(), SecurityFindingEvent.seq.desc())
        .limit(limit)
    )
    return APIResponse(
        success=True,
        data=[
            ActivityRead(
                finding_id=f.id,
                environment=f.environment,
                title=f.title,
                severity=f.severity,
                kind=e.kind,
                actor=e.actor,
                text=e.text,
                at=e.at,
            )
            for e, f in rows.tuples()
        ],
    )
