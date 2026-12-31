"""The Celery tasks, run eagerly against the real database."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from aegis_sdlc.core.config import get_settings
from aegis_sdlc.core.domain import Stage, StageRunStatus, WorkItemStatus
from aegis_sdlc.graph import runner as graph_runner
from aegis_sdlc.pipeline.outcomes import Cancel, CiResult, dump_signal
from aegis_sdlc.tasks import orchestrator as orchestrator_tasks
from tests.fakes.harness import Harness
from tests.fakes.stages import ScriptedStages
from tests.fakes.supervisor import V5Lead, V5Supervisor
from tests.support import RecordingDispatcher

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@pytest.fixture(autouse=True)
def task_environment(monkeypatch: pytest.MonkeyPatch, signing_key_file: Path) -> None:
    """Tasks read the environment, as a worker does; point it at this test's key."""
    monkeypatch.setenv("SDLC_SIGNING_KEY_FILE", str(signing_key_file))
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def rule_deciders(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tasks build the Supervisor and the Dev Lead on the model gateway; here they follow the default rules."""
    monkeypatch.setattr(
        graph_runner, "_deciders", lambda llm, settings, supervisor, lead: (V5Supervisor(), V5Lead())
    )


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> RecordingDispatcher:
    recording = RecordingDispatcher()
    monkeypatch.setattr(orchestrator_tasks, "CeleryDispatcher", lambda: recording)
    return recording


async def _admitted_run(harness: Harness) -> tuple[uuid.UUID, uuid.UUID]:
    item_id = await harness.accept()
    (run_id,) = await harness.admit()
    return item_id, run_id


async def test_stage_task_runs_the_registered_runner_and_dispatches_afterwards(
    harness: Harness, stages: ScriptedStages, recorder: RecordingDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        orchestrator_tasks, "default_registry", lambda settings, factory, sandbox, **_kw: stages.registry()
    )
    item_id, run_id = await _admitted_run(harness)

    result = await asyncio.to_thread(orchestrator_tasks.run_stage_task.apply, args=(str(run_id),))

    assert result.successful()
    assert result.result is True
    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING
    assert recorder.admits == 1
    assert [ctx.stage for ctx in stages.contexts] == [Stage.PRE_QA]


async def test_production_registry_fails_every_stage_as_not_built(
    harness: Harness, recorder: RecordingDispatcher
) -> None:
    item_id, run_id = await _admitted_run(harness)

    await asyncio.to_thread(orchestrator_tasks.run_stage_task.apply, args=(str(run_id),))

    item = await harness.item(item_id)
    assert (item.status, item.reason, item.reason_detail) == (
        WorkItemStatus.FAILED,
        "stage_failed",
        "pre_qa: stage_not_built",
    )
    (run,) = await harness.runs(item_id)
    assert run.status == StageRunStatus.FAILED
    assert len(recorder.deliveries) == 1


async def test_stage_task_ignores_a_run_that_already_started(
    harness: Harness, recorder: RecordingDispatcher
) -> None:
    _, run_id = await _admitted_run(harness)
    await asyncio.to_thread(orchestrator_tasks.run_stage_task.apply, args=(str(run_id),))
    sent_before = len(recorder.deliveries)

    again = await asyncio.to_thread(orchestrator_tasks.run_stage_task.apply, args=(str(run_id),))

    assert again.result is False
    assert len(recorder.deliveries) == sent_before


async def test_admit_task_starts_queued_items_and_dispatches_their_runs(
    harness: Harness, recorder: RecordingDispatcher
) -> None:
    item_id = await harness.accept()

    result = await asyncio.to_thread(orchestrator_tasks.admit_task.apply)

    assert result.result == 1
    (run,) = await harness.runs(item_id)
    assert recorder.stage_runs == [run.id]


async def test_signal_task_applies_the_signal(harness: Harness, recorder: RecordingDispatcher) -> None:
    item_id = await harness.accept()
    signal_json = dump_signal(Cancel(by="alice", reason="not needed"))

    result = await asyncio.to_thread(orchestrator_tasks.signal_task.apply, args=(str(item_id), signal_json))

    assert result.successful()
    assert (await harness.item(item_id)).status == WorkItemStatus.CANCELLED
    assert len(recorder.deliveries) == 1


async def test_tick_task_runs_the_checks_and_admits(harness: Harness, recorder: RecordingDispatcher) -> None:
    item_id = await harness.accept()

    result = await asyncio.to_thread(orchestrator_tasks.tick_task.apply)

    assert result.result == 1  # one item admitted
    assert (await harness.item(item_id)).status == WorkItemStatus.PRE_QA
    assert len(recorder.stage_runs) == 1


async def test_switched_off_the_graph_leaves_the_work_to_the_earlier_pipeline(
    harness: Harness, stages: ScriptedStages, recorder: RecordingDispatcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SDLC_ORCHESTRATOR", "pipeline")
    get_settings.cache_clear()
    monkeypatch.setattr(
        orchestrator_tasks, "default_registry", lambda settings, factory, sandbox, **_kw: stages.registry()
    )
    item_id, run_id = await _admitted_run(harness)

    result = await asyncio.to_thread(orchestrator_tasks.run_stage_task.apply, args=(str(run_id),))

    assert result.result is True
    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING
    decisions = await harness.decisions(item_id)
    # the v5 flow decided: no Supervisor, no graph
    assert "queue PLANNING" in decisions
    assert not any(d.startswith("supervisor:") for d in decisions)
    resumed = await asyncio.to_thread(orchestrator_tasks.resume_graph_task.apply, args=(str(item_id),))
    assert resumed.result is False


async def test_switched_off_a_signal_is_applied_at_once(harness: Harness) -> None:
    item_id = await harness.accept()
    await harness.drain()
    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN
    harness.settings = harness.settings.model_copy(update={"orchestrator": "pipeline"})
    harness.dispatcher.queue.clear()

    await harness.apply(item_id, CiResult(state="green"))

    assert (await harness.item(item_id)).status == WorkItemStatus.DONE
    assert len(harness.dispatcher.queue) == 0
