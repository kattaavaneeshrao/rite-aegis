"""Work item endpoints. HTTP only: the logic lives in `intake.service`."""

from __future__ import annotations

import re
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.api.auth import authenticated_client
from aegis_sdlc.api.deps import get_app_settings, get_code_hosts, get_dispatcher
from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.database import get_session
from aegis_sdlc.core.domain import StepKind, WorkItemStatus
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.models.tables import Client, Question, WorkItem
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.repositories import screenshots as screenshots_repo
from aegis_sdlc.repositories import step_log as step_log_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.schemas.events import EventEnvelope
from aegis_sdlc.schemas.work_items import (
    AnswerRequest,
    CancelRequest,
    ChangesRequestedRequest,
    EnvironmentResolvedRequest,
    OpenQuestionResponse,
    QuestionResponse,
    RevertRequest,
    ScreenshotResponse,
    StepResponse,
    WorkItemRequest,
    WorkItemResponse,
)
from aegis_sdlc.services import client_actions
from aegis_sdlc.services import intake as service
from aegis_sdlc.services.client_actions import ActionResult
from aegis_sdlc.tasks.dispatch import TaskDispatcher

router = APIRouter(prefix="/v1", tags=["work-items"])

_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ClientDep = Annotated[Client, Depends(authenticated_client)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
DispatcherDep = Annotated[TaskDispatcher, Depends(get_dispatcher)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]
HostsDep = Annotated[CodeHosts, Depends(get_code_hosts)]


def _present(item: WorkItem, open_question: Question | None = None) -> WorkItemResponse:
    return WorkItemResponse(
        id=str(item.id),
        status=WorkItemStatus(item.status),
        round=item.round,
        incident_id=item.incident_id,
        approval_id=item.approval_id,
        repository=item.repo_full_name,
        base_branch=item.base_branch,
        reason=item.reason,
        reason_detail=item.reason_detail,
        reproducible=item.reproducible,
        pr_url=item.pr_url,
        pr_number=item.pr_number,
        branch_name=item.branch_name,
        next_status=WorkItemStatus(item.next_status) if item.next_status is not None else None,
        open_question=(
            OpenQuestionResponse(
                id=str(open_question.id), question=open_question.question, asked_at=open_question.asked_at
            )
            if open_question is not None
            else None
        ),
        findings=item.findings,
        summary=item.summary,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


def _not_found() -> AppError:
    # the same answer for "no such item" and "someone else's item"
    return AppError(status_code=404, code="not_found", message="Work item not found")


@router.post(
    "/work-items",
    response_model=APIResponse[WorkItemResponse],
    status_code=status.HTTP_202_ACCEPTED,
    responses={200: {"description": "The same request was already received"}},
)
async def create_work_item(
    payload: WorkItemRequest,
    response: Response,
    client: ClientDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> APIResponse[WorkItemResponse]:
    """Submit a work item. Replays with the same Idempotency-Key and body answer 200 with the stored item."""
    if idempotency_key is None or not _IDEMPOTENCY_KEY.fullmatch(idempotency_key):
        raise AppError(
            status_code=400,
            code="idempotency_key_required",
            message="Send an Idempotency-Key header of 1 to 128 characters from A-Z a-z 0-9 . _ : -",
        )
    result = await service.submit(
        session, client_id=client.id, idempotency_key=idempotency_key, request=payload
    )
    await session.commit()
    if result.created:
        dispatcher.enqueue_intake_check(result.item.id)
    else:
        response.status_code = status.HTTP_200_OK
    return APIResponse(success=True, data=_present(result.item))


@router.get("/work-items/{work_item_id}", response_model=APIResponse[WorkItemResponse])
async def get_work_item(
    work_item_id: uuid.UUID, client: ClientDep, session: SessionDep
) -> APIResponse[WorkItemResponse]:
    """Read one of the caller's work items."""
    item = await work_items_repo.get_for_client(session, client.id, work_item_id)
    if item is None:
        raise _not_found()
    return APIResponse(
        success=True, data=_present(item, await questions_repo.open_for_item(session, item.id))
    )


async def _respond(
    session: AsyncSession, dispatcher: TaskDispatcher, result: ActionResult
) -> APIResponse[WorkItemResponse]:
    await session.commit()
    result.effects.dispatch(dispatcher)
    open_question = await questions_repo.open_for_item(session, result.item.id)
    return APIResponse(success=True, data=_present(result.item, open_question))


@router.post(
    "/work-items/{work_item_id}/answers",
    response_model=APIResponse[WorkItemResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def answer_question(
    work_item_id: uuid.UUID,
    payload: AnswerRequest,
    client: ClientDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    settings: SettingsDep,
) -> APIResponse[WorkItemResponse]:
    """Answer the open question of an item in `NEEDS_INFO`; the stage that asked resumes."""
    result = await client_actions.answer_question(
        session,
        client_id=client.id,
        work_item_id=work_item_id,
        question_id=payload.question_id,
        answer=payload.answer,
        answered_by=payload.answered_by,
        settings=settings,
    )
    return await _respond(session, dispatcher, result)


@router.post(
    "/work-items/{work_item_id}/cancel",
    response_model=APIResponse[WorkItemResponse],
    status_code=status.HTTP_202_ACCEPTED,
    responses={200: {"description": "The item was already cancelled"}},
)
async def cancel_work_item(
    work_item_id: uuid.UUID,
    payload: CancelRequest,
    response: Response,
    client: ClientDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    settings: SettingsDep,
) -> APIResponse[WorkItemResponse]:
    """Cancel an item that has not ended. Cancelling a cancelled item answers 200 with the item."""
    result = await client_actions.cancel(
        session,
        client_id=client.id,
        work_item_id=work_item_id,
        by=payload.by,
        reason=payload.reason,
        settings=settings,
    )
    if not result.applied:
        response.status_code = status.HTTP_200_OK
    return await _respond(session, dispatcher, result)


@router.post(
    "/work-items/{work_item_id}/changes-requested",
    response_model=APIResponse[WorkItemResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def request_changes(
    work_item_id: uuid.UUID,
    payload: ChangesRequestedRequest,
    client: ClientDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    settings: SettingsDep,
) -> APIResponse[WorkItemResponse]:
    """Send a `DONE` item back to coding with a reviewer's comments."""
    result = await client_actions.request_changes(
        session,
        client_id=client.id,
        work_item_id=work_item_id,
        by=payload.by,
        comments=payload.comments,
        settings=settings,
    )
    return await _respond(session, dispatcher, result)


@router.post(
    "/work-items/{work_item_id}/environment-resolved",
    response_model=APIResponse[WorkItemResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def confirm_environment_resolved(
    work_item_id: uuid.UUID,
    payload: EnvironmentResolvedRequest,
    client: ClientDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    settings: SettingsDep,
) -> APIResponse[WorkItemResponse]:
    """Confirm the environment of an item in `ENVIRONMENT_ISSUE` is fixed; the item is closed."""
    result = await client_actions.environment_resolved(
        session,
        client_id=client.id,
        work_item_id=work_item_id,
        by=payload.by,
        note=payload.note,
        settings=settings,
    )
    return await _respond(session, dispatcher, result)


@router.post(
    "/work-items/{work_item_id}/revert",
    response_model=APIResponse[WorkItemResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def revert_work_item(
    work_item_id: uuid.UUID,
    payload: RevertRequest,
    client: ClientDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    hosts: HostsDep,
) -> APIResponse[WorkItemResponse]:
    """Open a revert pull request for the merged fix of an item (a person merges it on the code host)."""
    result = await client_actions.revert_merge(
        session,
        client_id=client.id,
        work_item_id=work_item_id,
        by=payload.by,
        reason=payload.reason,
        hosts=hosts,
    )
    return await _respond(session, dispatcher, result)


@router.get("/work-items/{work_item_id}/screenshots", response_model=APIResponse[list[ScreenshotResponse]])
async def list_work_item_screenshots(
    work_item_id: uuid.UUID, client: ClientDep, session: SessionDep
) -> APIResponse[list[ScreenshotResponse]]:
    """List the pages the tester screenshotted from base and from the change, oldest first."""
    if await work_items_repo.get_for_client(session, client.id, work_item_id) is None:
        raise _not_found()
    rows = await screenshots_repo.list_for_work_item(session, work_item_id)
    return APIResponse(
        success=True,
        data=[
            ScreenshotResponse(
                id=row.id,
                side="base" if row.side == "base" else "work",
                ordinal=row.ordinal,
                page_path=row.page_path,
                page_status=row.page_status,
                title=row.title,
                error=row.error,
                sha256=row.sha256,
                has_image=row.sha256 is not None,
                created_at=row.created_at,
            )
            for row in rows
        ],
    )


@router.get(
    "/work-items/{work_item_id}/screenshots/{screenshot_id}",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
async def get_work_item_screenshot(
    work_item_id: uuid.UUID, screenshot_id: uuid.UUID, client: ClientDep, session: SessionDep
) -> Response:
    """The PNG of one screenshot. 404 when there is no such screenshot, or no image was taken for it."""
    if await work_items_repo.get_for_client(session, client.id, work_item_id) is None:
        raise _not_found()
    png = await screenshots_repo.png_of(session, work_item_id, screenshot_id)
    if png is None:
        raise AppError(status_code=404, code="not_found", message="Screenshot not found")
    return Response(content=png, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


@router.get("/work-items/{work_item_id}/steps", response_model=APIResponse[list[StepResponse]])
async def list_work_item_steps(
    work_item_id: uuid.UUID,
    client: ClientDep,
    session: SessionDep,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> APIResponse[list[StepResponse]]:
    """List the item's step-log entries, oldest first, after a step id."""
    if await work_items_repo.get_for_client(session, client.id, work_item_id) is None:
        raise _not_found()
    rows = await step_log_repo.list_for_work_item(session, work_item_id, after=after, limit=limit)
    return APIResponse(
        success=True,
        data=[
            StepResponse(
                id=row.id,
                stage=row.stage,
                round=row.round,
                kind=StepKind(row.kind),
                input=row.input,
                rationale=row.rationale,
                decision=row.decision,
                output=row.output,
                at=row.at,
            )
            for row in rows
        ],
    )


@router.get("/work-items/{work_item_id}/questions", response_model=APIResponse[list[QuestionResponse]])
async def list_work_item_questions(
    work_item_id: uuid.UUID, client: ClientDep, session: SessionDep
) -> APIResponse[list[QuestionResponse]]:
    """List every question asked for the item, with its answer once given."""
    if await work_items_repo.get_for_client(session, client.id, work_item_id) is None:
        raise _not_found()
    rows = await questions_repo.list_for_item(session, work_item_id)
    return APIResponse(
        success=True,
        data=[
            QuestionResponse(
                id=str(row.id),
                stage=row.stage,
                round=row.round,
                question=row.question,
                asked_at=row.asked_at,
                answered_at=row.answered_at,
                answer=row.answer,
                answered_by=row.answered_by,
            )
            for row in rows
        ],
    )


@router.get("/work-items/{work_item_id}/events", response_model=APIResponse[list[EventEnvelope]])
async def list_work_item_events(
    work_item_id: uuid.UUID, client: ClientDep, session: SessionDep
) -> APIResponse[list[EventEnvelope]]:
    """List one work item's events, oldest first."""
    if await work_items_repo.get_for_client(session, client.id, work_item_id) is None:
        raise _not_found()
    rows = await events_repo.list_for_work_item(session, client.id, work_item_id)
    return APIResponse(success=True, data=[EventEnvelope.model_validate(row.payload) for row in rows])


@router.get("/events", response_model=APIResponse[list[EventEnvelope]])
async def list_events(
    client: ClientDep,
    session: SessionDep,
    after: Annotated[str | None, Query(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> APIResponse[list[EventEnvelope]]:
    """Pull the caller's event stream, oldest first, starting after an event id."""
    rows = await events_repo.list_for_client(session, client.id, after=after, limit=limit)
    return APIResponse(success=True, data=[EventEnvelope.model_validate(row.payload) for row in rows])
