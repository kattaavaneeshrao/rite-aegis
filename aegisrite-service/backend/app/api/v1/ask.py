"""Ask Aegis (story C-09, plan C9): a person asks about one environment; the Assistant agent looks
things up read-only and answers, streamed as NDJSON (app.ask.turn). Any signed-in role may ask;
each conversation is its owner's alone.

- One turn per person at a time (a Redis lock), within ASK_TURN_SECONDS.
- Not while the Assistant agent is paused there, and with the model an Admin linked to it.
- What is stored is redacted; the audit ledger keeps each message's digest, not its text.

In `map_setup` mode (story C-11, Admins only) it helps set up the environment's System Map: its
tools read the map, and an answer may carry proposals, checked against the map. The Admin
applies one with POST /ask/{id}/messages/{seq}/proposals/{n}:apply, which changes the draft
only (starting one if needed); testing and saving stay the Admin's.

It runs in the API process, not Core: Core can't stream.
"""

import hashlib
import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from aegis_redaction import Redactor
from fastapi import APIRouter, Depends, Path, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, ValidationError
from redis.asyncio import Redis
from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.models import model_gateways
from app.api.deps import fresh_http_hosts, get_current_user, get_db, require_any_role
from app.api.v1.maps import draft_read
from app.ask.assistant import asker
from app.ask.map_tools import MapSetupTools, working_map
from app.ask.proposals import (
    MAX_PROPOSALS,
    Checked,
    ProposalError,
    apply_changes,
    check_proposals,
)
from app.ask.tools import AskTools
from app.ask.turn import MAP_SETUP, OPERATE, STUB_RESPONDERS, Tools, run_turn
from app.core.config import settings
from app.core.database import async_session_factory
from app.core.errors import AppError
from app.core.redis import get_redis
from app.detection.activities import agent_paused
from app.integrations import maps
from app.integrations.document import DocumentError, MapDocument
from app.knowledge import KnowledgeService
from app.models import ask as ask_models
from app.models.ask import AskConversation, AskMessage
from app.repositories.audit_repo import AuditRepository
from app.repositories.product_repo import ProductRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.system_map import DraftRead
from app.services.agent_runs import RunStep, record_agent_run

router = APIRouter(prefix="/ask", tags=["ask aegis"], dependencies=[Depends(fresh_http_hosts)])

Session = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
KEY = r"^[A-Z][A-Z0-9_]{0,31}$"
# Ask Aegis is the Assistant agent's (19 Oct): its model, its pauses.
ASSISTANT_AGENT = "assistant"
logger = logging.getLogger(__name__)
LOCK_PREFIX = "aegis:ask-turn:"


class AskLock:
    """One turn per person at a time, released when the turn ends or after the turn's time."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def acquire(self, owner: str, seconds: int) -> bool:
        return bool(await self._redis.set(f"{LOCK_PREFIX}{owner}", "1", nx=True, ex=seconds))

    async def release(self, owner: str) -> None:
        await self._redis.delete(f"{LOCK_PREFIX}{owner}")


def get_ask_lock() -> AskLock:
    return AskLock(get_redis())


async def get_ask_gateway() -> LLMGateway:
    """The model an Admin linked to the Assistant agent; tests replace it."""
    return await model_gateways().for_agent(ASSISTANT_AGENT, responders=STUB_RESPONDERS)


def get_ask_tools() -> AskTools:
    return AskTools(async_session_factory, KnowledgeService(async_session_factory))


def get_map_setup_tools() -> MapSetupTools:
    return MapSetupTools(async_session_factory)


def get_ask_sessions() -> async_sessionmaker[AsyncSession]:
    """The stream outlives the request's own session, so it opens its own."""
    return async_session_factory


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    product: str = Field(pattern=KEY)
    environment: str = Field(pattern=KEY)
    # Continue a conversation of yours; left out, a new one starts.
    conversation_id: uuid.UUID | None = None
    # map_setup: help an Admin set up the environment's System Map (story C-11).
    mode: Literal["operate", "map_setup"] = "operate"


