"""What sandboxd does: workspaces, tool execs, fetches and test runs, all through `ContainerRuntime`.

Stateless by design: every resource is named and labelled from the workspace id, so a restart
loses nothing but the in-memory table of recent runs.
"""

from __future__ import annotations

import functools
import logging
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import anyio
import anyio.to_thread
from pydantic import TypeAdapter

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.docker_ops import (
    ContainerInfo,
    ContainerRuntime,
    DockerError,
    ExecTimeout,
    WaitResult,
)
from aegis_sdlc.sandbox.images import WORKSPACE_KEY, run_image
from aegis_sdlc.sandbox.models import (
    EXEC_STDERR_CAP,
    EXEC_STDOUT_CAP,
    OUTPUT_TAIL_CAP,
    RESULT_BYTES_MAX,
    RESULT_FILES_MAX,
    ExecRequest,
    ExecResult,
    FetchResult,
    FixtureSource,
    GitSource,
    PushRequest,
    PushResult,
    ResultFile,
    RunRequest,
    RunStatus,
    WorkspaceInfo,
    git_username,
)

logger = logging.getLogger(__name__)

GIT_TIMEOUT_S = 600
HELPER_TIMEOUT_S = 600
RUN_RETENTION_S = 3600
FIXTURE_DIR = "/opt/fixtures"
# the collector prints JSON, which can be several times the size of the files it carries
_COLLECT_OUTPUT_CAP = 40 * 1024 * 1024
_ASKPASS = "/usr/local/bin/aegis-git-askpass"


def _git_env(token: str, url: str) -> dict[str, str]:
    """The environment of the one git exec that talks to the host: the askpass script and the token.

    GitHub needs nothing more (the script's default user is `x-access-token`); GitLab gets `AEGIS_GIT_USER=oauth2`.
    """
    env = {"GIT_ASKPASS": _ASKPASS, "AEGIS_GIT_TOKEN": token}
    user = git_username(url)
    if user is not None:
        env["AEGIS_GIT_USER"] = user
    return env


# scratch index for building a push commit, in the workspace volume (HOME is /ws/.home)
_PUSH_INDEX = "/ws/.home/push-index"
_GIT_SAFE = (
    "git",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "credential.helper=",
)
_FIXTURE_DATE = "2000-01-01T00:00:00+0000"

_result_files = TypeAdapter(list[ResultFile])


class _Cancelled(Exception):
    """The workspace was deleted while a run was in flight."""


@dataclass
class _Run:
    run_id: str
    workspace_id: uuid.UUID
    status: RunStatus
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished_at: float | None = None


def _wrap_timeout(argv: Sequence[str], timeout_s: int) -> list[str]:
    # `timeout` kills the process inside the container; an exec cannot be killed through the API
    return ["timeout", "-s", "KILL", str(timeout_s), *argv]


def _redact(text: str, secret: str | None) -> str:
    return text.replace(secret, "***") if secret else text


