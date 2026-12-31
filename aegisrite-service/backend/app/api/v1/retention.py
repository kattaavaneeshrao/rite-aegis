"""How long Ask Aegis conversations and the audit ledger are kept, set by an Admin under
Governance (app.services.retention)."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.errors import HTTP_422, AppError
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, Reason
from app.services import retention

router = APIRouter(
    prefix="/retention", tags=["retention"], dependencies=[Depends(get_current_user)]
)

Session = Annotated[AsyncSession, Depends(get_db)]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]


class RetentionOption(BaseModel):
    days: int
    label: str


class RetentionRead(BaseModel):
    kind: str
    days: int
    label: str
    options: list[RetentionOption]
    updated_by: str
    updated_at: datetime
    last_run_at: datetime | None
    last_removed: dict[str, Any]


class RetentionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: int
    reason: Reason


OPTIONS = [RetentionOption(days=d, label=label) for d, label in retention.OPTIONS.items()]


async def _read(session: AsyncSession) -> list[RetentionRead]:
    rows = await retention.settings_of(session)
    return [
        RetentionRead(
            kind=kind,
            days=row.days,
            label=retention.OPTIONS.get(row.days, f"{row.days} days"),
            options=OPTIONS,
            updated_by=row.updated_by,
            updated_at=row.updated_at,
            last_run_at=row.last_run_at,
            last_removed=row.last_removed,
        )
        for kind in retention.KINDS
        if (row := rows.get(kind)) is not None
    ]


@router.get("", response_model=APIResponse[list[RetentionRead]])
async def read_retention(session: Session) -> APIResponse[list[RetentionRead]]:
    """How long each is kept, and what the last daily run removed."""
    return APIResponse(success=True, data=await _read(session))


@router.put("/{kind}", response_model=APIResponse[list[RetentionRead]])
async def set_retention(
    kind: Annotated[str, Path(pattern=r"^[a-z_]{1,32}$")],
    body: RetentionIn,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[list[RetentionRead]]:
    """Keep Ask Aegis conversations or the audit ledger for 1 week, 1 month, 3 months, 6 months
    or 1 year. The next daily run removes what is older. Audited."""
    try:
        await retention.set_days(
            session, kind, body.days, actor=user.email, reason=body.reason, now=datetime.now(UTC)
        )
    except retention.RetentionError as exc:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND
            if exc.code == "RETENTION_NOT_FOUND"
            else HTTP_422,
            code=exc.code,
            message=str(exc),
        ) from exc
    await session.commit()
    return APIResponse(success=True, data=await _read(session))
