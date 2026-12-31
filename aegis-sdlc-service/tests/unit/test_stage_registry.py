from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from aegis_sdlc.agents.dev_qa.stage import TesterStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.pipeline.base import StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import Failed, PlanReady, parse_outcome, parse_signal
from aegis_sdlc.pipeline.registry import LIFECYCLE, StageRegistry, UnavailableStage, default_registry
from tests.fakes.sandbox import FakeSandboxClient


def _context(stage: Stage) -> StageContext:
    snapshot = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-1",
        diagnosis_id="DIAG-1",
        plan_id="PLAN-1",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check="check",
        reproducible=None,
        branch_name=None,
        pr_number=None,
        pr_url=None,
    )
    return StageContext(stage=stage, stage_run_id=uuid.uuid4(), attempt=1, round=0, work_item=snapshot)


async def test_the_production_registry_reports_every_stage_as_not_built(tmp_path: Path) -> None:
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )
    registry = default_registry(settings)

    for stage in LIFECYCLE:
        runner = registry.runner_for(stage)
        assert runner.stage == stage
        assert await runner.run(_context(stage)) == Failed(reason="stage_not_built")


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )


def test_the_sandbox_stages_are_real_once_there_is_a_sandbox_and_a_database(tmp_path: Path) -> None:
    fake = FakeSandboxClient()
    try:
        registry = default_registry(_settings(tmp_path), async_sessionmaker(), fake)
    finally:
        fake.close()

    real = {Stage.TESTER, Stage.SCANNER, Stage.PUBLISHER}
    assert isinstance(registry.runner_for(Stage.TESTER), TesterStage)
    for stage in LIFECYCLE:
        # the model stages wait for the Aegis client (a signing key or a loop), and the stages not built yet always wait
        assert isinstance(registry.runner_for(stage), UnavailableStage) == (stage not in real), stage


def test_every_built_stage_is_real_with_a_model_client_and_runs_on_the_one_shared_loop(
    tmp_path: Path,
) -> None:
    fake = FakeSandboxClient()
    try:
        registry = default_registry(_settings(tmp_path), async_sessionmaker(), fake, llm=object())  # type: ignore[arg-type]
    finally:
        fake.close()

    # the deployment check has no implementation yet, so it is the only placeholder
    unavailable = {s for s in LIFECYCLE if isinstance(registry.runner_for(s), UnavailableStage)}
    assert unavailable == {Stage.DEPLOY_CHECKER}
    loops = {
        id(registry.runner_for(s)._loop)  # type: ignore[attr-defined]
        for s in (Stage.PRE_QA, Stage.PLANNER, Stage.CODER, Stage.REVIEWER, Stage.POST_QA)
    }
    assert len(loops) == 1


def test_a_registry_needs_a_runner_for_every_stage() -> None:
    with pytest.raises(ValueError, match="no runner for stage"):
        StageRegistry({Stage.PLANNER: UnavailableStage(Stage.PLANNER)})


def test_outcomes_round_trip_through_json() -> None:
    outcome = PlanReady(plan="p", reproducible=False, reason="r")

    assert parse_outcome(outcome.model_dump(mode="json")) == outcome


def test_unknown_kinds_and_extra_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        parse_outcome({"kind": "teleported"})
    with pytest.raises(ValidationError):
        parse_signal('{"kind": "pr_merged", "by": "a", "extra": 1}')
    assert parse_signal('{"kind": "ci", "state": "red"}').kind == "ci"