class SandboxService:
    """Owns the Docker side of the sandbox plane.

    Args:
        runtime: The container runtime (the Docker SDK in production, a fake in unit tests).
        settings: sandboxd's settings.
    """

    def __init__(self, runtime: ContainerRuntime, settings: SandboxdSettings) -> None:
        self._runtime = runtime
        self._cfg = settings
        self._lock = anyio.Lock()
        self._runs: dict[str, _Run] = {}
        self._runs_lock = threading.Lock()

    async def start(self) -> None:
        """Check the daemon answers and that both sandbox networks exist and have no route out."""
        await self._call(self._runtime.ping)
        for network in (specs.ws_network(self._cfg), specs.deps_network(self._cfg)):
            await self._call(functools.partial(self._runtime.ensure_network, network))

    @staticmethod
    async def _call[T](func: Callable[[], T]) -> T:
        return await anyio.to_thread.run_sync(func)

    @property
    def _workspace_image(self) -> str:
        return self._cfg.sandbox_images[WORKSPACE_KEY]

    # ---- workspaces ---------------------------------------------------------------------------

    async def create_workspace(self, workspace_id: uuid.UUID) -> None:
        """Create the workspace's volumes and container; calling it again changes nothing.

        Raises:
            AppError: 409 `too_many_workspaces` when the limit is reached.
        """
        async with self._lock:
            name = specs.ws_container_name(workspace_id)
            existing = await self._call(functools.partial(self._runtime.container_info, name))
            if existing is not None and existing.state == "running":
                return
            if existing is None:
                count = len(await self._call(self._list_ws))
                if count >= self._cfg.sandbox_max_workspaces:
                    raise AppError(
                        status_code=409,
                        code="too_many_workspaces",
                        message="The workspace limit is reached",
                        details={"limit": self._cfg.sandbox_max_workspaces},
                    )
            try:
                await self._call(functools.partial(self._create_workspace_resources, workspace_id))
            except DockerError:
                await self._call(functools.partial(self._destroy, workspace_id))
                raise

    def _list_ws(self) -> list[ContainerInfo]:
        return self._runtime.list_containers({specs.LABEL_MANAGED: "true", specs.LABEL_KIND: "ws"})

    def _create_workspace_resources(self, workspace_id: uuid.UUID) -> None:
        rt, image = self._runtime, self._workspace_image
        rt.remove_container(specs.ws_container_name(workspace_id))  # a stopped one is replaced
        rt.create_volume(specs.workspace_volume(workspace_id))
        for side in specs.SIDES:
            rt.create_volume(specs.deps_volume(workspace_id, side))
            init = specs.deps_cache_init(workspace_id, side, image)
            try:
                rt.start_container(init)
                result = rt.wait_container(init.name, HELPER_TIMEOUT_S)
            finally:
                rt.remove_container(init.name)
            if result.exit_code != 0:
                raise DockerError("the dependency cache could not be initialised")
        rt.start_container(specs.ws_container(self._cfg, workspace_id, image))

    def _destroy(self, workspace_id: uuid.UUID) -> None:
        selector = specs.workspace_selector(workspace_id)
        for container in self._runtime.list_containers(selector):
            self._runtime.remove_container(container.name)
        for volume in self._runtime.list_volumes(selector):
            self._runtime.remove_volume(volume)

    async def delete_workspace(self, workspace_id: uuid.UUID) -> None:
        """Remove every container and volume of the workspace; calling it again changes nothing."""
        with self._runs_lock:
            for run in self._runs.values():
                if run.workspace_id == workspace_id:
                    run.cancelled.set()
        async with self._lock:
            await self._call(functools.partial(self._destroy, workspace_id))

    async def list_workspaces(self) -> list[WorkspaceInfo]:
        """Workspaces known to the daemon, oldest first."""
        containers = await self._call(self._list_ws)
        return sorted(
            (
                WorkspaceInfo(workspace_id=c.workspace_id, created_at=c.created_at, state=c.state)
                for c in containers
                if c.workspace_id is not None
            ),
            key=lambda info: info.created_at,
        )

    async def _require_workspace(self, workspace_id: uuid.UUID) -> str:
        name = specs.ws_container_name(workspace_id)
        info = await self._call(functools.partial(self._runtime.container_info, name))
        if info is None:
            raise AppError(status_code=404, code="workspace_not_found", message="No such workspace")
        if info.state != "running":
            raise AppError(
                status_code=409,
                code="workspace_not_running",
                message="The workspace container is not running",
            )
        return name

    # ---- exec ---------------------------------------------------------------------------------

    async def exec_tool(self, workspace_id: uuid.UUID, request: ExecRequest) -> ExecResult:
        """Run `aegis-ws <tool> <args...>` in the workspace container, as argv.

        Raises:
            AppError: 404 for an unknown workspace, 504 `exec_timeout` when the tool does not end.
        """
        name = await self._require_workspace(workspace_id)
        argv = _wrap_timeout(["aegis-ws", request.tool, *request.args], request.timeout_s)
        stdin = None if request.stdin is None else request.stdin.encode()
        try:
            outcome = await self._call(
                functools.partial(
                    self._runtime.exec_argv,
                    name,
                    argv,
                    stdin=stdin,
                    env={},
                    timeout_s=request.timeout_s + 10,
                    stdout_cap=EXEC_STDOUT_CAP,
                    stderr_cap=EXEC_STDERR_CAP,
                )
            )
        except ExecTimeout as exc:
            raise AppError(status_code=504, code="exec_timeout", message="The tool did not finish") from exc
        return ExecResult(
            exit_code=outcome.exit_code,
            stdout=outcome.stdout.decode("utf-8", "replace"),
            stderr=outcome.stderr.decode("utf-8", "replace"),
        )

    # ---- fetch --------------------------------------------------------------------------------

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> FetchResult:
        """Fill `/ws/base` and `/ws/work` from GitHub or, in tests, from a fixture tarball.

        Raises:
            AppError: 403 `fixtures_disabled`, 404 `fixture_not_found`, 502 `fetch_failed`.
        """
        name = await self._require_workspace(workspace_id)
        if isinstance(source, FixtureSource):
            if not self._cfg.sandbox_allow_fixtures:
                raise AppError(status_code=403, code="fixtures_disabled", message="Fixtures are not enabled")
            commit = await self._call(functools.partial(self._fetch_fixture, name, source.name))
        else:
            commit = await self._call(functools.partial(self._fetch_git, name, source))
        return FetchResult(base_commit=commit)

    def _step(
        self, name: str, argv: Sequence[str], *, env: dict[str, str] | None = None, secret: str | None = None
    ) -> str:
        try:
            outcome = self._runtime.exec_argv(
                name,
                _wrap_timeout(argv, GIT_TIMEOUT_S),
                stdin=None,
                env=env or {},
                timeout_s=GIT_TIMEOUT_S + 10,
                stdout_cap=EXEC_STDOUT_CAP,
                stderr_cap=EXEC_STDERR_CAP,
            )
        except ExecTimeout as exc:
            raise AppError(status_code=504, code="fetch_timeout", message="The fetch took too long") from exc
        if outcome.exit_code != 0:
            stderr = _redact(outcome.stderr.decode("utf-8", "replace"), secret)
            raise AppError(
                status_code=502,
                code="fetch_failed",
                message="The workspace could not be filled",
                details={"step": argv[0], "stderr": stderr[-500:]},
            )
        return _redact(outcome.stdout.decode("utf-8", "replace"), secret).strip()

    def _fetch_git(self, name: str, source: GitSource) -> str:
        token = source.token or None
        env = _git_env(token, source.url) if token else {}
        step = functools.partial(self._step, name, env=env, secret=token)
        plain = functools.partial(self._step, name)
        plain(["rm", "-rf", "/ws/base", "/ws/work"])
        step([*_GIT_SAFE, "clone", "--depth", "50", "--no-checkout", "--", source.url, "/ws/base"])
        step([*_GIT_SAFE, "-C", "/ws/base", "fetch", "--depth", "50", "origin", source.ref])
        plain([*_GIT_SAFE, "-C", "/ws/base", "checkout", "--quiet", "--detach", "FETCH_HEAD"])
        commit = plain([*_GIT_SAFE, "-C", "/ws/base", "rev-parse", "HEAD"])
        plain(["cp", "-a", "/ws/base", "/ws/work"])
        return commit

    def _fetch_fixture(self, name: str, fixture: str) -> str:
        tarball = f"{FIXTURE_DIR}/{fixture}.tar"
        try:
            self._step(name, ["test", "-f", tarball])
        except AppError as exc:
            raise AppError(status_code=404, code="fixture_not_found", message="No such fixture") from exc
        dates = {"GIT_AUTHOR_DATE": _FIXTURE_DATE, "GIT_COMMITTER_DATE": _FIXTURE_DATE}
        identity = ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid"]
        self._step(name, ["rm", "-rf", "/ws/base", "/ws/work"])
        self._step(name, ["mkdir", "/ws/base"])
        self._step(name, ["tar", "-xf", tarball, "-C", "/ws/base", "--no-same-owner"])
        self._step(name, [*_GIT_SAFE, "-C", "/ws/base", "init", "--quiet", "-b", "main"])
        self._step(name, [*_GIT_SAFE, "-C", "/ws/base", "add", "-A"])
        self._step(
            name,
            [*_GIT_SAFE, *identity, "-C", "/ws/base", "commit", "--quiet", "-m", "fixture"],
            env=dates,
        )
        commit = self._step(name, [*_GIT_SAFE, "-C", "/ws/base", "rev-parse", "HEAD"])
        self._step(name, ["cp", "-a", "/ws/base", "/ws/work"])
        return commit

    # ---- push ---------------------------------------------------------------------------------

    async def push(self, workspace_id: uuid.UUID, request: PushRequest) -> PushResult:
        """Commit the listed files of `/ws/work` on `base_commit` and push the commit as a new branch.

        The commit's tree is the base tree plus exactly `request.paths` taken from the work tree, so nothing else
        in the tree can leave the workspace. The push is never forced. The token is in the environment of the two
        git execs that talk to the remote and nowhere else.

        Raises:
            AppError: 404 unknown workspace, 409 `branch_exists` or `branch_moved`, 502 `push_failed`,
                504 `push_timeout`.
        """
        name = await self._require_workspace(workspace_id)
        return await self._call(functools.partial(self._push, name, request))

    def _git(
        self,
        name: str,
        argv: Sequence[str],
        *,
        env: dict[str, str] | None = None,
        secret: str | None = None,
        ok: tuple[int, ...] = (0,),
    ) -> tuple[int, str]:
        try:
            outcome = self._runtime.exec_argv(
                name,
                _wrap_timeout(argv, GIT_TIMEOUT_S),
                stdin=None,
                env=env or {},
                timeout_s=GIT_TIMEOUT_S + 10,
                stdout_cap=EXEC_STDOUT_CAP,
                stderr_cap=EXEC_STDERR_CAP,
            )
        except ExecTimeout as exc:
            raise AppError(status_code=504, code="push_timeout", message="The push took too long") from exc
        if outcome.exit_code not in ok:
            stderr = _redact(outcome.stderr.decode("utf-8", "replace"), secret)
            raise AppError(
                status_code=502,
                code="push_failed",
                message="The branch could not be pushed",
                details={
                    "step": argv[argv.index("-C") + 2] if "-C" in argv else argv[0],
                    "stderr": stderr[-500:],
                },
            )
        return outcome.exit_code, _redact(outcome.stdout.decode("utf-8", "replace"), secret).strip()

    def _push(self, name: str, request: PushRequest) -> PushResult:
        token = request.token
        remote_env = _git_env(token, request.url)
        local_env = {
            "GIT_DIR": "/ws/work/.git",
            "GIT_WORK_TREE": "/ws/work",
            "GIT_INDEX_FILE": _PUSH_INDEX,
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_AUTHOR_NAME": request.author_name,
            "GIT_AUTHOR_EMAIL": request.author_email,
            "GIT_COMMITTER_NAME": request.author_name,
            "GIT_COMMITTER_EMAIL": request.author_email,
        }
        # PushRequest already refuses any other branch; checked again here because this is the one call that writes to
        # the remote, and a model built without validation (model_construct) must still not reach a base branch
        if not request.branch.startswith("aegis/") or ".." in request.branch:
            raise AppError(
                status_code=422, code="branch_not_allowed", message="Only aegis/ branches can be pushed"
            )
        ref = f"refs/heads/{request.branch}"
        local = functools.partial(self._git, name, env=local_env)
        remote = functools.partial(self._git, name, env=remote_env, secret=token)
        _, listing = remote([*_GIT_SAFE, "-C", "/ws/work", "ls-remote", "--heads", request.url, ref])
        remote_tip = listing.split()[0] if listing else None
        if remote_tip is None and request.expected_remote_head is not None:
            raise AppError(status_code=409, code="branch_moved", message="The branch is gone from the remote")
        if remote_tip is not None:
            # a tip we did not make (or a branch that already exists on a first publish) is never built on blindly
            if remote_tip != request.expected_remote_head:
                self._git(
                    name,
                    [*_GIT_SAFE, "-C", "/ws/work", "fetch", "--depth", "2", request.url, ref],
                    env=remote_env,
                    secret=token,
                )
                _, fetched = local([*_GIT_SAFE, "-C", "/ws/work", "rev-parse", "FETCH_HEAD^{tree}"])
                tree = self._tree(local, request)
                if fetched == tree:
                    # a publish that pushed and then failed before it was recorded: the tip is already ours
                    return PushResult(head_sha=remote_tip, changed=False)
                code = "branch_exists" if request.expected_remote_head is None else "branch_moved"
                raise AppError(
                    status_code=409, code=code, message="The remote branch is not the one this item published"
                )
            self._git(
                name,
                [*_GIT_SAFE, "-C", "/ws/work", "fetch", "--depth", "2", request.url, ref],
                env=remote_env,
                secret=token,
            )
        parent = remote_tip or request.base_commit
        tree = self._tree(local, request)
        _, parent_tree = local([*_GIT_SAFE, "-C", "/ws/work", "rev-parse", f"{parent}^{{tree}}"])
        if tree == parent_tree:
            if remote_tip is None:
                raise AppError(
                    status_code=422, code="empty_change", message="The files do not change the base"
                )
            return PushResult(head_sha=remote_tip, changed=False)
        _, commit = local(
            [*_GIT_SAFE, "-C", "/ws/work", "commit-tree", tree, "-p", parent, "-m", request.message]
        )
        # no `+` and no `--force`: a branch that moved meanwhile makes the push fail instead of being overwritten
        remote([*_GIT_SAFE, "-C", "/ws/work", "push", "--no-verify", request.url, f"{commit}:{ref}"])
        return PushResult(head_sha=commit, changed=True)

    def _tree(self, local: Callable[..., tuple[int, str]], request: PushRequest) -> str:
        """The tree of base plus the listed files, built in a scratch index (the work tree's own is not touched)."""
        local(["rm", "-f", _PUSH_INDEX])
        local([*_GIT_SAFE, "-C", "/ws/work", "read-tree", request.base_commit])
        local([*_GIT_SAFE, "-C", "/ws/work", "add", "-A", "--", *request.paths])
        _, tree = local([*_GIT_SAFE, "-C", "/ws/work", "write-tree"])
        return tree

    # ---- runs ---------------------------------------------------------------------------------

    async def start_run(self, workspace_id: uuid.UUID, request: RunRequest) -> str:
        """Start a snapshot, install and test run in a background thread and return its id.

        Raises:
            AppError: 404 unknown workspace, 422 `unknown_image` or `timeout_too_large`.
        """
        image = run_image(self._cfg.sandbox_images, request.image)
        if request.timeout_s > self._cfg.sandbox_run_timeout_max:
            raise AppError(
                status_code=422,
                code="timeout_too_large",
                message="timeout_s is above the limit",
                details={"max": self._cfg.sandbox_run_timeout_max},
            )
        await self._require_workspace(workspace_id)
        run = _Run(uuid.uuid4().hex, workspace_id, RunStatus(status="running", phase="snapshot"))
        with self._runs_lock:
            self._purge_runs()
            self._runs[run.run_id] = run
        threading.Thread(target=self._execute, args=(run, request, image), daemon=True).start()
        return run.run_id

    def get_run(self, run_id: str) -> RunStatus:
        """The status of a run held in memory.

        Raises:
            AppError: 404 `run_not_found` for an unknown or expired run.
        """
        with self._runs_lock:
            self._purge_runs()
            run = self._runs.get(run_id)
            if run is None:
                raise AppError(status_code=404, code="run_not_found", message="No such run")
            return run.status

    def _purge_runs(self) -> None:
        now = time.monotonic()
        expired = [
            run_id
            for run_id, run in self._runs.items()
            if run.finished_at is not None and now - run.finished_at > RUN_RETENTION_S
        ]
        for run_id in expired:
            del self._runs[run_id]

    def _update(self, run: _Run, **changes: object) -> None:
        if run.cancelled.is_set():
            raise _Cancelled
        with self._runs_lock:
            run.status = run.status.model_copy(update=changes)

    def _finish(self, run: _Run, **changes: object) -> None:
        """Mark the run finished; `phase` stays where the run stopped unless `changes` says otherwise."""
        with self._runs_lock:
            run.status = run.status.model_copy(update={"status": "finished", **changes})
            run.finished_at = time.monotonic()

    def _execute(self, run: _Run, request: RunRequest, image: str) -> None:
        try:
            outcome = self._steps(run, request, image)
        except _Cancelled:
            outcome = {"error": "the workspace was deleted"}
        except Exception as exc:  # a thread must always end in a finished status
            logger.error("run failed", extra={"context": {"run_id": run.run_id}}, exc_info=exc)
            outcome = {"error": "the run could not be carried out"}
        # clean up before reporting: a caller that sees `finished` can rely on the snapshot being gone
        self._cleanup(run)
        self._finish(run, **outcome)

    def _cleanup(self, run: _Run) -> None:
        # best effort and always: containers first, then the snapshot they mount
        try:
            for container in self._runtime.list_containers(specs.run_selector(run.run_id)):
                self._runtime.remove_container(container.name)
            for volume in self._runtime.list_volumes(specs.run_selector(run.run_id)):
                self._runtime.remove_volume(volume)
        except DockerError as exc:
            logger.error("run cleanup failed", extra={"context": {"run_id": run.run_id}}, exc_info=exc)

    def _steps(self, run: _Run, request: RunRequest, image: str) -> dict[str, object]:
        wid, rid = run.workspace_id, run.run_id
        self._snapshot(run, request.side)
        install_code: int | None = None
        if request.install:
            self._update(run, phase="install")
            spec = specs.deps_container(
                self._cfg, wid, rid, request.side, image, request.install, request.env
            )
            result, tail = self._run_one(run, spec, request.timeout_s)
            install_code = result.exit_code
            if result.timed_out or install_code != 0:
                return {
                    "phase": "install",
                    "install_exit_code": install_code,
                    "timed_out": result.timed_out,
                    "output_tail": tail,
                }
        self._update(run, phase="test", install_exit_code=install_code)
        result, tail = self._run_one(
            run,
            specs.run_container(wid, rid, request.side, image, request.test, request.env),
            request.timeout_s,
        )
        self._update(run, phase="collect")
        files = self._collect(run, request.result_globs)
        return {
            "phase": "done",
            "exit_code": result.exit_code,
            "timed_out": result.timed_out,
            "output_tail": tail,
            "result_files": files,
        }

    def _helper(self, run: _Run, spec: specs.ContainerSpec) -> None:
        if run.cancelled.is_set():
            raise _Cancelled
        self._runtime.start_container(spec)
        result = self._runtime.wait_container(spec.name, HELPER_TIMEOUT_S)
        if result.exit_code != 0:
            raise DockerError(f"helper {spec.name} failed")

    def _snapshot(self, run: _Run, side: str) -> None:
        self._update(run, phase="snapshot")
        self._runtime.create_volume(specs.snapshot_volume(run.workspace_id, run.run_id))
        self._helper(run, specs.snapshot_copy(run.workspace_id, run.run_id, self._workspace_image, side))

    def _run_one(self, run: _Run, spec: specs.ContainerSpec, timeout_s: int) -> tuple[WaitResult, str]:
        if run.cancelled.is_set():
            raise _Cancelled
        self._runtime.start_container(spec)
        result = self._runtime.wait_container(spec.name, timeout_s)
        return result, self._runtime.logs_tail(spec.name, OUTPUT_TAIL_CAP)

    def _collect(self, run: _Run, globs: list[str]) -> list[ResultFile]:
        if not globs:
            return []
        spec = specs.result_collector(run.workspace_id, run.run_id, self._workspace_image)
        if run.cancelled.is_set():
            raise _Cancelled
        self._runtime.start_container(spec)
        outcome = self._runtime.exec_argv(
            spec.name,
            specs.collect_command(globs, RESULT_FILES_MAX, RESULT_BYTES_MAX),
            stdin=None,
            env={},
            timeout_s=120,
            stdout_cap=_COLLECT_OUTPUT_CAP,
            stderr_cap=EXEC_STDERR_CAP,
        )
        if outcome.exit_code != 0:
            raise DockerError("collecting result files failed")
        return _result_files.validate_json(outcome.stdout)
