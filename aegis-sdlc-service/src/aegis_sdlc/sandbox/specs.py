"""The container, volume and network specs. Nothing else in the service builds one.

Every hardening setting is a field the constructor cannot set (`init=False`), so a caller of these
functions chooses only the image, argv, caller-filtered environment and the names; it cannot choose
mounts, privileges, networks or users.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from aegis_sdlc.core.config import SandboxdSettings

type Kind = Literal["ws", "deps", "run", "helper"]
type Side = Literal["base", "work"]

# Each side has its own dependency cache: an install for the changed code must not be able to
# change what the untouched code's baseline run sees, or a regression could pass as "already failing".
SIDES: tuple[Side, ...] = ("base", "work")

USER = "10001:10001"
TMPFS = {"/tmp": "rw,size=512m,mode=1777"}  # noqa: S108 the container's own tmpfs
LOG_OPTIONS = {"max-size": "10m", "max-file": "1"}

LABEL_MANAGED = "sdlc.managed"
LABEL_WORKSPACE = "sdlc.workspace"
LABEL_KIND = "sdlc.kind"
LABEL_RUN = "sdlc.run"

WS_ROOT = "/ws"
SRC = "/src"
DEPS = "/deps"

CACHE_ENV = {
    "PIP_CACHE_DIR": "/deps/pip",
    "npm_config_cache": "/deps/npm",
    "MAVEN_OPTS": "-Dmaven.repo.local=/deps/m2",
    "GRADLE_USER_HOME": "/deps/gradle",
    "GOPATH": "/deps/go",
    "GOMODCACHE": "/deps/go/mod",
}


@dataclass(frozen=True)
class VolumeMount:
    """A named volume mounted into a container. Bind mounts do not exist in this model."""

    volume: str
    target: str
    read_only: bool = False


@dataclass(frozen=True)
class ContainerSpec:
    """Everything needed to create one sandbox container."""

    name: str
    image: str
    entrypoint: tuple[str, ...]
    command: tuple[str, ...]
    network_mode: str
    mounts: tuple[VolumeMount, ...]
    environment: Mapping[str, str]
    labels: Mapping[str, str]
    # where commands start: the tree they work on, so `pytest` or `mvn test` need no `cd`
    working_dir: str = "/"
    user: str = field(default=USER, init=False)
    cap_drop: tuple[str, ...] = field(default=("ALL",), init=False)
    security_opt: tuple[str, ...] = field(default=("no-new-privileges:true",), init=False)
    privileged: bool = field(default=False, init=False)
    init: bool = field(default=True, init=False)
    ipc_mode: str = field(default="private", init=False)
    pids_limit: int = field(default=512, init=False)
    mem_limit: str = field(default="3g", init=False)
    # same as mem_limit: no swap, so a runaway process cannot thrash the host's disk
    memswap_limit: str = field(default="3g", init=False)
    nano_cpus: int = field(default=2_000_000_000, init=False)
    read_only: bool = field(default=True, init=False)
    tmpfs: Mapping[str, str] = field(default_factory=lambda: dict(TMPFS), init=False)
    log_options: Mapping[str, str] = field(default_factory=lambda: dict(LOG_OPTIONS), init=False)


@dataclass(frozen=True)
class VolumeSpec:
    """A labelled named volume."""

    name: str
    labels: Mapping[str, str]


@dataclass(frozen=True)
class NetworkSpec:
    """A network that must have no route out."""

    name: str
    internal: bool
    labels: Mapping[str, str]


# ---- names and labels -------------------------------------------------------------------------


def ws_container_name(workspace_id: uuid.UUID) -> str:
    """Name of the workspace container."""
    return f"sdlc-ws-{workspace_id}"


def _labels(workspace_id: uuid.UUID, kind: str, run_id: str | None = None) -> dict[str, str]:
    labels = {LABEL_MANAGED: "true", LABEL_WORKSPACE: str(workspace_id), LABEL_KIND: kind}
    if run_id is not None:
        labels[LABEL_RUN] = run_id
    return labels


def workspace_selector(workspace_id: uuid.UUID) -> dict[str, str]:
    """Label filter that matches everything belonging to one workspace."""
    return {LABEL_MANAGED: "true", LABEL_WORKSPACE: str(workspace_id)}


def run_selector(run_id: str) -> dict[str, str]:
    """Label filter that matches everything belonging to one run."""
    return {LABEL_MANAGED: "true", LABEL_RUN: run_id}


# ---- networks and volumes ---------------------------------------------------------------------


def ws_network(cfg: SandboxdSettings) -> NetworkSpec:
    """The internal network the workspace containers and their proxy share."""
    return NetworkSpec(cfg.sandbox_ws_network, internal=True, labels={LABEL_MANAGED: "true"})


def deps_network(cfg: SandboxdSettings) -> NetworkSpec:
    """The internal network the deps containers and their proxy share."""
    return NetworkSpec(cfg.sandbox_deps_network, internal=True, labels={LABEL_MANAGED: "true"})


def workspace_volume(workspace_id: uuid.UUID) -> VolumeSpec:
    """The volume holding `/ws` (the clone)."""
    return VolumeSpec(f"sdlc-ws-{workspace_id}", _labels(workspace_id, "workspace-volume"))


def deps_volume(workspace_id: uuid.UUID, side: Side) -> VolumeSpec:
    """One side's dependency cache, kept until the workspace is deleted."""
    return VolumeSpec(f"sdlc-deps-{side}-{workspace_id}", _labels(workspace_id, "deps-cache"))


