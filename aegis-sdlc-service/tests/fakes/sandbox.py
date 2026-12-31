"""`FakeSandboxClient`: the `SandboxClient` protocol over temp-dir trees, for stages that need a workspace.

Behaves like the real sandboxd where tests can observe it: `base/` and `work/` live under the
workspace directory, `exec_tool` runs the real `aegis_ws.run` in-process (same exit codes, same output
caps, unknown tools refused with 422), and any call on a missing workspace raises
`SandboxError("workspace_not_found")`. `fetch` cannot clone, so tests fill the trees with `seed` and
`fetch` reports the seeded commit. `start_run` records the request and answers with the next entry of `run_queue`, else `next_run_status`.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import aegis_ws
from aegis_sdlc.sandbox.client import SandboxError
from aegis_sdlc.sandbox.models import (
    EXEC_STDERR_CAP,
    EXEC_STDOUT_CAP,
    WS_TOOLS,
    ExecResult,
    FetchResult,
    FixtureSource,
    GitSource,
    PushRequest,
    PushResult,
    RunRequest,
    RunStatus,
    WorkspaceInfo,
)

SEED_COMMIT = "0123456789abcdef0123456789abcdef01234567"


class FakeSandboxClient:
    """In-memory sandbox plane. Call `close` (or use a fixture) to remove the temp trees."""

    def __init__(self, *, max_workspaces: int = 10) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="fake-sandbox-"))
        self._max = max_workspaces
        self._created: dict[uuid.UUID, datetime] = {}
        self._commits: dict[uuid.UUID, str] = {}
        self.runs: dict[str, RunStatus] = {}
        self.run_requests: list[tuple[uuid.UUID, RunRequest]] = []
        self.next_run_status = RunStatus(status="finished", phase="done", exit_code=0)
        self.run_queue: list[RunStatus] = []
        self.push_requests: list[tuple[uuid.UUID, PushRequest]] = []
        self.push_head: str | None = None

    def close(self) -> None:
        """Remove every workspace tree."""
        shutil.rmtree(self._root, ignore_errors=True)

    def workspace_dir(self, workspace_id: uuid.UUID) -> Path:
        """The directory standing in for the workspace volume (`base/` and `work/` inside)."""
        return self._root / str(workspace_id)

    def seed(self, workspace_id: uuid.UUID, files: dict[str, str], *, commit: str = SEED_COMMIT) -> None:
        """Put `files` in both `base/` and `work/`, as a successful fetch would."""
        self._require(workspace_id)
        for side in ("base", "work"):
            tree = self.workspace_dir(workspace_id) / side
            shutil.rmtree(tree, ignore_errors=True)
            for relative, content in files.items():
                path = tree / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
        self._commits[workspace_id] = commit

    def _require(self, workspace_id: uuid.UUID) -> None:
        if workspace_id not in self._created:
            raise SandboxError("workspace_not_found", "No such workspace", 404)

    async def create_workspace(self, workspace_id: uuid.UUID) -> None:
        if workspace_id in self._created:
            return
        if len(self._created) >= self._max:
            raise SandboxError("too_many_workspaces", "The workspace limit is reached", 409)
        self.workspace_dir(workspace_id).mkdir(parents=True)
        self._created[workspace_id] = datetime.now(UTC)

    async def delete_workspace(self, workspace_id: uuid.UUID) -> None:
        self._created.pop(workspace_id, None)
        self._commits.pop(workspace_id, None)
        shutil.rmtree(self.workspace_dir(workspace_id), ignore_errors=True)

    async def list_workspaces(self) -> list[WorkspaceInfo]:
        return [
            WorkspaceInfo(workspace_id=wid, created_at=at, state="running")
            for wid, at in sorted(self._created.items(), key=lambda item: item[1])
        ]

    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult:
        self._require(workspace_id)
        if tool not in WS_TOOLS:
            raise SandboxError("validation_error", "The request is not valid", 422)
        code, out, err = aegis_ws.run([tool, *args], stdin or "", self.workspace_dir(workspace_id))
        return ExecResult(
            exit_code=code,
            stdout=out.encode()[:EXEC_STDOUT_CAP].decode("utf-8", "ignore"),
            stderr=err.encode()[:EXEC_STDERR_CAP].decode("utf-8", "ignore"),
        )

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> FetchResult:
        self._require(workspace_id)
        if workspace_id not in self._commits:
            raise SandboxError("fetch_failed", "The workspace could not be filled; seed it first", 502)
        return FetchResult(base_commit=self._commits[workspace_id])

    async def push(self, workspace_id: uuid.UUID, request: PushRequest) -> PushResult:
        """Records the request; the answer is a head derived from the branch and paths (set `push_head` to force one)."""
        self._require(workspace_id)
        self.push_requests.append((workspace_id, request))
        if self.push_head is not None:
            return PushResult(head_sha=self.push_head, changed=True)
        digest = hashlib.sha1(
            "|".join([request.branch, *request.paths, request.message]).encode(), usedforsecurity=False
        ).hexdigest()
        return PushResult(head_sha=digest, changed=True)

    async def start_run(self, workspace_id: uuid.UUID, request: RunRequest) -> str:
        self._require(workspace_id)
        run_id = uuid.uuid4().hex
        self.run_requests.append((workspace_id, request))
        self.runs[run_id] = self.run_queue.pop(0) if self.run_queue else self.next_run_status
        return run_id

    async def get_run(self, run_id: str) -> RunStatus:
        if run_id not in self.runs:
            raise SandboxError("run_not_found", "No such run", 404)
        return self.runs[run_id]
