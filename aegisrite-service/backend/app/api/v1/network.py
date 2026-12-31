"""The hosts Aegis may reach over plain http, which an Admin allows under Governance
(app.services.http_hosts)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.errors import HTTP_422, AppError
from app.integrations.addresses import env_http_hosts
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.network import HttpHostIn, HttpHostRead, HttpHostRemove, HttpHostsRead
from app.services import http_hosts

router = APIRouter(prefix="/network", tags=["network"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]
HostPath = Annotated[str, Path(min_length=1, max_length=253, pattern=r"^[A-Za-z0-9.-]+$")]

STATUS = {
    "HOST_REFUSED": HTTP_422,
    "HOST_LISTED": status.HTTP_409_CONFLICT,
    "HOST_NOT_LISTED": status.HTTP_404_NOT_FOUND,
}


async def _read(session: AsyncSession) -> HttpHostsRead:
    return HttpHostsRead(
        from_env=sorted(env_http_hosts()),
        hosts=[HttpHostRead.model_validate(r) for r in await http_hosts.listed(session)],
    )


def _error(exc: http_hosts.HttpHostError) -> AppError:
    return AppError(status_code=STATUS[exc.code], code=exc.code, message=str(exc))


@router.get("/http-hosts", response_model=APIResponse[HttpHostsRead])
async def list_http_hosts(session: Session) -> APIResponse[HttpHostsRead]:
    """The hosts allowed over plain http: Aegis's own from .env, and those an Admin added."""
    return APIResponse(success=True, data=await _read(session))


@router.post(
    "/http-hosts", response_model=APIResponse[HttpHostsRead], status_code=status.HTTP_201_CREATED
)
async def allow_http_host(
    body: HttpHostIn, session: Session, user: FreshAdmin
) -> APIResponse[HttpHostsRead]:
    """Allow plain http to a host, for a Loki or model server without TLS. Audited."""
    try:
        await http_hosts.allow(session, body.host, actor=user.email, reason=body.reason)
    except http_hosts.HttpHostError as exc:
        raise _error(exc) from exc
    await session.commit()
    await http_hosts.refresh(session, force=True)
    return APIResponse(success=True, data=await _read(session))


@router.post("/http-hosts/{host}:delete", response_model=APIResponse[HttpHostsRead])
async def remove_http_host(
    host: HostPath, body: HttpHostRemove, session: Session, user: FreshAdmin
) -> APIResponse[HttpHostsRead]:
    """Stop allowing plain http to a host. A map already saved keeps being read. Audited."""
    try:
        await http_hosts.remove(session, host, actor=user.email, reason=body.reason)
    except http_hosts.HttpHostError as exc:
        raise _error(exc) from exc
    await session.commit()
    await http_hosts.refresh(session, force=True)
    return APIResponse(success=True, data=await _read(session))