def snapshot_volume(workspace_id: uuid.UUID, run_id: str) -> VolumeSpec:
    """The copy of one side of the workspace a run works on; removed when the run ends."""
    return VolumeSpec(f"sdlc-snap-{run_id}", _labels(workspace_id, "snapshot", run_id))


# ---- containers -------------------------------------------------------------------------------


def _proxy_env(proxy: str) -> dict[str, str]:
    return {
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "http_proxy": proxy,
        "https_proxy": proxy,
    }


def _merged(caller: Mapping[str, str], constants: Mapping[str, str]) -> dict[str, str]:
    # constants last: a caller key can never override a proxy, cache or home setting
    return {**caller, **constants}


def ws_container(cfg: SandboxdSettings, workspace_id: uuid.UUID, image: str) -> ContainerSpec:
    """The workspace container: the clone's volume, GitHub only through the `ws` proxy."""
    return ContainerSpec(
        name=ws_container_name(workspace_id),
        image=image,
        entrypoint=("sleep", "infinity"),
        command=(),
        network_mode=cfg.sandbox_ws_network,
        mounts=(VolumeMount(workspace_volume(workspace_id).name, WS_ROOT),),
        environment={
            "HOME": "/ws/.home",
            **_proxy_env(cfg.sandbox_ws_proxy),
            "GIT_TERMINAL_PROMPT": "0",
        },
        labels=_labels(workspace_id, "ws"),
        working_dir=WS_ROOT,
    )


def deps_container(
    cfg: SandboxdSettings,
    workspace_id: uuid.UUID,
    run_id: str,
    side: Side,
    image: str,
    script: str,
    caller_env: Mapping[str, str],
) -> ContainerSpec:
    """Runs an install command on the snapshot: package mirrors only, no credentials."""
    return ContainerSpec(
        name=f"sdlc-deps-run-{run_id}",
        image=image,
        entrypoint=("sh", "-c"),
        command=(script,),
        network_mode=cfg.sandbox_deps_network,
        mounts=(
            VolumeMount(snapshot_volume(workspace_id, run_id).name, SRC),
            VolumeMount(deps_volume(workspace_id, side).name, DEPS),
        ),
        environment=_merged(
            caller_env, {"HOME": "/deps/home", **_proxy_env(cfg.sandbox_deps_proxy), **CACHE_ENV}
        ),
        labels=_labels(workspace_id, "deps", run_id),
        working_dir=SRC,
    )


