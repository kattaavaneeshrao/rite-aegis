"""The signed-in person's inbox: everything waiting on them."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.inbox import InboxRead
from app.services.inbox import InboxService

router = APIRouter(prefix="/me", tags=["inbox"])


@router.get("/inbox", response_model=APIResponse[InboxRead])
async def get_inbox(
    user: Annotated[CurrentUser, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db)],
) -> APIResponse[InboxRead]:
    """What waits on you: approvals you may decide and did not raise, the coding agent's questions,
    environment problems to confirm, pull requests to review, incidents that came back, and
    incidents assigned to you. Sorted by priority, then oldest first; with counts per kind."""
    return APIResponse(success=True, data=await InboxService(session).read(user))
