"""The only module that imports the `docker` SDK.

The SDK is synchronous and untyped, so it stays behind the typed `ContainerRuntime` protocol here;
callers in async code go through `anyio.to_thread`. Everything created comes from a `specs` object,
nothing from caller input.
"""

from __future__ import annotations

import socket
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

import docker  # type: ignore[import-untyped]
from docker.errors import DockerException, NotFound  # type: ignore[import-untyped]
from docker.types import LogConfig, Mount  # type: ignore[import-untyped]

from aegis_sdlc.sandbox.specs import LABEL_KIND, LABEL_WORKSPACE, ContainerSpec, NetworkSpec, VolumeSpec

_POLL_SECONDS = 0.25
_VOLUME_REMOVE_TRIES = 20
_FRAME_HEADER = 8
_STDOUT_STREAM = 1


class DockerError(Exception):
    """The Docker daemon refused or failed an operation, or is not reachable."""


class ExecTimeout(DockerError):
    """An exec did not finish within its deadline."""


@dataclass(frozen=True)
class ContainerInfo:
    """A container as the daemon reports it."""

    name: str
    workspace_id: uuid.UUID | None
    kind: str
    state: str
    created_at: datetime


@dataclass(frozen=True)
class WaitResult:
    """How a container ended; `exit_code` is None when it was killed for running too long."""

    exit_code: int | None
    timed_out: bool


@dataclass(frozen=True)
class ExecOutcome:
    """The result of one exec; each stream is cut at its cap."""

    exit_code: int
    stdout: bytes
    stderr: bytes


class ContainerRuntime(Protocol):
    """What sandboxd needs from Docker. `DockerRuntime` is the real one; tests use an in-memory fake."""

    def ping(self) -> None: ...
    def ensure_network(self, spec: NetworkSpec) -> None: ...
    def create_volume(self, spec: VolumeSpec) -> None: ...
    def remove_volume(self, name: str) -> None: ...
    def list_volumes(self, labels: Mapping[str, str]) -> list[str]: ...
    def start_container(self, spec: ContainerSpec) -> None: ...
    def container_info(self, name: str) -> ContainerInfo | None: ...
    def list_containers(self, labels: Mapping[str, str]) -> list[ContainerInfo]: ...
    def remove_container(self, name: str) -> None: ...
    def wait_container(self, name: str, timeout_s: int) -> WaitResult: ...
    def logs_tail(self, name: str, max_bytes: int) -> str: ...
    def exec_argv(
        self,
        name: str,
        argv: Sequence[str],
        *,
        stdin: bytes | None,
        env: Mapping[str, str],
        timeout_s: int,
        stdout_cap: int,
        stderr_cap: int,
    ) -> ExecOutcome: ...


def create_kwargs(spec: ContainerSpec) -> dict[str, object]:
    """Translate a spec into the SDK's `containers.create` arguments. No other argument is ever passed."""
    return {
        "image": spec.image,
        "name": spec.name,
        "entrypoint": list(spec.entrypoint),
        "command": list(spec.command) or None,
        "network_mode": spec.network_mode,
        "mounts": [
            Mount(target=m.target, source=m.volume, type="volume", read_only=m.read_only, no_copy=False)
            for m in spec.mounts
        ],
        "environment": dict(spec.environment),
        "labels": dict(spec.labels),
        "working_dir": spec.working_dir,
        "user": spec.user,
        "cap_drop": list(spec.cap_drop),
        "security_opt": list(spec.security_opt),
        "privileged": spec.privileged,
        "init": spec.init,
        "ipc_mode": spec.ipc_mode,
        "pids_limit": spec.pids_limit,
        "mem_limit": spec.mem_limit,
        "memswap_limit": spec.memswap_limit,
        "nano_cpus": spec.nano_cpus,
        "read_only": spec.read_only,
        "tmpfs": dict(spec.tmpfs),
        "log_config": LogConfig(type=LogConfig.types.JSON, config=dict(spec.log_options)),
    }


def _filters(labels: Mapping[str, str]) -> dict[str, list[str]]:
    return {"label": [f"{key}={value}" for key, value in labels.items()]}


def _parse_created(value: str) -> datetime:
    # the daemon prints nanoseconds, which fromisoformat rejects; whole seconds are enough here
    return datetime.fromisoformat(value[:19]).replace(tzinfo=UTC)


def _info(name: str, labels: Mapping[str, str], state: str, created: str) -> ContainerInfo:
    raw_workspace = labels.get(LABEL_WORKSPACE)
    try:
        workspace_id = uuid.UUID(raw_workspace) if raw_workspace else None
    except ValueError:
        workspace_id = None
    return ContainerInfo(
        name=name.lstrip("/"),
        workspace_id=workspace_id,
        kind=labels.get(LABEL_KIND, ""),
        state=state,
        created_at=_parse_created(created),
    )


