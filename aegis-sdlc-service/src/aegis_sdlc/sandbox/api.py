"""sandboxd's HTTP API: its own app, its own bearer token, the same envelope as the main API."""

from __future__ import annotations

import hmac
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse

from aegis_sdlc.api.envelope import APIResponse, ErrorDetail
from aegis_sdlc.core.config import SandboxdSettings, get_sandboxd_settings
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.main import register_error_handlers
from aegis_sdlc.sandbox.docker_ops import ContainerRuntime, DockerError, DockerRuntime
from aegis_sdlc.sandbox.models import (
    CreateWorkspaceRequest,
    ExecRequest,
    ExecResult,
    FetchRequest,
    FetchResult,
    PushRequest,
    PushResult,
    RunRequest,
    RunStarted,
    RunStatus,
    WorkspaceInfo,
)
from aegis_sdlc.sandbox.service import SandboxService

logger = logging.getLogger(__name__)


def _service(request: Request) -> SandboxService:
    service: SandboxService = request.app.state.service
    return service


def _require_token(request: Request, authorization: Annotated[str | None, Header()] = None) -> None:
    """Constant-time bearer check; the same 401 whether the header is missing, malformed or wrong."""
    settings: SandboxdSettings = request.app.state.settings
    scheme, _, token = (authorization or "").partition(" ")
    expected = settings.sandbox_token.get_secret_value().encode()
    # compare even when the scheme is wrong so every failure takes the same path
    matches = hmac.compare_digest(token.strip().encode(), expected)
    if scheme.lower() != "bearer" or not matches:
        raise AppError(status_code=401, code="unauthorized", message="Authentication failed")


router = APIRouter(prefix="/v1", dependencies=[Depends(_require_token)])
Service = Annotated[SandboxService, Depends(_service)]


@router.post("/workspaces", response_model=APIResponse[CreateWorkspaceRequest])
async def create_workspace(
    body: CreateWorkspaceRequest, service: Service
) -> APIResponse[CreateWorkspaceRequest]:
    """Create a workspace (volume and container); idempotent."""
    await service.create_workspace(body.workspace_id)
    return APIResponse(success=True, data=body)


@router.get("/workspaces", response_model=APIResponse[list[WorkspaceInfo]])
async def list_workspaces(service: Service) -> APIResponse[list[WorkspaceInfo]]:
    """List workspaces by label query."""
    return APIResponse(success=True, data=await service.list_workspaces())


@router.delete("/workspaces/{workspace_id}", response_model=APIResponse[None])
async def delete_workspace(workspace_id: uuid.UUID, service: Service) -> APIResponse[None]:
    """Remove a workspace's containers and volumes; idempotent."""
    await service.delete_workspace(workspace_id)
    return APIResponse(success=True)


@router.post("/workspaces/{workspace_id}/exec", response_model=APIResponse[ExecResult])
async def exec_tool(workspace_id: uuid.UUID, body: ExecRequest, service: Service) -> APIResponse[ExecResult]:
    """Run an `aegis-ws` subcommand in the workspace container."""
    return APIResponse(success=True, data=await service.exec_tool(workspace_id, body))


@router.post("/workspaces/{workspace_id}/fetch", response_model=APIResponse[FetchResult])
async def fetch(workspace_id: uuid.UUID, body: FetchRequest, service: Service) -> APIResponse[FetchResult]:
    """Clone a repository (or unpack a fixture) into the workspace."""
    return APIResponse(success=True, data=await service.fetch(workspace_id, body.source))


@router.post("/workspaces/{workspace_id}/push", response_model=APIResponse[PushResult])
async def push(workspace_id: uuid.UUID, body: PushRequest, service: Service) -> APIResponse[PushResult]:
    """Commit the listed files on the base commit and push a new branch under `aegis/` (never forced)."""
    return APIResponse(success=True, data=await service.push(workspace_id, body))


@router.post("/workspaces/{workspace_id}/runs", status_code=202, response_model=APIResponse[RunStarted])
async def start_run(workspace_id: uuid.UUID, body: RunRequest, service: Service) -> APIResponse[RunStarted]:
    """Start a snapshot, install and test run."""
    return APIResponse(success=True, data=RunStarted(run_id=await service.start_run(workspace_id, body)))


@router.get("/runs/{run_id}", response_model=APIResponse[RunStatus])
async def get_run(run_id: str, service: Service) -> APIResponse[RunStatus]:
    """Where a run is, and its result once finished."""
    return APIResponse(success=True, data=service.get_run(run_id))


def create_sandbox_app(
    settings: SandboxdSettings | None = None, runtime: ContainerRuntime | None = None
) -> FastAPI:
    """Build sandboxd.

    Args:
        settings: Settings to use; defaults to the environment's.
        runtime: The container runtime; defaults to the Docker socket. Tests pass a fake.

    Returns:
        The app. On start-up it checks the daemon and both networks, and fails if either is wrong.
    """
    settings = settings or get_sandboxd_settings()
    service = SandboxService(runtime or DockerRuntime(), settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await service.start()
        yield

    app = FastAPI(title="Aegis SDLC sandboxd", version="0.1.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.service = service
    register_error_handlers(app)

    @app.exception_handler(DockerError)
    async def handle_docker_error(request: Request, exc: DockerError) -> JSONResponse:
        logger.error("docker failure", extra={"context": {"path": request.url.path}}, exc_info=exc)
        body = APIResponse[None](
            success=False,
            error=ErrorDetail(code="docker_error", message="The container runtime failed", details={}),
        )
        return JSONResponse(status_code=502, content=body.model_dump(mode="json"))

    app.include_router(router)

    @app.get("/healthz", response_model=APIResponse[dict[str, str]])
    async def healthz() -> APIResponse[dict[str, str]]:
        """Liveness: the process is up (no token, no Docker call)."""
        return APIResponse(success=True, data={"status": "ok"})

    return app
