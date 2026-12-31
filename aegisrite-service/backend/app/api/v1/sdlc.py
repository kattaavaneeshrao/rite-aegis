"""The endpoints the SDLC service calls on Aegis (contracts/sdlc-service.v1.yaml).

Not for the console: no sign-in session is read here. Each call carries a token signed by the
service (`app.sdlc.auth`), checked before the handler runs. These routes take no body parameter:
FastAPI would read the whole body before the size limit applies, so the handler takes the verified
bytes from the call and validates them itself.

- `POST /internal/llm/{agent}/complete`: one model call for one of the service's four agents.
- `GET /sdlc/work-context/{incident_id}`: what the planner reads about an incident.
- `GET /sdlc/approvals/{approval_id}`: does the audit ledger record this approval, and by whom?
  The service asks before it accepts a work item.
- `POST /sdlc/knowledge-base/search`: past fixes and runbook passages for the Pre QA and Planner
  agents; 503 `KB_UNAVAILABLE` when the knowledge base cannot answer.
- `POST /sdlc/events`: an event of a work item, delivered at least once and in order; answered
  204. A retried event reuses its `event_id` as the token's `jti`, so this one route uses
  `SdlcEventRequest`, which does not consume the `jti`; the receiver dedupes on `event_id`.
"""

import hashlib
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import model_gateways
from app.api.deps import get_db
from app.core.config import settings
from app.core.database import async_session_factory
from app.core.errors import HTTP_422, APIResponse, AppError, ErrorDetail
from app.core.redis import get_redis
from app.models.audit import AuditBlock
from app.models.sdlc import SdlcWorkItem
from app.sdlc.auth import SdlcEventRequest, SdlcRequest
from app.sdlc.context_service import WorkContextService
from app.sdlc.events import EventService, SignalUnavailableError
from app.sdlc.kb_search import (
    KbSearchData,
    KbSearchRequest,
    KnowledgeBaseUnavailableError,
    SdlcKnowledgeSearch,
)
from app.sdlc.limits import AgentRateLimiter
from app.sdlc.llm_service import GatewayResolver, RetryAfterError, SdlcLlmService
from app.sdlc.repository import APPROVED_LEDGER_EVENT, SdlcRepository
from app.sdlc.schemas import (
    ApprovalConfirmation,
    ApprovalRepository,
    LlmCompleteData,
    SdlcEventIn,
    WorkContext,
)
from app.services.audit_service import verify_chain_integrity
from app.services.retention import latest_checkpoint

router = APIRouter(tags=["sdlc"])

Session = Annotated[AsyncSession, Depends(get_db)]


def get_sdlc_gateways() -> GatewayResolver:
    """The gateway of the model linked to an agent; tests replace it."""
    return model_gateways()


def get_agent_rate_limiter() -> AgentRateLimiter:
    """Calls per agent per minute, counted in Redis; tests replace it."""
    return AgentRateLimiter(get_redis(), settings.sdlc_llm_calls_per_minute)


def get_llm_service(
    session: Session,
    gateways: Annotated[GatewayResolver, Depends(get_sdlc_gateways)],
    limiter: Annotated[AgentRateLimiter, Depends(get_agent_rate_limiter)],
) -> SdlcLlmService:
    return SdlcLlmService(session=session, gateways=gateways, limiter=limiter)


@router.post(
    "/internal/llm/{agent}/complete",
    response_model=APIResponse[LlmCompleteData],
    responses={429: {"description": "rate_limited; Retry-After says when"}},
)
async def complete(
    agent: str,
    call: SdlcRequest,
    service: Annotated[SdlcLlmService, Depends(get_llm_service)],
) -> APIResponse[LlmCompleteData] | JSONResponse:
    """One model call for one of the SDLC service's four agents. The body is the contract's
    `LlmCompleteRequest`."""
    try:
        return APIResponse(success=True, data=await service.complete(agent, call))
    except RetryAfterError as exc:
        payload = APIResponse[None](
            success=False, error=ErrorDetail(code=exc.code, message=exc.message)
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(),
            headers={"Retry-After": str(exc.retry_after)},
        )


@router.get("/sdlc/work-context/{incident_id}", response_model=APIResponse[WorkContext])
async def work_context(
    incident_id: str, _call: SdlcRequest, session: Session
) -> APIResponse[WorkContext]:
    """What the SDLC service reads about an incident before planning (read-only)."""
    return APIResponse(
        success=True, data=await WorkContextService(SdlcRepository(session)).get(incident_id)
    )


def get_event_service() -> EventService:
    """Applies the service's events; tests replace it."""
    return EventService(async_session_factory)


EventServiceDep = Annotated[EventService, Depends(get_event_service)]


