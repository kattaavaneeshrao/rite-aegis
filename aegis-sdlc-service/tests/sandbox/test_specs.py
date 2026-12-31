"""Every spec function produces exactly the hardening the story lists."""

from __future__ import annotations

import uuid

import pytest

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.docker_ops import create_kwargs

WID = uuid.UUID("11111111-1111-1111-1111-111111111111")
RID = "abc123"


def _all(cfg: SandboxdSettings) -> list[specs.ContainerSpec]:
    return [
        specs.ws_container(cfg, WID, "img:1"),
        specs.deps_container(cfg, WID, RID, "work", "img:1", "pip install x", {"A": "1"}),
        specs.run_container(WID, RID, "work", "img:1", "pytest", {"A": "1"}),
        specs.deps_cache_init(WID, "work", "img:1"),
        specs.snapshot_copy(WID, RID, "img:1", "work"),
        specs.result_collector(WID, RID, "img:1"),
    ]


def test_every_kind_has_the_same_hardening(sandbox_settings: SandboxdSettings) -> None:
    for spec in _all(sandbox_settings):
        assert spec.user == "10001:10001"
        assert spec.cap_drop == ("ALL",)
        assert spec.security_opt == ("no-new-privileges:true",)
        assert spec.privileged is False
        assert spec.init is True
        assert spec.ipc_mode == "private"
        assert spec.pids_limit == 512
        assert spec.mem_limit == "3g"
        assert spec.memswap_limit == "3g"
        assert spec.nano_cpus == 2_000_000_000
        assert spec.read_only is True
        assert spec.tmpfs == {"/tmp": "rw,size=512m,mode=1777"}
        assert spec.labels["sdlc.managed"] == "true"
        assert spec.labels["sdlc.workspace"] == str(WID)
        assert spec.labels["sdlc.kind"] in {"ws", "deps", "run", "helper"}


def test_hardening_cannot_be_set_through_the_constructor() -> None:
    with pytest.raises(TypeError):
        specs.ContainerSpec(  # type: ignore[call-arg]
            name="x",
            image="i:1",
            entrypoint=("true",),
            command=(),
            network_mode="none",
            mounts=(),
            environment={},
            labels={},
            privileged=True,
        )


def test_ws_container(sandbox_settings: SandboxdSettings) -> None:
    spec = specs.ws_container(sandbox_settings, WID, "img:1")
    assert spec.name == f"sdlc-ws-{WID}"
    assert spec.network_mode == "sdlc-sb-ws"
    assert spec.mounts == (specs.VolumeMount(f"sdlc-ws-{WID}", "/ws"),)
    proxy = "http://sdlc-egress-ws:3128"
    assert spec.environment == {
        "HOME": "/ws/.home",
        "HTTP_PROXY": proxy,
        "HTTPS_PROXY": proxy,
        "http_proxy": proxy,
        "https_proxy": proxy,
        "GIT_TERMINAL_PROMPT": "0",
    }
    assert spec.entrypoint == ("sleep", "infinity")
    assert spec.labels["sdlc.kind"] == "ws"
    assert spec.working_dir == "/ws"


def test_deps_container(sandbox_settings: SandboxdSettings) -> None:
    spec = specs.deps_container(sandbox_settings, WID, RID, "work", "img:1", "pip install x", {"A": "1"})
    assert spec.network_mode == "sdlc-sb-deps"
    assert spec.entrypoint == ("sh", "-c")
    assert spec.command == ("pip install x",)
    assert spec.working_dir == "/src"
    assert spec.mounts == (
        specs.VolumeMount(f"sdlc-snap-{RID}", "/src"),
        specs.VolumeMount(f"sdlc-deps-work-{WID}", "/deps"),
    )
    env = spec.environment
    assert env["A"] == "1"
    assert env["HOME"] == "/deps/home"
    assert env["HTTPS_PROXY"] == "http://sdlc-egress-deps:3128"
    assert env["PIP_CACHE_DIR"] == "/deps/pip"
    assert env["npm_config_cache"] == "/deps/npm"
    assert env["MAVEN_OPTS"] == "-Dmaven.repo.local=/deps/m2"
    assert env["GRADLE_USER_HOME"] == "/deps/gradle"
    assert env["GOPATH"] == "/deps/go"
    assert env["GOMODCACHE"] == "/deps/go/mod"


