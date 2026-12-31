"""Aegis's own platform health, outside any application's environment. Admin only."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_any_role
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.platform import AegisDatabaseRead
from app.services.aegis_db_health import aegis_database_check

router = APIRouter(prefix="/platform", tags=["platform"])

Session = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]


@router.get("/database", response_model=APIResponse[AegisDatabaseRead])
async def aegis_database(session: Session, _: Admin) -> APIResponse[AegisDatabaseRead]:
    """How Aegis's own PostgreSQL is doing (answer kept 15 seconds)."""
    return APIResponse(success=True, data=await aegis_database_check(session))