async def _recorded_in_ledger(session: AsyncSession, item: SdlcWorkItem) -> bool:
    """Whether the ledger holds the block that recorded the approval and its hash chain verifies
    from the start (or the last retention checkpoint) up to that block. A block that exists but
    sits on a broken chain is not a record: story S6 says the answer is not a copy of the row's
    own flag."""
    block = await session.scalar(
        select(AuditBlock)
        .where(
            AuditBlock.event_type == APPROVED_LEDGER_EVENT,
            AuditBlock.target_type == "incident",
            AuditBlock.target_id == str(item.incident_id),
            AuditBlock.payload["approval_id"].as_string() == str(item.approval_id),
        )
        .limit(1)
    )
    if block is None:
        return False
    chain = list(
        await session.scalars(
            select(AuditBlock)
            .where(AuditBlock.sequence_number <= block.sequence_number)
            .order_by(AuditBlock.sequence_number)
        )
    )
    checkpoint = await latest_checkpoint(session)
    anchor = (checkpoint.sequence_number, checkpoint.block_hash) if checkpoint else None
    return verify_chain_integrity(chain, anchor=anchor).valid


@router.get("/sdlc/approvals/{approval_id}", response_model=APIResponse[ApprovalConfirmation])
async def get_approval(
    approval_id: str, _call: SdlcRequest, session: Session
) -> APIResponse[ApprovalConfirmation]:
    """The approval as Aegis recorded it. 404 `approval_not_found` for an id that is no code
    fix's approval; `recorded_in_ledger` is true only when the audit ledger holds the block that
    recorded it."""
    repo = SdlcRepository(session)
    try:
        item = await repo.by_approval_id(uuid.UUID(approval_id))
    except ValueError:
        item = None
    if item is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="approval_not_found",
            message="No code fix has this approval id",
        )
    # What was approved is the exact request stored at approval, never the live incident.
    request = item.request
    repository = request.get("repository") or {}
    return APIResponse(
        success=True,
        data=ApprovalConfirmation(
            repository=ApprovalRepository(
                host=str(repository.get("host", "")),
                owner=str(repository.get("owner", "")),
                name=str(repository.get("name", "")),
            ),
            base_branch=str(request.get("base_branch", "")),
            plan_id=str(request.get("plan_id", "")),
            diagnosis_id=str(request.get("diagnosis_id", "")),
            environment=str(request.get("environment", "")),
            acceptance_check_sha256=hashlib.sha256(
                str(request.get("acceptance_check", "")).encode()
            ).hexdigest(),
            approval_id=str(item.approval_id),
            incident_id=str(item.incident_id),
            approver=item.approver,
            requester=item.requester,
            recorded_in_ledger=await _recorded_in_ledger(session, item),
        ),
    )


@router.post("/sdlc/events", status_code=status.HTTP_204_NO_CONTENT, response_class=Response)
async def receive_event(call: SdlcEventRequest, service: EventServiceDep) -> Response:
    """Take one event. A repeat (same `event_id`) and a late copy are acknowledged and change
    nothing. 503 `CORE_UNAVAILABLE` when the incident's workflow could not be told: the service
    delivers the event again."""
    try:
        event = SdlcEventIn.model_validate_json(call.body)
    except ValidationError as exc:
        raise AppError(
            status_code=HTTP_422,
            code="invalid_request",
            message="The event does not match the contract",
            details={"errors": [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]},
        ) from exc
    try:
        await service.receive(event)
    except SignalUnavailableError as exc:
        raise AppError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="CORE_UNAVAILABLE",
            message="The incident's workflow could not be reached; deliver the event again",
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def get_sdlc_kb() -> SdlcKnowledgeSearch:
    """The knowledge-base search the SDLC agents use; tests replace it."""
    return SdlcKnowledgeSearch(async_session_factory)


@router.post("/sdlc/knowledge-base/search", response_model=APIResponse[KbSearchData])
async def knowledge_base_search(
    call: SdlcRequest, kb: Annotated[SdlcKnowledgeSearch, Depends(get_sdlc_kb)]
) -> APIResponse[KbSearchData]:
    """Search Aegis's knowledge base for an app and error. The body is validated here from the
    verified bytes, as for events."""
    try:
        request = KbSearchRequest.model_validate_json(call.body)
    except ValidationError as exc:
        raise AppError(
            status_code=HTTP_422,
            code="invalid_request",
            message="The search does not match the contract",
            details={"errors": [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]},
        ) from exc
    try:
        return APIResponse(success=True, data=await kb.search(request))
    except KnowledgeBaseUnavailableError as exc:
        raise AppError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="KB_UNAVAILABLE",
            message="The knowledge base could not be reached",
        ) from exc
