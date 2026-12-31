from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Annotated

from fastapi import Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory, get_db_session
from app.core.errors import AppError
from app.core.redis import get_redis
from app.knowledge import KnowledgeService
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.services import http_hosts
from app.services.auth_audit import ANONYMOUS, AuthAuditor
from app.services.sessions import (
    BACKGROUND_HEADER,
    CSRF_HEADER,
    SAFE_METHODS,
    SESSION_COOKIE,
    SessionStore,
    csrf_matches,
    is_fresh,
)
from app.services.throttle import CredentialThrottle, client_address
from app.solution.types import ChatTurnRequest


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Provide an asynchronous database session."""
    async for session in get_db_session():
        yield session


async def fresh_http_hosts(session: Annotated[AsyncSession, Depends(get_db)]) -> None:
    """Read again the hosts an Admin allows over plain http, if a few seconds old, before a
    request whose checks use them (maps, models, Ask Aegis's map setup)."""
    await http_hosts.refresh(session)


def get_audit_repo(session: Annotated[AsyncSession, Depends(get_db)]) -> AuditRepository:
    """Provide an AuditRepository instance."""
    return AuditRepository(session)


def get_auth_auditor() -> AuthAuditor:
    """Writes sign-in events and denials to the ledger; tests replace it."""
    return AuthAuditor(async_session_factory)


ChatStarter = Callable[[str, str, ChatTurnRequest], Awaitable[None]]


async def _start_chat_turn(workflow_id: str, task_queue: str, request: ChatTurnRequest) -> None:
    from app.core.core_client import get_core_client
    from app.solution.workflow import ChatTurnWorkflow

    client = await get_core_client()
    await client.start_workflow(
        ChatTurnWorkflow.run, request, id=workflow_id, task_queue=task_queue
    )


def get_chat_starter() -> ChatStarter:
    """Starts a chat turn on Core (story 27a); tests replace it."""
    return _start_chat_turn


def get_knowledge() -> KnowledgeService:
    """The knowledge tools, for the similar-incidents panel (story 24)."""
    return KnowledgeService(async_session_factory)


def get_session_store() -> SessionStore:
    """Console sign-in sessions, in Redis; tests replace it."""
    return SessionStore(get_redis())


def get_credential_throttle() -> CredentialThrottle:
    """The throttle on sign-in and set-password endpoints, in Redis; tests replace it."""
    return CredentialThrottle(
        get_redis(),
        per_ip=settings.sign_in_ip_per_minute,
        overall=settings.sign_in_global_per_minute,
    )


def throttled(scope: str) -> Callable[..., Awaitable[None]]:
    """A route dependency that counts the attempt against the client's address and the overall
    ceiling for `scope` before the route runs (429 over, 503 without Redis)."""

    async def count(
        request: Request,
        throttle: Annotated[CredentialThrottle, Depends(get_credential_throttle)],
    ) -> None:
        await throttle.take(scope, client_address(request))

    return count


Auditor = Annotated[AuthAuditor, Depends(get_auth_auditor)]
Sessions = Annotated[SessionStore, Depends(get_session_store)]


def _unauthorised(code: str, message: str) -> AppError:
    return AppError(status_code=status.HTTP_401_UNAUTHORIZED, code=code, message=message)


async def get_current_user(
    request: Request,
    auditor: Auditor,
    sessions: Sessions,
) -> CurrentUser:
    """Who is signed in: a console session (cookie), from a password or Microsoft sign-in.
    Nothing else signs anyone in. Every refusal is written to the audit ledger (BR-AUTH-08)."""
    path = request.url.path
    raw = request.cookies.get(SESSION_COOKIE)
    if not raw:
        await auditor.access_denied(ANONYMOUS, path=path, code="MISSING_CREDENTIALS")
        raise _unauthorised("MISSING_CREDENTIALS", "Sign in to Aegis first")
    resolved = await sessions.resolve(raw, slide=request.headers.get(BACKGROUND_HEADER) != "1")
    row = resolved.session
    if resolved.problem is not None or row is None:
        actor = AuditActor.user(row.email) if row is not None else ANONYMOUS
        if resolved.problem == "expired" and row is not None:
            await auditor.session_expired(actor)
            raise _unauthorised("SESSION_EXPIRED", "Your session has expired; sign in again")
        await auditor.access_denied(actor, path=path, code="INVALID_SESSION")
        raise _unauthorised("INVALID_SESSION", "You are not signed in")
    if request.method not in SAFE_METHODS and not csrf_matches(
        raw, request.headers.get(CSRF_HEADER)
    ):
        await auditor.access_denied(AuditActor.user(row.email), path=path, code="CSRF_FAILED")
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="CSRF_FAILED",
            message=f"Missing or wrong {CSRF_HEADER} header",
        )
    return CurrentUser(
        email=row.email,
        roles=list(row.roles),
        name=row.name,
        auth_time=row.auth_time,
        session_id=row.id,
        provider=row.provider,
    )


def require_any_role(
    *allowed_roles: str,
    fresh: bool = False,
    roles_from: Callable[[], tuple[str, ...]] | None = None,
) -> Callable[..., Awaitable[CurrentUser]]:
    """Enforce that the current user holds at least one of the given roles, and with
    `fresh=True` that they signed in within STEP_UP_MINUTES (BR-AUTH-06). `roles_from` reads
    the roles from settings on each request instead (APPROVAL_ROLES, decision G29)."""

    async def role_checker(
        request: Request,
        current_user: Annotated[CurrentUser, Depends(get_current_user)],
        auditor: Auditor,
    ) -> CurrentUser:
        actor = AuditActor.user(current_user.email)
        allowed = roles_from() if roles_from is not None else allowed_roles
        if not any(current_user.has_role(role) for role in allowed):
            await auditor.access_denied(
                actor, path=request.url.path, code="INSUFFICIENT_PERMISSIONS"
            )
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="INSUFFICIENT_PERMISSIONS",
                message=f"Action requires one of these roles: {', '.join(allowed)}",
            )
        # Someone signed in with Microsoft already proved who they are there, with Microsoft's own
        # checks, and the session still ends at its idle and absolute limits: they are not asked
        # again unless STEP_UP_FOR_SSO is on. Password sign-ins are asked, as before.
        needs_step_up = settings.step_up_for_sso or current_user.provider != "entra"
        if fresh and needs_step_up and not is_fresh(current_user.auth_time):
            await auditor.access_denied(actor, path=request.url.path, code="STEP_UP_REQUIRED")
            raise AppError(
                status_code=status.HTTP_401_UNAUTHORIZED,
                code="STEP_UP_REQUIRED",
                message=(
                    f"Confirm it's you: this needs a sign-in within the last "
                    f"{settings.step_up_minutes} minutes"
                ),
            )
        return current_user

    return role_checker
