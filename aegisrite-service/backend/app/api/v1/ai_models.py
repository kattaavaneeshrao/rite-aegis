"""AI models, under Agents in the console (story M-05).

An Admin adds models (open-source servers such as vLLM, Ollama, TGI or LM Studio,
OpenAI-compatible, Azure OpenAI), each tested before it is saved, and links each agent that calls
a model to one (POST /agents/{key}:set-model). Changes need a recent sign-in and a reason, and
are written to the audit ledger. API keys are never returned.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import models as ai
from app.api.deps import fresh_http_hosts, get_current_user, get_db, require_any_role
from app.api.v1.maps import Box, Tester
from app.core.errors import HTTP_422, AppError
from app.integrations.secrets import SecretBox
from app.integrations.testers import ConnectionTester
from app.models.ai_model import AIModel
from app.schemas.ai_model import (
    AIModelRead,
    AIModelSaved,
    AIModelWrite,
    ApiKeyRead,
    FitForCodingIn,
    ModelKindRead,
    ReasonBody,
    TestRead,
)
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.usage import MonthlyUsageRead
from app.services.llm_usage import monthly_usage

router = APIRouter(
    prefix="/ai-models",
    tags=["ai models"],
    dependencies=[Depends(get_current_user), Depends(fresh_http_hosts)],
)

Session = Annotated[AsyncSession, Depends(get_db)]
Reader = Depends(require_any_role("Admin", "Operator", "OnCall", "SecOps"))
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]

STATUS = {
    "MODEL_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "AGENT_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "MODEL_INVALID": HTTP_422,
    "MODEL_KEY_NEEDS_REENTRY": HTTP_422,
    "MODEL_NAME_TAKEN": status.HTTP_409_CONFLICT,
    "MODEL_TEST_FAILED": status.HTTP_409_CONFLICT,
    "MODEL_IN_USE": status.HTTP_409_CONFLICT,
    "AGENT_HAS_NO_MODEL": HTTP_422,
    "MODEL_NOT_FIT_FOR_CODING": HTTP_422,
    "MODEL_USED_FOR_CODING": status.HTTP_409_CONFLICT,
}


def model_error(exc: ai.ModelError) -> AppError:
    return AppError(
        status_code=STATUS.get(exc.code, status.HTTP_409_CONFLICT),
        code=exc.code,
        message=str(exc),
        details=exc.details,
    )


def model_read(row: AIModel, used_by: list[str], warning: str | None = None) -> AIModelRead:
    kind = ai.KIND_BY_LABEL.get(row.kind)
    return AIModelRead(
        id=row.id,
        name=row.name,
        kind=row.kind,
        family=kind.family if kind else "unknown",
        base_url=row.base_url,
        model=row.model,
        api_key=ApiKeyRead(set=row.api_key_sealed is not None, hint=row.api_key_hint),
        timeout_seconds=row.timeout_seconds,
        answer_timeout_seconds=row.answer_timeout_seconds,
        max_input_chars=row.max_input_chars,
        outside_network=row.outside_network,
        structured_output=row.structured_output,
        fit_for_coding=row.fit_for_coding,
        last_test=row.last_test,
        used_by=used_by,
        warnings=[warning] if warning else [],
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


@router.get("/kinds", response_model=APIResponse[list[ModelKindRead]], dependencies=[Reader])
async def model_kinds() -> APIResponse[list[ModelKindRead]]:
    """The kinds of model server, open-source ones first, for the console's form."""
    return APIResponse(
        success=True,
        data=[
            ModelKindRead(
                label=k.label,
                family=k.family,
                url_placeholder=k.url_placeholder,
                model_placeholder=k.model_placeholder,
                structured_output=k.structured_output,
                hint=k.hint,
            )
            for k in ai.KIND_LIST
        ],
    )


@router.get("/usage/monthly", response_model=APIResponse[MonthlyUsageRead], dependencies=[Reader])
async def monthly_model_usage(session: Session) -> APIResponse[MonthlyUsageRead]:
    """This month's model calls and tokens per app."""
    return APIResponse(success=True, data=await monthly_usage(session))


@router.get("", response_model=APIResponse[list[AIModelRead]], dependencies=[Reader])
async def list_models(session: Session) -> APIResponse[list[AIModelRead]]:
    users = await ai.users_of(session)
    warning, concerned = await ai.independence(session)
    return APIResponse(
        success=True,
        data=[
            model_read(row, users.get(row.id, []), warning if row.id in concerned else None)
            for row in await ai.models(session)
        ],
    )