def test_run_container_has_no_network_and_a_read_only_cache() -> None:
    spec = specs.run_container(WID, RID, "work", "img:1", "pytest", {"A": "1"})
    assert spec.network_mode == "none"
    assert spec.working_dir == "/src"
    assert spec.mounts == (
        specs.VolumeMount(f"sdlc-snap-{RID}", "/src"),
        specs.VolumeMount(f"sdlc-deps-work-{WID}", "/deps", read_only=True),
    )
    assert spec.environment["CI"] == "true"
    assert spec.environment["A"] == "1"
    assert not any("PROXY" in key.upper() for key in spec.environment)


def test_each_side_has_its_own_dependency_cache(sandbox_settings: SandboxdSettings) -> None:
    def cache(spec: specs.ContainerSpec) -> specs.VolumeMount:
        return next(mount for mount in spec.mounts if mount.target == "/deps")

    base_install = specs.deps_container(sandbox_settings, WID, RID, "base", "img:1", "true", {})
    work_install = specs.deps_container(sandbox_settings, WID, RID, "work", "img:1", "true", {})
    base_test = specs.run_container(WID, RID, "base", "img:1", "pytest", {})
    assert cache(base_install).volume == cache(base_test).volume == f"sdlc-deps-base-{WID}"
    assert cache(work_install).volume == f"sdlc-deps-work-{WID}"
    assert cache(base_install).volume != cache(work_install).volume


def test_constants_win_over_caller_environment(sandbox_settings: SandboxdSettings) -> None:
    spec = specs.deps_container(
        sandbox_settings, WID, RID, "work", "img:1", "true", {"HOME": "/evil", "GOPATH": "/x"}
    )
    assert spec.environment["HOME"] == "/deps/home"
    assert spec.environment["GOPATH"] == "/deps/go"


def test_helpers_have_no_network_and_minimal_mounts() -> None:
    copy = specs.snapshot_copy(WID, RID, "img:1", "base")
    assert copy.network_mode == "none"
    assert copy.mounts == (
        specs.VolumeMount(f"sdlc-ws-{WID}", "/ws", read_only=True),
        specs.VolumeMount(f"sdlc-snap-{RID}", "/src"),
    )
    assert copy.command[1] == "base"
    collector = specs.result_collector(WID, RID, "img:1")
    assert collector.mounts == (specs.VolumeMount(f"sdlc-snap-{RID}", "/src", read_only=True),)
    assert specs.deps_cache_init(WID, "work", "img:1").mounts == (
        specs.VolumeMount(f"sdlc-deps-work-{WID}", "/deps"),
    )
    assert collector.network_mode == "none"


def test_create_kwargs_pass_every_setting_and_nothing_else(sandbox_settings: SandboxdSettings) -> None:
    expected = {
        "image", "name", "entrypoint", "command", "network_mode", "mounts", "environment", "labels",
        "working_dir", "user", "cap_drop", "security_opt", "privileged", "init", "ipc_mode", "pids_limit", "mem_limit",
        "memswap_limit", "nano_cpus", "read_only", "tmpfs", "log_config",
    }  # fmt: skip
    for spec in _all(sandbox_settings):
        kwargs = create_kwargs(spec)
        assert set(kwargs) == expected
        assert kwargs["privileged"] is False
        assert kwargs["network_mode"] == spec.network_mode
        mounts = kwargs["mounts"]
        assert isinstance(mounts, list)
        assert all(m["Type"] == "volume" for m in mounts)


def test_names_and_selectors() -> None:
    assert specs.workspace_volume(WID).name == f"sdlc-ws-{WID}"
    assert specs.deps_volume(WID, "work").name == f"sdlc-deps-work-{WID}"
    snapshot = specs.snapshot_volume(WID, RID)
    assert snapshot.labels["sdlc.run"] == RID
    assert snapshot.labels["sdlc.workspace"] == str(WID)
    assert specs.workspace_selector(WID) == {"sdlc.managed": "true", "sdlc.workspace": str(WID)}
    assert specs.run_selector(RID) == {"sdlc.managed": "true", "sdlc.run": RID}


def test_networks_are_internal(sandbox_settings: SandboxdSettings) -> None:
    assert specs.ws_network(sandbox_settings).internal is True
    assert specs.deps_network(sandbox_settings).name == "sdlc-sb-deps"
    assert specs.deps_network(sandbox_settings).internal is True


def test_collect_command_is_argv() -> None:
    argv = specs.collect_command(["a/*.xml"], 200, 5)
    assert argv[:2] == ["python3", "-c"]
    assert argv[3:] == ['["a/*.xml"]', "200", "5"]