class AskMessageRead(BaseModel):
    seq: int
    role: str
    text: str
    tools: list[dict[str, Any]]
    # map_setup answers: [{label, changes, summary, left_out?, applied_by?, applied_at?}]
    proposals: list[dict[str, Any]] = []
    created_at: datetime


class AskConversationRead(BaseModel):
    id: uuid.UUID
    product: str
    environment: str
    mode: str
    title: str
    created_at: datetime
    updated_at: datetime
    messages: list[AskMessageRead] = []


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


async def _owned(session: AsyncSession, conversation_id: uuid.UUID, owner: str) -> AskConversation:
    found = await session.get(AskConversation, conversation_id)
    if found is None or found.owner != owner:
        # Someone else's conversation is as unknown as one that doesn't exist.
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="CONVERSATION_NOT_FOUND",
            message="There is no such conversation of yours",
        )
    return found


async def _add(
    sessions: async_sessionmaker[AsyncSession],
    conversation_id: uuid.UUID,
    owner: str,
    role: str,
    text: str,
    tools: list[dict[str, Any]],
    proposals: list[dict[str, Any]] | None = None,
) -> None:
    now = datetime.now(UTC)
    async with sessions() as session:
        seq = (
            await session.scalar(
                select(func.coalesce(func.max(AskMessage.seq), 0)).where(
                    AskMessage.conversation_id == conversation_id
                )
            )
            or 0
        ) + 1
        session.add(
            AskMessage(
                id=uuid.uuid4(),
                conversation_id=conversation_id,
                seq=seq,
                role=role,
                text=text,
                tools=tools,
                proposals=proposals or [],
                created_at=now,
            )
        )
        conversation = await session.get(AskConversation, conversation_id)
        if conversation is not None:
            conversation.updated_at = now
        await AuditRepository(session).append_block(
            "ASK_MESSAGE",
            {
                "seq": seq,
                "role": role,
                "tools": [t["tool"] for t in tools],
                "text_digest": _digest(text),
                "proposals": len(proposals or []),
            },
            actor=(
                AuditActor.user(owner) if role == "person" else AuditActor.system("aegis-assistant")
            ),
            target_type="ask_conversation",
            target_id=str(conversation_id),
        )
        await session.commit()


