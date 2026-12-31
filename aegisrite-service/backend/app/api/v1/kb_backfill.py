"""The knowledge-base backfill as an admin action: write the past resolved and closed incidents into
the knowledge base (app.services.kb_backfill). An Admin with a recent sign-in, and a reason;
audited. Run in batches: each call writes at most `limit` incidents and says how many remain.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db, require_any_role
from app.api.v1.knowledge_docs import get_knowledge_admin
from app.knowledge.admin import KnowledgeAdmin
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, Reason
from app.services.kb_backfill import DEFAULT_LIMIT, MAX_LIMIT, backfill

router = APIRouter(prefix="/knowledge-base", tags=["knowledge"])

Session = Annotated[AsyncSession, Depends(get_db)]
Kb = Annotated[KnowledgeAdmin, Depends(get_knowledge_admin)]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]


class BackfillIn(BaseModel):
    reason: Reason
    limit: int = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    dry_run: bool = False
    product: str | None = Field(default=None, max_length=64)


class BackfillRead(BaseModel):
    dry_run: bool
    limit: int
    written: list[str]  # incident keys written, or that would be on a dry run
    skipped_no_detail: list[str]
    already_in_kb: int
    failed: list[str]
    error: str | None
    remaining: int


@router.post(":backfill", response_model=APIResponse[BackfillRead])
async def backfill_knowledge_base(
    body: BackfillIn, session: Session, user: FreshAdmin, kb: Kb
) -> APIResponse[BackfillRead]:
    """Write up to `limit` past RESOLVED or CLOSED incidents (diagnosis, cause, fix or action, PR
    link) into the knowledge base, oldest first. An incident is written once; `dry_run` sends
    nothing. If the knowledge base cannot take a record the run stops and says why (`error`)."""
    done = await backfill(
        session,
        kb,
        actor=AuditActor.user(user.email),
        reason=body.reason,
        limit=body.limit,
        dry_run=body.dry_run,
        product=body.product,
    )
    return APIResponse(success=True, data=BackfillRead(**vars(done)))
