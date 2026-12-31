"""Which stages are real, per settings: the publisher host rule and the unavailable stand-in."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.ext.asyncio import async_sessionmaker

from aegis_sdlc.agents.pull_request.stage import PublisherStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.code_hosts.port import (
    LocalMergeRequestHost,
    MergeRequestHost,
    MergeRequestRef,
    MergeRequestSpec,
)
from aegis_sdlc.pipeline.registry import LIFECYCLE, StageRegistry, UnavailableStage, default_registry
from tests.fakes.sandbox import FakeSandboxClient


def _settings(tmp_path: Path, env: str) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env=env,
        aegis_base_url="https://aegis.test",
    )


def _registry(tmp_path: Path, env: str, host: MergeRequestHost | None = None) -> StageRegistry:
    fake = FakeSandboxClient()
    try:
        return default_registry(_settings(tmp_path, env), async_sessionmaker(), fake, merge_requests=host)
    finally:
        fake.close()


def test_the_lifecycle_lists_every_stage_once_in_order() -> None:
    assert LIFECYCLE == (
        Stage.PRE_QA,
        Stage.PLANNER,
        Stage.CODER,
        Stage.TESTER,
        Stage.SCANNER,
        Stage.REVIEWER,
        Stage.PUBLISHER,
        Stage.DEPLOY_CHECKER,
        Stage.POST_QA,
    )
    assert len(set(LIFECYCLE)) == len(LIFECYCLE)
    assert Stage.QA not in LIFECYCLE


def test_production_without_a_host_keeps_the_publisher_unavailable(tmp_path: Path) -> None:
    registry = _registry(tmp_path, "production")

    assert isinstance(registry.runner_for(Stage.PUBLISHER), UnavailableStage)


def test_production_with_a_host_has_a_real_publisher(tmp_path: Path) -> None:
    class Host:
        async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
            raise AssertionError("not called")

    registry = _registry(tmp_path, "production", Host())

    assert isinstance(registry.runner_for(Stage.PUBLISHER), PublisherStage)


def test_a_test_environment_gets_the_local_host(tmp_path: Path) -> None:
    publisher = _registry(tmp_path, "test").runner_for(Stage.PUBLISHER)

    assert isinstance(publisher, PublisherStage)
    assert isinstance(publisher._host, LocalMergeRequestHost)


def test_without_a_sandbox_nothing_is_real(tmp_path: Path) -> None:
    registry = default_registry(_settings(tmp_path, "test"), async_sessionmaker())

    assert all(isinstance(registry.runner_for(s), UnavailableStage) for s in LIFECYCLE)


def test_without_a_model_client_the_agent_stages_stay_unavailable(tmp_path: Path) -> None:
    registry = _registry(tmp_path, "test")

    for stage in (Stage.PRE_QA, Stage.PLANNER, Stage.CODER, Stage.REVIEWER, Stage.POST_QA):
        assert isinstance(registry.runner_for(stage), UnavailableStage)
    assert not isinstance(registry.runner_for(Stage.SCANNER), UnavailableStage)