@router.post("/stream", response_model=None)
async def ask_stream(
    body: AskIn,
    session: Session,
    user: SignedIn,
    lock: Annotated[AskLock, Depends(get_ask_lock)],
    llm: Annotated[LLMGateway, Depends(get_ask_gateway)],
    tools: Annotated[AskTools, Depends(get_ask_tools)],
    map_tools: Annotated[MapSetupTools, Depends(get_map_setup_tools)],
    sessions: Annotated[async_sessionmaker[AsyncSession], Depends(get_ask_sessions)],
) -> StreamingResponse:
    """Ask a question; the answer is streamed, one JSON event per line, starting with the
    conversation's id. In map_setup mode (Admins) an answer may carry proposals for the map's
    draft."""
    env = await ProductRepository(session).get_environment(body.product, body.environment)
    if env is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"Aegis has no environment {body.environment} for {body.product}",
        )
    setup = body.mode == ask_models.MAP_SETUP
    if setup and not user.has_role("Admin"):
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="ADMINS_ONLY",
            message="Only Admins set up a map, so only they ask for help with it",
        )
    if await agent_paused(session, ASSISTANT_AGENT, body.product, body.environment):
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="AGENT_PAUSED",
            message="The Assistant agent is paused here, so it can't answer",
        )
    redactor = Redactor()
    question = redactor.redact_text(body.question)
    now = datetime.now(UTC)
    if body.conversation_id is not None:
        conversation = await _owned(session, body.conversation_id, user.email)
        if (conversation.product, conversation.environment, conversation.mode) != (
            body.product,
            body.environment,
            body.mode,
        ):
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="CONVERSATION_ELSEWHERE",
                message="That conversation is about another environment or mode; start a new one",
            )
        earlier = await session.execute(
            select(AskMessage.role, AskMessage.text)
            .where(AskMessage.conversation_id == conversation.id)
            .order_by(AskMessage.seq)
        )
        history = [(str(role), str(text)) for role, text in earlier.tuples()]
    else:
        conversation = AskConversation(
            id=uuid.uuid4(),
            owner=user.email,
            product=body.product,
            environment=body.environment,
            title=question[:120],
            mode=body.mode,
            created_at=now,
            updated_at=now,
        )
        session.add(conversation)
        await session.commit()
        history = []
    if not await lock.acquire(user.email, settings.ask_turn_seconds + 5):
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="TURN_IN_PROGRESS",
            message="Your previous question is still being answered",
        )
    conversation_id = conversation.id
    environment_row = env

    async def check(raw: Any) -> Checked:
        """The model's proposals, made concrete against the map as it is now."""
        async with sessions() as reading:
            body_now, _ = await working_map(reading, environment_row)
        checked = check_proposals(raw, body_now)
        for proposal in checked.proposals:
            proposal["label"] = redactor.redact_text(proposal["label"])
            proposal["summary"] = [redactor.redact_text(line) for line in proposal["summary"]]
        return checked

    turn_tools: Tools = map_tools if setup else tools

    async def events() -> AsyncIterator[bytes]:
        try:
            yield _line({"type": "conversation", "id": str(conversation_id)})
            await _add(sessions, conversation_id, user.email, "person", question, [])
            used: list[dict[str, Any]] = []
            run_steps: list[RunStep] = []
            started_at, started = datetime.now(UTC), time.monotonic()
            called = started
            async for event in run_turn(
                llm,
                turn_tools,
                product=body.product,
                environment=body.environment,
                question=question,
                history=history,
                max_steps=settings.ask_max_tool_steps,
                seconds=settings.ask_turn_seconds,
                mode=MAP_SETUP if setup else OPERATE,
                check=check if setup else None,
                asker=asker(user.name, user.email, user.roles),
            ):
                if event["type"] == "tool":
                    used.append({"tool": event["tool"], "arguments": event["arguments"]})
                    called = time.monotonic()
                elif event["type"] == "result" and used:
                    used[-1]["summary"] = redactor.redact_text(event["summary"])
                    event = {**event, "summary": used[-1]["summary"]}
                    run_steps.append(
                        RunStep(
                            f"tool:{used[-1]['tool']}",
                            int((time.monotonic() - called) * 1000),
                            input=used[-1]["arguments"],
                            output=used[-1]["summary"],
                        )
                    )
                elif event["type"] in ("answer", "error"):
                    text = redactor.redact_text(event["text"])
                    event = {**event, "text": text}
                    if event.get("notes"):
                        event["notes"] = [redactor.redact_text(n) for n in event["notes"]]
                    await _add(
                        sessions,
                        conversation_id,
                        user.email,
                        "agent",
                        text,
                        used,
                        event.get("proposals"),
                    )
                    run_steps.append(
                        RunStep(
                            "write_answer",
                            int((time.monotonic() - called) * 1000),
                            output=text,
                        )
                    )
                    await _record_turn(
                        sessions,
                        body,
                        conversation_id,
                        run_steps,
                        started_at,
                        answered=event["type"] == "answer",
                    )
                yield _line(event)
        finally:
            await lock.release(user.email)

    return StreamingResponse(events(), media_type="application/x-ndjson")