async def _save(
    session: AsyncSession,
    model_id: uuid.UUID | None,
    body: AIModelWrite,
    user: CurrentUser,
    tester: ConnectionTester,
    box: SecretBox,
) -> AIModelSaved:
    data = ai.ModelIn.model_validate(body.model_dump(include=set(ai.ModelIn.model_fields)))
    try:
        row, result = await ai.save_model(
            session,
            model_id,
            data,
            ai.KeyChange(value=body.api_key, clear=body.clear_api_key),
            actor=user.email,
            reason=body.reason,
            tester=tester,
            box=box,
        )
    except ai.ModelError as exc:
        raise model_error(exc) from exc
    await session.commit()
    users = await ai.users_of(session)
    warning, concerned = await ai.independence(session)
    return AIModelSaved(
        model=model_read(row, users.get(row.id, []), warning if row.id in concerned else None),
        test=TestRead(ok=result.ok, detail=result.detail, latency_ms=result.latency_ms),
        warnings=[warning] if warning else [],
    )


@router.post("", response_model=APIResponse[AIModelSaved], status_code=status.HTTP_201_CREATED)
async def add_model(
    body: AIModelWrite, session: Session, user: FreshAdmin, tester: Tester, box: Box
) -> APIResponse[AIModelSaved]:
    """Add a model. It is asked a fixed question first and saved only if it answers."""
    return APIResponse(success=True, data=await _save(session, None, body, user, tester, box))


@router.put("/{model_id}", response_model=APIResponse[AIModelSaved])
async def change_model(
    model_id: uuid.UUID,
    body: AIModelWrite,
    session: Session,
    user: FreshAdmin,
    tester: Tester,
    box: Box,
) -> APIResponse[AIModelSaved]:
    """Change a model. Tested with the new settings first; agents linked to it use the change
    within seconds."""
    return APIResponse(success=True, data=await _save(session, model_id, body, user, tester, box))


@router.post("/{model_id}:set-fit-for-coding", response_model=APIResponse[AIModelRead])
async def set_fit_for_coding(
    model_id: uuid.UUID, body: FitForCodingIn, session: Session, user: FreshAdmin
) -> APIResponse[AIModelRead]:
    """Mark a model fit (or no longer fit) for coding, so it can be linked to the SDLC Planner,
    QA and Coder. A model they use must stay fit. Audited; the model is not asked again."""
    try:
        row = await ai.set_fit_for_coding(
            session, model_id, body.fit_for_coding, actor=user.email, reason=body.reason
        )
    except ai.ModelError as exc:
        raise model_error(exc) from exc
    await session.commit()
    users = await ai.users_of(session)
    warning, concerned = await ai.independence(session)
    read = model_read(row, users.get(row.id, []), warning if row.id in concerned else None)
    return APIResponse(success=True, data=read)


@router.post("/{model_id}:test", response_model=APIResponse[TestRead])
async def test_saved_model(
    model_id: uuid.UUID, session: Session, _: Admin, tester: Tester, box: Box
) -> APIResponse[TestRead]:
    """Ask the saved model the fixed question now, without changing anything."""
    row = await session.get(AIModel, model_id)
    if row is None:
        raise model_error(ai.ModelError("MODEL_NOT_FOUND", "There is no such model"))
    data = ai.ModelIn(
        name=row.name,
        kind=row.kind,
        base_url=row.base_url,
        model=row.model,
        timeout_seconds=row.timeout_seconds,
        answer_timeout_seconds=row.answer_timeout_seconds,
        max_input_chars=row.max_input_chars,
    )
    key = box.open(row.api_key_sealed) if row.api_key_sealed else None
    result = await ai.test_model(tester, data, key)
    return APIResponse(
        success=True,
        data=TestRead(ok=result.ok, detail=result.detail, latency_ms=result.latency_ms),
    )


@router.post("/{model_id}:delete", response_model=APIResponse[list[AIModelRead]])
async def delete_model(
    model_id: uuid.UUID, body: ReasonBody, session: Session, user: FreshAdmin
) -> APIResponse[list[AIModelRead]]:
    """Delete a model no agent uses."""
    try:
        await ai.delete_model(session, model_id, actor=user.email, reason=body.reason)
    except ai.ModelError as exc:
        raise model_error(exc) from exc
    await session.commit()
    return await list_models(session)