def _read_exact(raw: socket.socket, size: int, deadline: float) -> bytes | None:
    """Read `size` bytes, or None if the stream ended first."""
    chunks = bytearray()
    while len(chunks) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ExecTimeout("the exec did not finish in time")
        raw.settimeout(remaining)
        try:
            chunk = raw.recv(size - len(chunks))
        except TimeoutError as exc:
            raise ExecTimeout("the exec did not finish in time") from exc
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def _read_streams(
    raw: socket.socket, deadline: float, stdout_cap: int, stderr_cap: int
) -> tuple[bytes, bytes]:
    out, err = bytearray(), bytearray()
    while (header := _read_exact(raw, _FRAME_HEADER, deadline)) is not None:
        payload = _read_exact(raw, int.from_bytes(header[4:], "big"), deadline)
        if payload is None:
            break
        target, cap = (out, stdout_cap) if header[0] == _STDOUT_STREAM else (err, stderr_cap)
        # keep reading past the cap so the process is never blocked on a full pipe
        target.extend(payload[: max(cap - len(target), 0)])
    return bytes(out), bytes(err)


def _send_stdin(raw: socket.socket, data: bytes) -> None:
    try:
        raw.sendall(data)
        raw.shutdown(socket.SHUT_WR)
    except OSError:
        return