async def _record_turn(
    sessions: async_sessionmaker[AsyncSession],
    body: AskIn,
    conversation_id: uuid.UUID,
    steps: list[RunStep],
    started_at: datetime,
    *,
    answered: bool,
) -> None:
    """The turn in the Assistant agent's run history (so the Agents page counts it). Best
    effort: a failure here never costs the person their answer."""
    try:
        async with sessions() as session:
            await record_agent_run(
                session,
                ASSISTANT_AGENT,
                capability="ask_turn",
                product=body.product,
                environment=body.environment,
                workflow_id=f"ask:{conversation_id}",
                trigger="ask",
                completed=answered,
                outcome="answered" if answered else "error",
                started_at=started_at,
                steps=steps,
            )
            await session.commit()
    except Exception:
        logger.exception("The Assistant agent's run was not recorded")


def _line(event: dict[str, Any]) -> bytes:
    return (json.dumps(event, default=str) + "\n").encode("utf-8")


def _not_applied(code: str, message: str, status_code: int = status.HTTP_409_CONFLICT) -> AppError:
    return AppError(status_code=status_code, code=code, message=message)


@router.post(
    "/{conversation_id}/messages/{seq}/proposals/{index}:apply",
    response_model=APIResponse[DraftRead],
)
async def apply_proposal(
    conversation_id: Annotated[uuid.UUID, Path()],
    seq: Annotated[int, Path(ge=1)],
    index: Annotated[int, Path(ge=0, le=MAX_PROPOSALS - 1)],
    session: Session,
    user: Admin,
) -> APIResponse[DraftRead]:
    """Apply one of Aegis's proposals to the environment's map draft (story C-11), starting a
    draft from the saved map when there is none. It changes the draft only: each new or changed
    connection still needs its Test connection, and saving stays the Admin's. Once each."""
    conversation = await _owned(session, conversation_id, user.email)
    if conversation.mode != ask_models.MAP_SETUP:
        raise _not_applied("NOT_MAP_SETUP", "Only a map setup conversation proposes changes")
    message = await session.scalar(
        select(AskMessage).where(
            AskMessage.conversation_id == conversation.id, AskMessage.seq == seq
        )
    )
    if message is None or message.role != "agent" or index >= len(message.proposals):
        raise _not_applied(
            "PROPOSAL_NOT_FOUND", "There is no such proposal", status.HTTP_404_NOT_FOUND
        )
    proposal = message.proposals[index]
    if proposal.get("applied_at"):
        raise _not_applied("PROPOSAL_APPLIED", "This proposal is already in the draft")
    env = await ProductRepository(session).get_environment(
        conversation.product, conversation.environment
    )
    if env is None:
        raise _not_applied(
            "ENVIRONMENT_NOT_FOUND", "The environment is gone", status.HTTP_404_NOT_FOUND
        )
    try:
        draft = await maps.draft_of(session, env.id) or await maps.start_draft(
            session, env, user.email
        )
        changed = apply_changes(draft.body, proposal["changes"])
        draft = await maps.write_draft(
            session, env, MapDocument.model_validate(changed), draft.revision, user.email
        )
    except ProposalError as exc:
        raise _not_applied("PROPOSAL_STALE", f"The map has changed since: {exc}") from exc
    except DocumentError as exc:
        raise _not_applied(
            "PROPOSAL_STALE", f"The map has changed since: {'; '.join(exc.problems)}"
        ) from exc
    except ValidationError as exc:
        raise _not_applied("PROPOSAL_STALE", "The map has changed since") from exc
    except maps.MapError as exc:
        raise _not_applied(exc.code, str(exc)) from exc
    applied = {**proposal, "applied_by": user.email, "applied_at": datetime.now(UTC).isoformat()}
    message.proposals = [applied if n == index else p for n, p in enumerate(message.proposals)]
    await AuditRepository(session).append_block(
        "ASK_PROPOSAL_APPLIED",
        {
            "product": conversation.product,
            "environment": conversation.environment,
            "seq": seq,
            "index": index,
            "label": proposal["label"],
            "changes": len(proposal["changes"]),
            "draft_revision": draft.revision,
        },
        actor=AuditActor.user(user.email),
        target_type="ask_conversation",
        target_id=str(conversation.id),
    )
    await session.commit()
    return APIResponse(
        success=True, data=await draft_read(session, conversation.product, env, draft)
    )


