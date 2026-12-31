"""What the Teams and Email boxes were sent, for an Admin (app.notifications)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.models.notification import NotificationDelivery
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.notification import DeliveryRead

router = APIRouter(
    prefix="/notifications", tags=["notifications"], dependencies=[Depends(get_current_user)]
)

Session = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]


@router.get("/deliveries", response_model=APIResponse[list[DeliveryRead]])
async def list_deliveries(
    session: Session,
    _admin: Admin,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> APIResponse[list[DeliveryRead]]:
    """The latest messages to the Teams and Email boxes, newest first, with their status."""
    rows = await session.scalars(
        select(NotificationDelivery).order_by(NotificationDelivery.created_at.desc()).limit(limit)
    )
    return APIResponse(success=True, data=[DeliveryRead.model_validate(r) for r in rows])
