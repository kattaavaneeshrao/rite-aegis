"""The work item's graph on the real database, around Pre QA: the stage run, the Supervisor's decisions written on the
item, a question that pauses the graph until a person answers, the model being unavailable before and after the agent
ran, and a signal that arrives while the graph is busy.

The checkpointer is the real PostgreSQL one (psycopg) on the test database.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa

from aegis_sdlc.core.domain import Stage, StageRunStatus, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.graph.runner import MODEL_RETRY_SECONDS, resume_graph, run_graph_for_stage
from aegis_sdlc.models.tables import InboxSignal, Question
from aegis_sdlc.pipeline.outcomes import Answer, NeedsInfo, NotReproduced, Reproduced
from aegis_sdlc.repositories import inbox
from aegis_sdlc.supervisor.agent import Decided, SupervisorUnavailable, SupervisorView
from aegis_sdlc.supervisor.decision import SupervisorDecision
from tests.agent_helpers import ScriptedLLM
from tests.fakes.harness import Harness
from tests.fakes.supervisor import ScriptedSupervisor, ask, finish, run, wait

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

CODE = Reproduced(cause="code", evidence="500 on /total", summary="the total fails")


async def _pre_qa_run(harness: Harness) -> tuple[uuid.UUID, uuid.UUID]:
    """Accept an item and admit it into Pre QA; returns the item and its dispatched Pre QA run."""
    item_id = await harness.accept()
    await harness.admit()
    item = await harness.item(item_id)
    assert item.status == WorkItemStatus.PRE_QA
    assert item.current_stage_run_id is not None
    return item_id, item.current_stage_run_id


async def _run_graph(harness: Harness, stage_run_id: uuid.UUID, supervisor: object) -> bool:
    return await run_graph_for_stage(
        harness.factory,
        stage_run_id=stage_run_id,
        registry=harness.stages.registry(),
        llm=ScriptedLLM([]),
        settings=harness.settings,
        dispatcher=harness.dispatcher,
        supervisor=supervisor,  # type: ignore[arg-type]
    )


async def _wake(harness: Harness, item_id: uuid.UUID, supervisor: ScriptedSupervisor) -> bool:
    return await resume_graph(
        harness.factory,
        work_item_id=item_id,
        llm=ScriptedLLM([]),
        settings=harness.settings,
        dispatcher=harness.dispatcher,
        supervisor=supervisor,
    )


async def test_the_supervisor_sends_a_reproduced_item_to_the_planner(harness: Harness) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): CODE}
    item_id, run_id = await _pre_qa_run(harness)

    assert await _run_graph(harness, run_id, ScriptedSupervisor([run("pre_qa"), run("planner", rule="R2")]))

    item = await harness.item(item_id)
    assert (item.status, item.next_status, item.reproducible) == (
        WorkItemStatus.PRE_QA,
        WorkItemStatus.PLANNING,
        True,
    )
    [pre_qa] = await harness.runs(item_id)
    assert pre_qa.status == StageRunStatus.SUCCEEDED
    assert pre_qa.result is not None and pre_qa.result["kind"] == "reproduced"
    decisions = await harness.decisions(item_id)
    assert "supervisor: run pre_qa" in decisions
    assert "supervisor: queue PLANNING" in decisions
    # a second delivery of the same run does nothing
    assert not await _run_graph(harness, run_id, ScriptedSupervisor([]))


async def test_the_supervisor_can_end_the_item(harness: Harness) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): NotReproduced(reason="the total is right")}
    item_id, run_id = await _pre_qa_run(harness)

    await _run_graph(harness, run_id, ScriptedSupervisor([run("pre_qa"), finish("not_reproducible")]))

    item = await harness.item(item_id)
    assert item.status == WorkItemStatus.NOT_REPRODUCIBLE
    assert ("not_reproducible", {"reason": "the total is right"}) in await harness.events(item_id)


async def test_an_end_without_its_evidence_is_refused_and_nothing_is_written(harness: Harness) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): CODE}
    item_id, run_id = await _pre_qa_run(harness)

    # Pre QA reproduced the problem: ending it as not reproducible (or resolved) has no evidence
    await _run_graph(harness, run_id, ScriptedSupervisor([run("pre_qa"), finish("not_reproducible")]))

    item = await harness.item(item_id)
    assert (item.status, item.next_status) == (WorkItemStatus.PRE_QA, None)
    assert "not_reproducible" not in [kind for kind, _ in await harness.events(item_id)]
    assert "waiting for the decider's model" in await harness.decisions(item_id)
    assert item.decider_waiting_since is not None


async def test_a_question_waits_for_a_person_and_the_answer_wakes_the_graph(harness: Harness) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): [NeedsInfo(question="Which tenant?"), CODE]}
    item_id, run_id = await _pre_qa_run(harness)

    await _run_graph(harness, run_id, ScriptedSupervisor([run("pre_qa"), ask("Which tenant?")]))
    item = await harness.item(item_id)
    assert item.status == WorkItemStatus.NEEDS_INFO
    assert "needs_info" in [event_type for event_type, _ in await harness.events(item_id)]

    async with harness.factory() as session:
        question = await session.scalar(sa.select(Question).where(Question.work_item_id == item_id))
    assert question is not None and question.question == "Which tenant?"

    # the answer is recorded and kept for the graph, and the graph is woken
    harness.dispatcher.queue.clear()
    await harness.apply(item_id, Answer(question_id=str(question.id), text="acme", answered_by="bob"))
    assert len(harness.dispatcher.queue) == 1
    harness.dispatcher.queue.clear()
    supervisor = ScriptedSupervisor([run("pre_qa", "the tenant is acme", rule="R23")])
    assert await _wake(harness, item_id, supervisor)
    assert supervisor.views[0].answer == "acme"
    async with harness.factory() as session:
        taken = await session.scalar(
            sa.select(InboxSignal.taken_at).where(InboxSignal.work_item_id == item_id)
        )
    assert taken is not None

    await harness.admit()
    item = await harness.item(item_id)
    assert item.status == WorkItemStatus.PRE_QA and item.current_stage_run_id is not None
    await _run_graph(harness, item.current_stage_run_id, ScriptedSupervisor([run("planner", rule="R2")]))

    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING
    second = harness.stages.runs_of(Stage.PRE_QA)[-1]
    assert second.guidance == "the tenant is acme"


async def test_no_model_before_the_agent_ran_sends_the_run_again(harness: Harness) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): CODE}
    item_id, run_id = await _pre_qa_run(harness)

    await _run_graph(harness, run_id, ScriptedSupervisor([SupervisorUnavailable("no model")]))

    [pre_qa] = await harness.runs(item_id)
    assert pre_qa.status == StageRunStatus.DISPATCHED
    assert harness.stages.runs_of(Stage.PRE_QA) == []
    assert "waiting for the decider's model" in await harness.decisions(item_id)
    assert harness.dispatcher.delayed_resumes == []

    # the tick sends the run again: the Supervisor decides, and Pre QA runs in it
    await _run_graph(harness, run_id, ScriptedSupervisor([run("pre_qa"), run("planner", rule="R2")]))
    assert len(harness.stages.runs_of(Stage.PRE_QA)) == 1
    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING


async def test_no_model_after_the_agent_ran_keeps_its_result_and_wakes_the_graph_later(
    harness: Harness,
) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): CODE}
    item_id, run_id = await _pre_qa_run(harness)

    await _run_graph(harness, run_id, ScriptedSupervisor([run("pre_qa"), SupervisorUnavailable("no model")]))

    # the run is finished with Pre QA's result, never executed twice
    [pre_qa] = await harness.runs(item_id)
    assert pre_qa.status == StageRunStatus.SUCCEEDED
    assert pre_qa.result is not None and pre_qa.result["kind"] == "reproduced"
    assert "waiting for the decider's model" in await harness.decisions(item_id)
    assert "step" in [event_type for event_type, _ in await harness.events(item_id)]
    assert harness.dispatcher.delayed_resumes == [(item_id, MODEL_RETRY_SECONDS)]

    # the wake-up continues at the Supervisor
    assert await _wake(harness, item_id, ScriptedSupervisor([run("planner", rule="R2")]))
    assert len(harness.stages.runs_of(Stage.PRE_QA)) == 1
    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING


@dataclass
class _SignalWhileDeciding:
    """A Supervisor during whose second decision a CI result arrives (the wake-up would find the item locked)."""

    harness: Harness
    item_id: uuid.UUID
    views: list[SupervisorView] = field(default_factory=list)

    async def decide(self, view: SupervisorView) -> Decided:
        self.views.append(view)
        script: list[dict[str, JsonValue]] = [run("pre_qa"), wait("ci"), finish("failed", "CI is red")]
        decision = script[len(self.views) - 1]
        if len(self.views) == 2:
            async with self.harness.factory() as session, session.begin():
                signal: dict[str, JsonValue] = {
                    "kind": "ci",
                    "state": "red",
                    "detail": "boom",
                    "head_sha": None,
                }
                await inbox.keep(session, self.item_id, signal, datetime.now(UTC))
        return Decided(
            SupervisorDecision.model_validate(decision), rules_sha256="sha", contract_label="supervisor.v2"
        )


async def test_a_signal_that_arrives_while_the_graph_is_busy_is_taken_before_it_lets_go(
    harness: Harness,
) -> None:
    harness.stages.script = {(Stage.PRE_QA, 0): CODE}
    item_id, run_id = await _pre_qa_run(harness)
    supervisor = _SignalWhileDeciding(harness, item_id)

    await _run_graph(harness, run_id, supervisor)

    # it decided to wait, found the CI result already there, and decided again
    assert len(supervisor.views) == 3
    signal = supervisor.views[2].results[-1].get("signal")
    assert isinstance(signal, dict) and signal.get("kind") == "ci"
    assert (await harness.item(item_id)).status == WorkItemStatus.FAILED
