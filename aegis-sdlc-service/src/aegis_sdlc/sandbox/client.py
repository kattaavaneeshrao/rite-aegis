"""The worker's view of sandboxd: a protocol the stages code against, and the httpx implementation."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Protocol

import httpx
from pydantic import BaseModel, TypeAdapter, ValidationError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.sandbox.models import (
    CreateWorkspaceRequest,
    ExecRequest,
    ExecResult,
    FetchRequest,
    FetchResult,
    FixtureSource,
    GitSource,
    PushRequest,
    PushResult,
    RunRequest,
    RunStarted,
    RunStatus,
    WorkspaceInfo,
)

_workspace_list = TypeAdapter(list[WorkspaceInfo])
_FETCH_TIMEOUT_S = 1200.0
_DEFAULT_TIMEOUT_S = 30.0


class SandboxError(Exception):
    """sandboxd refused the request.

    Args:
        code: The error code from the envelope (for example `workspace_not_found`).
        message: Human-readable explanation, safe to log.
        status_code: The HTTP status.
    """

    def __init__(self, code: str, message: str, status_code: int) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status_code = status_code


class SandboxUnavailable(Exception):
    """sandboxd could not be reached or failed in a way that is not the request's fault."""


class SandboxClient(Protocol):
    """Everything the worker does with the sandbox plane."""

    async def create_workspace(self, workspace_id: uuid.UUID) -> None: ...
    async def delete_workspace(self, workspace_id: uuid.UUID) -> None: ...
    async def list_workspaces(self) -> list[WorkspaceInfo]: ...
    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult: ...
    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> FetchResult: ...
    async def push(self, workspace_id: uuid.UUID, request: PushRequest) -> PushResult: ...
    async def start_run(self, workspace_id: uuid.UUID, request: RunRequest) -> str: ...
    async def get_run(self, run_id: str) -> RunStatus: ...


class HttpSandboxClient:
    """`SandboxClient` over HTTP.

    Args:
        base_url: sandboxd's URL.
        token: The shared bearer token.
        transport: An httpx transport; tests pass `ASGITransport` to call the app in-process.
    """

    def __init__(
        self, base_url: str, token: str, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=_DEFAULT_TIMEOUT_S,
        )

    @classmethod
    def from_settings(cls, settings: Settings) -> HttpSandboxClient:
        """Build the client from `SDLC_SANDBOX_URL` and `SDLC_SANDBOX_TOKEN`.

        Raises:
            ValueError: Either setting is missing.
        """
        if settings.sandbox_url is None or settings.sandbox_token is None:
            raise ValueError("SDLC_SANDBOX_URL and SDLC_SANDBOX_TOKEN must be set")
        return cls(settings.sandbox_url, settings.sandbox_token.get_secret_value())

    async def aclose(self) -> None:
        """Release the connection pool."""
        await self._http.aclose()

    async def _send[T: BaseModel](
        self,
        method: str,
        path: str,
        model: type[T],
        *,
        body: BaseModel | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
    ) -> T:
        data = await self._request(method, path, body, timeout_s)
        try:
            return model.model_validate(data)
        except ValidationError as exc:
            raise SandboxUnavailable("sandboxd answered with an unexpected body") from exc

    async def _request(self, method: str, path: str, body: BaseModel | None, timeout_s: float) -> JsonValue:
        try:
            response = await self._http.request(
                method,
                path,
                content=None if body is None else body.model_dump_json(),
                headers={"Content-Type": "application/json"} if body is not None else None,
                timeout=timeout_s,
            )
        except httpx.HTTPError as exc:
            raise SandboxUnavailable("sandboxd is not reachable") from exc
        try:
            envelope: dict[str, JsonValue] = response.json()
        except ValueError as exc:
            raise SandboxUnavailable(f"sandboxd answered {response.status_code} without JSON") from exc
        error = envelope.get("error")
        if isinstance(error, dict):
            code, message = str(error.get("code", "")), str(error.get("message", ""))
            # fetch_failed and exec_timeout are the caller's to handle; only these two are not
            if code in ("docker_error", "internal_error"):
                raise SandboxUnavailable(f"sandboxd failed: {code or response.status_code}")
            raise SandboxError(code, message, response.status_code)
        if not response.is_success:
            raise SandboxUnavailable(f"sandboxd answered {response.status_code}")
        return envelope.get("data")

    async def create_workspace(self, workspace_id: uuid.UUID) -> None:
        """Create the workspace (idempotent). Raises `SandboxError` `too_many_workspaces` at the limit."""
        await self._send(
            "POST",
            "/v1/workspaces",
            CreateWorkspaceRequest,
            body=CreateWorkspaceRequest(workspace_id=workspace_id),
        )

    async def delete_workspace(self, workspace_id: uuid.UUID) -> None:
        """Delete the workspace and everything labelled with it (idempotent)."""
        await self._request("DELETE", f"/v1/workspaces/{workspace_id}", None, _DEFAULT_TIMEOUT_S)

    async def list_workspaces(self) -> list[WorkspaceInfo]:
        """List workspaces the daemon knows."""
        data = await self._request("GET", "/v1/workspaces", None, _DEFAULT_TIMEOUT_S)
        try:
            return _workspace_list.validate_python(data)
        except ValidationError as exc:
            raise SandboxUnavailable("sandboxd answered with an unexpected body") from exc

    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult:
        """Run an `aegis-ws` subcommand in the workspace container."""
        try:
            request = ExecRequest(tool=tool, args=list(args), stdin=stdin, timeout_s=timeout_s)
        except ValidationError as exc:
            # the same refusal sandboxd would give, without the round trip
            raise SandboxError("validation_error", "The request is not valid", 422) from exc
        return await self._send(
            "POST",
            f"/v1/workspaces/{workspace_id}/exec",
            ExecResult,
            body=request,
            timeout_s=timeout_s + 20,
        )

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> FetchResult:
        """Clone or unpack into the workspace; returns the base commit."""
        return await self._send(
            "POST",
            f"/v1/workspaces/{workspace_id}/fetch",
            FetchResult,
            body=FetchRequest(source=source),
            timeout_s=_FETCH_TIMEOUT_S,
        )

    async def push(self, workspace_id: uuid.UUID, request: PushRequest) -> PushResult:
        """Commit the listed files on the base commit and push the branch (never forced); returns the branch tip."""
        return await self._send(
            "POST",
            f"/v1/workspaces/{workspace_id}/push",
            PushResult,
            body=request,
            timeout_s=_FETCH_TIMEOUT_S,
        )

    async def start_run(self, workspace_id: uuid.UUID, request: RunRequest) -> str:
        """Start a test run; returns its id."""
        started = await self._send("POST", f"/v1/workspaces/{workspace_id}/runs", RunStarted, body=request)
        return started.run_id

    async def get_run(self, run_id: str) -> RunStatus:
        """The run's current status."""
        return await self._send("GET", f"/v1/runs/{run_id}", RunStatus)