def run_container(
    workspace_id: uuid.UUID,
    run_id: str,
    side: Side,
    image: str,
    script: str,
    caller_env: Mapping[str, str],
) -> ContainerSpec:
    """Runs the build and tests on the snapshot: no network at all, the dependency cache read-only."""
    return ContainerSpec(
        name=f"sdlc-run-{run_id}",
        image=image,
        entrypoint=("sh", "-c"),
        command=(script,),
        network_mode="none",
        mounts=(
            VolumeMount(snapshot_volume(workspace_id, run_id).name, SRC),
            VolumeMount(deps_volume(workspace_id, side).name, DEPS, read_only=True),
        ),
        environment=_merged(caller_env, {"HOME": "/tmp", "CI": "true", **CACHE_ENV}),  # noqa: S108
        labels=_labels(workspace_id, "run", run_id),
        working_dir=SRC,
    )


def _helper(
    name: str,
    workspace_id: uuid.UUID,
    run_id: str | None,
    image: str,
    entrypoint: tuple[str, ...],
    command: tuple[str, ...],
    mounts: tuple[VolumeMount, ...],
) -> ContainerSpec:
    return ContainerSpec(
        name=name,
        image=image,
        entrypoint=entrypoint,
        command=command,
        network_mode="none",
        mounts=mounts,
        environment={},
        labels=_labels(workspace_id, "helper", run_id),
    )


def deps_cache_init(workspace_id: uuid.UUID, side: Side, image: str) -> ContainerSpec:
    """Mounts an empty deps cache once so Docker copies the image's `/deps` (owner 10001) into it."""
    return _helper(
        f"sdlc-init-{side}-{workspace_id}",
        workspace_id,
        None,
        image,
        ("true",),
        (),
        (VolumeMount(deps_volume(workspace_id, side).name, DEPS),),
    )


_COPY_SCRIPT = """
import shutil, sys
side = sys.argv[1]
def skip(directory, names):
    top = directory == "/ws/" + side
    return [n for n in names if n == ".git" or (top and n == ".sdlc")]
shutil.copytree("/ws/" + side, "/src", symlinks=True, ignore=skip, dirs_exist_ok=True)
"""

_COLLECT_SCRIPT = """
import base64, glob, json, os, sys
globs = json.loads(sys.argv[1])
max_files, max_bytes = int(sys.argv[2]), int(sys.argv[3])
files, seen, total = [], set(), 0
for pattern in globs:
    for path in sorted(glob.glob(pattern, root_dir="/src", recursive=True)):
        full = os.path.join("/src", path)
        real = os.path.realpath(full)
        if path in seen or os.path.islink(full) or not os.path.isfile(real) or not real.startswith("/src/"):
            continue
        size = os.path.getsize(real)
        if len(files) >= max_files or total + size > max_bytes:
            continue
        seen.add(path)
        total += size
        with open(real, "rb") as handle:
            data = handle.read()
        if path.endswith(".png"):
            files.append({"path": path, "content": base64.b64encode(data).decode(), "encoding": "base64"})
        else:
            files.append({"path": path, "content": data.decode("utf-8", "replace")})
print(json.dumps(files))
"""


def snapshot_copy(workspace_id: uuid.UUID, run_id: str, image: str, side: str) -> ContainerSpec:
    """Copies `/ws/<side>` (read-only) into the snapshot, leaving out `.git` and `.sdlc`."""
    return _helper(
        f"sdlc-copy-{run_id}",
        workspace_id,
        run_id,
        image,
        ("python3", "-c"),
        (_COPY_SCRIPT, side),
        (
            VolumeMount(workspace_volume(workspace_id).name, WS_ROOT, read_only=True),
            VolumeMount(snapshot_volume(workspace_id, run_id).name, SRC),
        ),
    )


def result_collector(workspace_id: uuid.UUID, run_id: str, image: str) -> ContainerSpec:
    """Stays alive with the snapshot read-only so result files can be read by `collect_command`."""
    return _helper(
        f"sdlc-collect-{run_id}",
        workspace_id,
        run_id,
        image,
        ("sleep", "infinity"),
        (),
        (VolumeMount(snapshot_volume(workspace_id, run_id).name, SRC, read_only=True),),
    )


def collect_command(globs: list[str], max_files: int, max_bytes: int) -> list[str]:
    """The argv, run in the collector, that prints the matching files as a JSON list."""
    return ["python3", "-c", _COLLECT_SCRIPT, json.dumps(globs), str(max_files), str(max_bytes)]