@router.get("", response_model=APIResponse[list[AskConversationRead]])
async def my_conversations(
    session: Session,
    user: SignedIn,
    product: Annotated[str | None, Query(pattern=KEY)] = None,
    mode: Literal["operate", "map_setup"] | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> APIResponse[list[AskConversationRead]]:
    """Your conversations, the latest first; the map editor asks for its map_setup ones. With
    `q`, those whose title or any message has it (as stored, masked)."""
    stmt = select(AskConversation).where(AskConversation.owner == user.email)
    if product:
        stmt = stmt.where(AskConversation.product == product)
    if mode:
        stmt = stmt.where(AskConversation.mode == mode)
    if q and q.strip():
        # The words as typed: %, _ and \ match themselves.
        typed = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{typed}%"
        stmt = stmt.where(
            AskConversation.title.ilike(like, escape="\\")
            | exists().where(
                AskMessage.conversation_id == AskConversation.id,
                AskMessage.text.ilike(like, escape="\\"),
            )
        )
    rows = await session.execute(stmt.order_by(AskConversation.updated_at.desc()).limit(limit))
    return APIResponse(
        success=True,
        data=[AskConversationRead.model_validate(c, from_attributes=True) for c in rows.scalars()],
    )


@router.get("/{conversation_id}", response_model=APIResponse[AskConversationRead])
async def conversation(
    conversation_id: Annotated[uuid.UUID, Path()], session: Session, user: SignedIn
) -> APIResponse[AskConversationRead]:
    """One of your conversations, with every message."""
    found = await _owned(session, conversation_id, user.email)
    messages = await session.execute(
        select(AskMessage).where(AskMessage.conversation_id == found.id).order_by(AskMessage.seq)
    )
    read = AskConversationRead.model_validate(found, from_attributes=True)
    read.messages = [
        AskMessageRead.model_validate(m, from_attributes=True) for m in messages.scalars()
    ]
    return APIResponse(success=True, data=read)


class RenameIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)


@router.patch("/{conversation_id}", response_model=APIResponse[AskConversationRead])
async def rename_conversation(
    conversation_id: Annotated[uuid.UUID, Path()],
    body: RenameIn,
    session: Session,
    user: SignedIn,
) -> APIResponse[AskConversationRead]:
    """Rename one of your conversations. Audited, without the title."""
    found = await _owned(session, conversation_id, user.email)
    found.title = Redactor().redact_text(body.title.strip())[:120] or found.title
    await AuditRepository(session).append_block(
        "ASK_CONVERSATION_RENAMED",
        {"title_digest": _digest(found.title)},
        actor=AuditActor.user(user.email),
        target_type="ask_conversation",
        target_id=str(found.id),
    )
    await session.commit()
    return APIResponse(
        success=True, data=AskConversationRead.model_validate(found, from_attributes=True)
    )


@router.delete("/{conversation_id}", response_model=APIResponse[dict[str, str]])
async def delete_conversation(
    conversation_id: Annotated[uuid.UUID, Path()], session: Session, user: SignedIn
) -> APIResponse[dict[str, str]]:
    """Delete one of your conversations and its messages. Audited, with how many messages went."""
    found = await _owned(session, conversation_id, user.email)
    count = await session.scalar(
        select(func.count()).select_from(AskMessage).where(AskMessage.conversation_id == found.id)
    )
    await session.delete(found)
    await AuditRepository(session).append_block(
        "ASK_CONVERSATION_DELETED",
        {"messages": int(count or 0), "mode": found.mode},
        actor=AuditActor.user(user.email),
        target_type="ask_conversation",
        target_id=str(found.id),
    )
    await session.commit()
    return APIResponse(success=True, data={"id": str(found.id)})
