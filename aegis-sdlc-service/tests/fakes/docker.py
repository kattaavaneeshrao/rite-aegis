"""An in-memory `ContainerRuntime`: records what sandboxd asks for and answers from scripts."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aegis_sdlc.sandbox.docker_ops import ContainerInfo, DockerError, ExecOutcome, WaitResult
from aegis_sdlc.sandbox.specs import LABEL_KIND, LABEL_WORKSPACE, ContainerSpec, NetworkSpec, VolumeSpec

type ExecHandler = Callable[[str, Sequence[str], bytes | None, Mapping[str, str]], ExecOutcome]


def ok(stdout: str = "", exit_code: int = 0) -> ExecOutcome:
    return ExecOutcome(exit_code, stdout.encode(), b"")


def _succeed(name: str, argv: Sequence[str], stdin: bytes | None, env: Mapping[str, str]) -> ExecOutcome:
    return ok()


@dataclass
class FakeRuntime:
    """Containers and volumes in dictionaries; `exec_handler` and `wait_results` script the answers."""

    networks: dict[str, bool] = field(default_factory=dict)
    volumes: dict[str, Mapping[str, str]] = field(default_factory=dict)
    containers: dict[str, ContainerSpec] = field(default_factory=dict)
    started: list[ContainerSpec] = field(default_factory=list)
    execs: list[tuple[str, list[str], bytes | None, dict[str, str]]] = field(default_factory=list)
    exec_handler: ExecHandler = _succeed
    # container name prefix -> how it ends; anything else exits 0
    wait_results: dict[str, WaitResult] = field(default_factory=dict)
    logs: str = ""
    fail_start_for: str | None = None
    unreachable: bool = False

    def ping(self) -> None:
        if self.unreachable:
            raise DockerError("the Docker daemon is not reachable")

    def ensure_network(self, spec: NetworkSpec) -> None:
        if self.networks.setdefault(spec.name, spec.internal) is not spec.internal:
            raise DockerError(f"network {spec.name} exists but is not internal")

    def create_volume(self, spec: VolumeSpec) -> None:
        self.volumes.setdefault(spec.name, dict(spec.labels))

    def remove_volume(self, name: str) -> None:
        self.volumes.pop(name, None)

    def list_volumes(self, labels: Mapping[str, str]) -> list[str]:
        return [name for name, have in list(self.volumes.items()) if labels.items() <= have.items()]

    def start_container(self, spec: ContainerSpec) -> None:
        if spec.name in self.containers:
            raise DockerError(f"container {spec.name} exists")
        if self.fail_start_for and spec.name.startswith(self.fail_start_for):
            raise DockerError("cannot start")
        self.containers[spec.name] = spec
        self.started.append(spec)

    def _info(self, spec: ContainerSpec) -> ContainerInfo:
        raw = spec.labels.get(LABEL_WORKSPACE)
        return ContainerInfo(
            name=spec.name,
            workspace_id=uuid.UUID(raw) if raw else None,
            kind=spec.labels.get(LABEL_KIND, ""),
            state="running" if spec.entrypoint[0] == "sleep" else "exited",
            created_at=datetime(2025, 1, 1, tzinfo=UTC),
        )

    def container_info(self, name: str) -> ContainerInfo | None:
        spec = self.containers.get(name)
        return None if spec is None else self._info(spec)

    def list_containers(self, labels: Mapping[str, str]) -> list[ContainerInfo]:
        return [self._info(s) for s in list(self.containers.values()) if labels.items() <= s.labels.items()]

    def remove_container(self, name: str) -> None:
        self.containers.pop(name, None)

    def wait_container(self, name: str, timeout_s: int) -> WaitResult:
        for prefix, result in self.wait_results.items():
            if name.startswith(prefix):
                return result
        return WaitResult(exit_code=0, timed_out=False)

    def logs_tail(self, name: str, max_bytes: int) -> str:
        return self.logs[-max_bytes:]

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
        if name not in self.containers:
            raise DockerError(f"no container {name}")
        self.execs.append((name, list(argv), stdin, dict(env)))
        return self.exec_handler(name, argv, stdin, env)


def collected(files: list[dict[str, str]]) -> ExecOutcome:
    """The collector's answer: a JSON list of `{path, content}`."""
    return ok(json.dumps(files))
