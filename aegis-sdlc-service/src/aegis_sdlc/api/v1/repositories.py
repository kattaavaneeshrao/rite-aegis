"""Repository registration endpoints. HTTP only: the rules live in `services.repo_registry`, the checks in `repo_check`.

Signed like the work item endpoints. A client registers and removes only its own repositories.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.api.auth import authenticated_client
from aegis_sdlc.api.deps import get_app_settings, get_code_hosts
from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.database import get_session
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.integrations.code_hosts import repo_check
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.models.tables import Client
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.repositories import (
    CheckOutcome,
    CheckRepositoryRequest,
    CheckRepositoryResponse,
    RegisterRepositoryRequest,
    RegisterRepositoryResponse,
    RemoveRepositoryRequest,
    RemoveRepositoryResponse,
    RepositoryCheckResult,
)
from aegis_sdlc.services import repo_registry

router = APIRouter(prefix="/v1/repositories", tags=["repositories"])

ClientDep = Annotated[Client, Depends(authenticated_client)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
HostsDep = Annotated[CodeHosts, Depends(get_code_hosts)]
SettingsDep = Annotated[Settings, Depends(get_app_settings)]


def _invalid(message: str) -> AppError:
    return AppError(
        status_code=422,
        code="validation_error",
        message=message,
        details={"fields": [{"location": ["body"], "message": message}]},
    )


def _owned_by_another_client() -> AppError:
    return AppError(
        status_code=409,
        code="repository_owned_by_another_client",
        message="This repository is registered by another client",
    )


def _results(results: list[repo_check.CheckResult]) -> list[RepositoryCheckResult]:
    return [RepositoryCheckResult(name=r.name, ok=r.ok, detail=r.detail) for r in results]


@router.post("/register", response_model=APIResponse[RegisterRepositoryResponse])
async def register_repository(
    payload: RegisterRepositoryRequest,
    client: ClientDep,
    session: SessionDep,
    hosts: HostsDep,
    settings: SettingsDep,
) -> APIResponse[RegisterRepositoryResponse]:
    """Register (or update) the caller's repository and the app profile of one environment of it.

    The answer carries the same checks as `/check`; a failed check does not undo the registration.
    """
    try:
        registered = await repo_registry.register(
            session,
            client_id=client.id,
            request=payload,
            code_hosts=settings.code_hosts,
            app_networks=settings.app_network_list,
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    except repo_registry.RepositoryOwnedByAnotherClient:
        raise _owned_by_another_client() from None
    except repo_registry.RegisterConflict:
        raise AppError(
            status_code=409,
            code="conflict",
            message="The repository was being registered at the same moment: try again",
        ) from None
    repository_id = str(registered.repository.id)
    await session.commit()
    checks = await repo_check.check_repository(
        hosts,
        provider=payload.host,
        owner=payload.owner,
        name=payload.name,
        host_url=registered.repository.host_url,
        base_branch=payload.base_branch,
    )
    return APIResponse(
        success=True,
        data=RegisterRepositoryResponse(
            repository_id=repository_id,
            checks={c.name: CheckOutcome(ok=c.ok, detail=c.detail) for c in checks},
        ),
    )


@router.post("/check", response_model=APIResponse[CheckRepositoryResponse])
async def check_repository(
    payload: CheckRepositoryRequest,
    client: ClientDep,
    session: SessionDep,
    hosts: HostsDep,
    settings: SettingsDep,
) -> APIResponse[CheckRepositoryResponse]:
    """Check the repository without registering it: access, base branch, protection, CI.

    A repository another client registered is refused (409 `repository_owned_by_another_client`)."""
    try:
        host_url = repo_registry.stored_host_url(
            payload.host, payload.owner, payload.name, payload.host_url, settings.code_hosts
        )
    except ValueError as exc:
        raise _invalid(str(exc)) from exc
    # the checks reach the code host with the service's own credentials: never for a repository another client holds
    if await repo_registry.owned_by_another_client(
        session,
        client_id=client.id,
        provider=payload.host,
        host_url=host_url,
        owner=payload.owner,
        name=payload.name,
    ):
        raise _owned_by_another_client()
    results = await repo_check.check_repository(
        hosts,
        provider=payload.host,
        owner=payload.owner,
        name=payload.name,
        host_url=host_url,
        base_branch=payload.base_branch,
    )
    return APIResponse(
        success=True, data=CheckRepositoryResponse(ok=all(r.ok for r in results), checks=_results(results))
    )


@router.post("/remove", response_model=APIResponse[RemoveRepositoryResponse])
async def remove_repository(
    payload: RemoveRepositoryRequest, client: ClientDep, session: SessionDep
) -> APIResponse[RemoveRepositoryResponse]:
    """Drop one environment's app profile, or (no environment) stop allowing the repository.

    Items already accepted are not affected.
    """
    row = await clients_repo.find_repository(
        session, client_id=client.id, owner=payload.owner, name=payload.name
    )
    if row is None or row.provider != payload.host:
        raise AppError(status_code=404, code="not_found", message="Repository not found")
    if payload.environment is not None:
        removed = await clients_repo.delete_repository_app(
            session, repository_id=row.id, environment=payload.environment
        )
        await session.commit()
        return APIResponse(success=True, data=RemoveRepositoryResponse(removed=removed, scope="environment"))
    removed = row.allowed
    row.allowed = False
    await session.commit()
    return APIResponse(success=True, data=RemoveRepositoryResponse(removed=removed, scope="repository"))
