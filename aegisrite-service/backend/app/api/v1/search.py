"""Global search for the console's Ctrl+K bar."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.search import SearchHit
from app.services import search as search_service

router = APIRouter(prefix="/search", tags=["search"])

Session = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]


@router.get("", response_model=APIResponse[list[SearchHit]])
async def search(
    session: Session,
    user: SignedIn,
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=20),
) -> APIResponse[list[SearchHit]]:
    """Incidents, pull requests, applications, environments, map components and (Admins only)
    people matching `q`, best first; only what the signed-in person may see."""
    return APIResponse(success=True, data=await search_service.search(session, user, q, limit))