class DockerRuntime:
    """`ContainerRuntime` over the Docker socket. Every SDK failure becomes a `DockerError`."""

    def __init__(self) -> None:
        try:
            self._client = docker.from_env()
        except DockerException as exc:
            raise DockerError("cannot configure the Docker client") from exc

    def ping(self) -> None:
        """Raise `DockerError` unless the daemon answers."""
        try:
            self._client.ping()
        except DockerException as exc:
            raise DockerError("the Docker daemon is not reachable") from exc

    def ensure_network(self, spec: NetworkSpec) -> None:
        """Create the network if it is missing; refuse one that exists but has a route out."""
        try:
            try:
                existing = self._client.networks.get(spec.name)
            except NotFound:
                self._client.networks.create(
                    spec.name, driver="bridge", internal=spec.internal, labels=dict(spec.labels)
                )
                return
            internal: bool = bool(existing.attrs.get("Internal"))
        except DockerException as exc:
            raise DockerError(f"cannot check network {spec.name}") from exc
        if spec.internal and not internal:
            raise DockerError(f"network {spec.name} exists but is not internal")

    def _ensure_image(self, reference: str) -> None:
        try:
            self._client.images.get(reference)
        except NotFound:
            try:
                self._client.images.pull(reference)
            except DockerException as exc:
                raise DockerError(f"image {reference} is not available") from exc
        except DockerException as exc:
            raise DockerError("cannot inspect images") from exc

    def create_volume(self, spec: VolumeSpec) -> None:
        """Create a labelled named volume; one that already exists is left as it is."""
        try:
            try:
                self._client.volumes.get(spec.name)
            except NotFound:
                self._client.volumes.create(name=spec.name, driver="local", labels=dict(spec.labels))
        except DockerException as exc:
            raise DockerError(f"cannot create volume {spec.name}") from exc

    def remove_volume(self, name: str) -> None:
        """Remove a volume; a missing one is fine."""
        for attempt in range(_VOLUME_REMOVE_TRIES):
            try:
                self._client.volumes.get(name).remove(force=True)
                return
            except NotFound:
                return
            except DockerException as exc:
                # a container that is still being removed holds its volumes for a moment longer
                if "in use" not in str(exc) or attempt == _VOLUME_REMOVE_TRIES - 1:
                    raise DockerError(f"cannot remove volume {name}") from exc
                time.sleep(_POLL_SECONDS * 2)

    def list_volumes(self, labels: Mapping[str, str]) -> list[str]:
        """Names of the volumes carrying all of `labels`."""
        try:
            found = self._client.volumes.list(filters=_filters(labels))
            return [str(volume.name) for volume in found]
        except DockerException as exc:
            raise DockerError("cannot list volumes") from exc

    def start_container(self, spec: ContainerSpec) -> None:
        """Create and start a container from a spec; a half-created one is removed."""
        self._ensure_image(spec.image)
        try:
            container = self._client.containers.create(**create_kwargs(spec))
        except DockerException as exc:
            raise DockerError(f"cannot create container {spec.name}") from exc
        try:
            container.start()
        except DockerException as exc:
            self.remove_container(spec.name)
            raise DockerError(f"cannot start container {spec.name}") from exc

    def container_info(self, name: str) -> ContainerInfo | None:
        """The named container, or None."""
        try:
            attrs = self._client.api.inspect_container(name)
        except NotFound:
            return None
        except DockerException as exc:
            raise DockerError(f"cannot inspect container {name}") from exc
        return _info(
            str(attrs["Name"]),
            attrs["Config"].get("Labels") or {},
            str(attrs["State"]["Status"]),
            str(attrs["Created"]),
        )

    def list_containers(self, labels: Mapping[str, str]) -> list[ContainerInfo]:
        """Containers (any state) carrying all of `labels`."""
        try:
            # the low-level call: `containers.list` inspects each one and fails if one vanishes meanwhile
            found = self._client.api.containers(all=True, filters=_filters(labels))
        except DockerException as exc:
            raise DockerError("cannot list containers") from exc
        return [
            _info(
                str(c["Names"][0]),
                c.get("Labels") or {},
                str(c["State"]),
                datetime.fromtimestamp(int(c["Created"]), UTC).isoformat(),
            )
            for c in found
        ]

    def remove_container(self, name: str) -> None:
        """Kill and remove a container; a missing one is fine."""
        try:
            self._client.containers.get(name).remove(force=True)
        except NotFound:
            return
        except DockerException as exc:
            if "already in progress" in str(exc):
                return
            raise DockerError(f"cannot remove container {name}") from exc

    def wait_container(self, name: str, timeout_s: int) -> WaitResult:
        """Wait for a container to exit; kill it if it is still running after `timeout_s`."""
        deadline = time.monotonic() + timeout_s
        try:
            container = self._client.containers.get(name)
            while True:
                container.reload()
                if container.status in ("exited", "dead"):
                    exit_code: int = int(container.attrs["State"]["ExitCode"])
                    return WaitResult(exit_code=exit_code, timed_out=False)
                if time.monotonic() >= deadline:
                    container.kill()
                    return WaitResult(exit_code=None, timed_out=True)
                time.sleep(_POLL_SECONDS)
        except DockerException as exc:
            raise DockerError(f"cannot wait for container {name}") from exc

    def logs_tail(self, name: str, max_bytes: int) -> str:
        """The last `max_bytes` of a container's combined output."""
        try:
            raw: bytes = self._client.containers.get(name).logs(stdout=True, stderr=True, tail=2000)
        except DockerException as exc:
            raise DockerError(f"cannot read logs of {name}") from exc
        return raw[-max_bytes:].decode("utf-8", "replace")

    def exec_argv(
        self,
        name: str,
        argv: Sequence[str],
        *,
        stdin: bytes | None,
        env: Mapping[str, str],
        timeout_s: int,
        stdout_cap: int,
        stderr_cap: int,
    ) -> ExecOutcome:
        """Run `argv` (never a shell string) in a running container.

        Args:
            name: Container name.
            argv: Program and arguments.
            stdin: Bytes to feed the process, or None for no stdin.
            env: Extra environment for this exec only.
            timeout_s: Backstop for reading the output; the caller wraps `argv` in `timeout` to kill it.
            stdout_cap: Bytes of stdout kept.
            stderr_cap: Bytes of stderr kept.

        Raises:
            ExecTimeout: The output did not end before `timeout_s`.
            DockerError: The container is missing or the daemon failed.
        """
        api = self._client.api
        try:
            exec_id: str = api.exec_create(
                name, list(argv), stdin=stdin is not None, tty=False, environment=dict(env) or None
            )["Id"]
            stream = api.exec_start(exec_id, socket=True, tty=False)
        except DockerException as exc:
            raise DockerError(f"cannot exec in {name}") from exc
        raw: socket.socket = getattr(stream, "_sock", stream)
        deadline = time.monotonic() + timeout_s
        if stdin is not None:
            # a thread, so a process that talks before it has read everything cannot deadlock us
            threading.Thread(target=_send_stdin, args=(raw, stdin), daemon=True).start()
        try:
            stdout, stderr = _read_streams(raw, deadline, stdout_cap, stderr_cap)
        finally:
            stream.close()
        return ExecOutcome(self._exit_code(exec_id, deadline), stdout, stderr)

    def _exit_code(self, exec_id: str, deadline: float) -> int:
        try:
            while True:
                state = self._client.api.exec_inspect(exec_id)
                if not state["Running"]:
                    code: int = int(state["ExitCode"])
                    return code
                if time.monotonic() >= deadline:
                    raise ExecTimeout("the exec did not finish in time")
                time.sleep(_POLL_SECONDS / 5)
        except DockerException as exc:
            raise DockerError("cannot inspect the exec") from exc
