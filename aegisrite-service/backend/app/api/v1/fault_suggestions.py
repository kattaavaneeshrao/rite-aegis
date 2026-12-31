"""Suggested faults: known faults Aegis drafted from unknown faults that were fixed, for an Admin
to approve or reject before they become rules (Catalog, Suggested faults).

Everyone signed in reads them. An Admin, with a recent sign-in and a reason, approves or rejects
one. Approving does not add the rule: the console then opens the rule form with the drafted
values, the Admin saves it there (PUT /products/{product}/rules/{code}), and the console records
which rule it became (`:adopted`).
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, Reason
from app.services.fault_suggestions import FaultSuggestionService

router = APIRouter(
    prefix="/fault-suggestions",
    tags=["fault-suggestions"],
    dependencies=[Depends(get_current_user)],
)

Session = Annotated[AsyncSession, Depends(get_db)]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]


class FaultSuggestionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    incident_id: uuid.UUID
    incident_ref: str
    product: str
    environment: str
    # fix_record: an action fixed it and its fix record was approved; watch: a code fix's
    # 7-day watch closed with no recurrence.
    source: str
    code: str
    # The rule's values for the Catalog's rule form: name, component, signature, default_tier,
    # default_priority, action_plan, detection.
    draft: dict[str, Any]
    cause: str
    resolution: str
    sample_lines: list[str]
    drafted_at: datetime
    status: Literal["pending", "approved", "rejected", "adopted"]
    decided_by: str | None
    decided_at: datetime | None
    decision_reason: str | None
    rule_code: str | None
    adopted_at: datetime | None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class AdoptedIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_code: str = Field(pattern=r"^[Ff][0-9]{2,3}$")


@router.get("", response_model=APIResponse[list[FaultSuggestionRead]])
async def list_suggestions(
    session: Session,
    product: str | None = Query(default=None),
    status: Literal["pending", "approved", "rejected", "adopted"] | None = Query(default=None),
) -> APIResponse[list[FaultSuggestionRead]]:
    """Suggested faults, newest first; filter by application and status."""
    rows = await FaultSuggestionService(session).list(product=product, status_filter=status)
    return APIResponse(success=True, data=[FaultSuggestionRead.model_validate(r) for r in rows])


@router.post("/{suggestion_id}:approve", response_model=APIResponse[FaultSuggestionRead])
async def approve_suggestion(
    suggestion_id: uuid.UUID, body: DecisionIn, user: FreshAdmin, session: Session
) -> APIResponse[FaultSuggestionRead]:
    """Approve it with a reason; the rule form opens next with its values. 409 ALREADY_DECIDED
    when it is not pending."""
    row = await FaultSuggestionService(session).decide(
        suggestion_id, approve=True, reason=body.reason, user_email=user.email
    )
    return APIResponse(success=True, data=FaultSuggestionRead.model_validate(row))


@router.post("/{suggestion_id}:reject", response_model=APIResponse[FaultSuggestionRead])
async def reject_suggestion(
    suggestion_id: uuid.UUID, body: DecisionIn, user: FreshAdmin, session: Session
) -> APIResponse[FaultSuggestionRead]:
    """Reject it with a reason: it never becomes a rule. 409 ALREADY_DECIDED when it is not
    pending."""
    row = await FaultSuggestionService(session).decide(
        suggestion_id, approve=False, reason=body.reason, user_email=user.email
    )
    return APIResponse(success=True, data=FaultSuggestionRead.model_validate(row))


@router.post("/{suggestion_id}:adopted", response_model=APIResponse[FaultSuggestionRead])
async def mark_adopted(
    suggestion_id: uuid.UUID, body: AdoptedIn, user: FreshAdmin, session: Session
) -> APIResponse[FaultSuggestionRead]:
    """Record the rule an approved suggestion was saved as. 409 NOT_APPROVED before approval;
    422 RULE_NOT_FOUND when the application has no such rule yet."""
    row = await FaultSuggestionService(session).adopted(
        suggestion_id, rule_code=body.rule_code, user_email=user.email
    )
    return APIResponse(success=True, data=FaultSuggestionRead.model_validate(row))
