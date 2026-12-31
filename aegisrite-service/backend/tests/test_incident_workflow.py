"""IncidentWorkflow paths in Core's time-skipping test environment, with fake activities.

The environment downloads and runs a local Core test server, so these run only when
AEGIS_WORKFLOW_TESTS=1 (set in CI). Activities are covered against PostgreSQL elsewhere.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.client import WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.solution.types import SolutionOutcome, SolutionRequest
from app.solution.workflow import SolutionWorkflow
from app.workflows import lifecycle
from app.workflows.incident import IncidentWorkflow
from app.workflows.types import (
    CloseIncidentRequest,
    CloseRequest,
    ConfirmIncidentRequest,
    ConfirmRequest,
    Detection,
    DiagnoseTimeoutRequest,
    IncidentRef,
    IncidentWorkflowInput,
    PlanRequest,
    ProposeRequest,
    ProposeResult,
    RepeatRequest,
    TakeManuallyRequest,
)
from tests.incident_helpers import detection

pytestmark = pytest.mark.skipif(
    os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
    reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's test server",
)

TASK_QUEUE = "ritesync.incidents"
WINDOW = 900
SHADOW = ProposeResult(recorded=True, outcome="SHADOW", check=4, reason="shadow", wait=None)


class FakeActivities:
    def __init__(self, decisions: list[ProposeResult] | None = None) -> None:
        self.decisions = list(decisions or [])
        self.created: list[str] = []
        self.repeats: list[str] = []
        self.proposals: list[int] = []
        self.requests: list[ProposeRequest] = []
        self.taken: list[TakeManuallyRequest] = []
        self.closed: list[CloseIncidentRequest] = []
        self.confirmed: list[ConfirmIncidentRequest] = []
        self.recorded_events: set[str] = set()
        self.solutions: list[SolutionRequest] = []
        # Aegis v2 B3: what Diagnose and Planning did, in order; how long Diagnose takes (real
        # seconds), and the budget Planning waits for it (the incident's `diagnose_seconds`).
        self.order: list[str] = []
        self.timeouts: list[DiagnoseTimeoutRequest] = []
        self.draft_seconds = 0.0
        self.diagnose_seconds = 0

    @activity.defn(name="create_incident")
    async def create_incident(self, first: Detection) -> IncidentRef:
        if first.event_id in self.recorded_events:
            return IncidentRef(incident_id=None, grouping_window_seconds=0)
        self.recorded_events.add(first.event_id)
        self.created.append(first.event_id)
        return IncidentRef(
            incident_id=str(uuid.uuid4()),
            grouping_window_seconds=WINDOW,
            suspected=first.suspected,
            diagnose_seconds=self.diagnose_seconds,
        )

    @activity.defn(name="record_repeat")
    async def record_repeat(self, request: RepeatRequest) -> bool:
        new = request.detection.event_id not in self.recorded_events
        self.recorded_events.add(request.detection.event_id)
        if new:
            self.repeats.append(request.detection.event_id)
        return new

    @activity.defn(name="propose_action")
    async def propose_action(self, request: ProposeRequest) -> ProposeResult:
        self.proposals.append(request.decision_seq)
        self.requests.append(request)
        self.order.append("planning")
        return self.decisions.pop(0) if self.decisions else SHADOW

    @activity.defn(name="confirm_incident")
    async def confirm_incident(self, request: ConfirmIncidentRequest) -> bool:
        self.confirmed.append(request)
        return True

    @activity.defn(name="close_incident")
    async def close_incident(self, request: CloseIncidentRequest) -> None:
        self.closed.append(request)

    @activity.defn(name="take_manually")
    async def take_manually(self, request: TakeManuallyRequest) -> bool:
        self.taken.append(request)
        return True

    @activity.defn(name="draft_solution")
    async def draft_solution(self, request: SolutionRequest) -> SolutionOutcome:
        self.solutions.append(request)
        self.order.append("diagnose started")
        if self.draft_seconds:
            await asyncio.sleep(self.draft_seconds)
        self.order.append("diagnose done")
        return SolutionOutcome(recorded=True, reason="drafted", version=1, source="agent")

    @activity.defn(name="record_diagnose_timeout")
    async def record_diagnose_timeout(self, request: DiagnoseTimeoutRequest) -> bool:
        self.timeouts.append(request)
        self.order.append("timed out")
        return True


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    environment = await WorkflowEnvironment.start_time_skipping()
    try:
        yield environment
    finally:
        await environment.shutdown()


async def start(
    env: WorkflowEnvironment, first: Detection
) -> WorkflowHandle[IncidentWorkflow, str]:
    return await env.client.start_workflow(
        IncidentWorkflow.run,
        IncidentWorkflowInput(),
        id=lifecycle.incident_workflow_id("RITESYNC", "LOCAL_STACK", "F01", first.entity),
        task_queue=TASK_QUEUE,
        start_signal="detection",
        start_signal_args=[first],
    )


@asynccontextmanager
async def worker(env: WorkflowEnvironment, fakes: FakeActivities) -> AsyncIterator[None]:
    async with (
        Worker(
            env.client,
            task_queue=TASK_QUEUE,
            workflows=[IncidentWorkflow],
            activities=[
                fakes.create_incident,
                fakes.record_repeat,
                fakes.propose_action,
                fakes.confirm_incident,
                fakes.close_incident,
                fakes.take_manually,
                fakes.record_diagnose_timeout,
            ],
        ),
        # The solution step, on its own queue (story 22, G25).
        Worker(
            env.client,
            task_queue=lifecycle.solutions_task_queue("RITESYNC"),
            workflows=[SolutionWorkflow],
            activities=[fakes.draft_solution],
        ),
    ):
        yield


async def test_quiet_window_closes_the_incident(env: WorkflowEnvironment) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        assert await handle.result() == "closed"
    assert len(fakes.created) == 1
    assert fakes.proposals == [1]
    [close] = fakes.closed
    assert close.close_reason == "fault_cleared"


async def test_a_repeat_restarts_the_quiet_window(env: WorkflowEnvironment) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        await env.sleep(timedelta(seconds=600))
        await handle.signal("detection", detection())
        await env.sleep(timedelta(seconds=500))  # past the first window, inside the new one
        assert fakes.closed == []
        assert await handle.result() == "closed"
    assert len(fakes.repeats) == 1
    assert len(fakes.created) == 1


async def test_a_user_can_close_the_incident(env: WorkflowEnvironment) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Fixed by DBA"),
        )
        assert await handle.result() == "closed"
    [close] = fakes.closed
    assert (close.close_reason, close.actor, close.reason) == (
        "closed_by_user",
        "operator@aegis.test",
        "Fixed by DBA",
    )


async def test_kill_switch_hold_waits_for_release_then_re_evaluates(
    env: WorkflowEnvironment,
) -> None:
    held = ProposeResult(
        recorded=True,
        outcome="HOLD",
        check=1,
        reason="killswitch",
        wait=lifecycle.WAIT_KILLSWITCH,
    )
    fakes = FakeActivities([held, SHADOW])
    async with worker(env, fakes):
        handle = await start(env, detection())
        await env.sleep(timedelta(seconds=30))
        assert fakes.proposals == [1]
        await handle.signal(lifecycle.WAIT_KILLSWITCH)
        await env.sleep(timedelta(seconds=5))
        assert fakes.proposals == [1, 2]
        assert await handle.result() == "closed"


async def test_unavailable_gate_is_retried_after_a_minute(env: WorkflowEnvironment) -> None:
    unavailable = ProposeResult(
        recorded=True,
        outcome="HOLD",
        check=0,
        reason="policy_unavailable",
        wait=lifecycle.WAIT_RETRY,
    )
    fakes = FakeActivities([unavailable, SHADOW])
    async with worker(env, fakes):
        handle = await start(env, detection())
        await env.sleep(timedelta(seconds=30))
        assert fakes.proposals == [1]
        await env.sleep(timedelta(seconds=45))
        assert fakes.proposals == [1, 2]
        assert await handle.result() == "closed"


async def test_a_redelivered_first_event_raises_nothing(env: WorkflowEnvironment) -> None:
    fakes = FakeActivities()
    first = detection()
    fakes.recorded_events.add(first.event_id)
    async with worker(env, fakes):
        handle = await start(env, first)
        assert await handle.result() == "already_recorded"
    assert fakes.proposals == []
    assert fakes.closed == []


# --- Suspected (story 11, G10) ---


async def test_a_suspected_incident_proposes_nothing_and_closes_when_quiet(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection(suspected=True))
        assert await handle.result() == "closed"
    assert fakes.proposals == []
    [close] = fakes.closed
    assert close.close_reason == "fault_cleared"


async def test_confirming_a_suspected_incident_asks_for_a_proposal(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection(suspected=True))
        await env.sleep(timedelta(seconds=60))
        assert fakes.proposals == []
        await handle.signal(
            "confirm", ConfirmRequest("operator@aegis.test", "user", "Seen it in Fusion")
        )
        assert await handle.result() == "closed"
    [confirm] = fakes.confirmed
    assert (confirm.actor, confirm.reason) == ("operator@aegis.test", "Seen it in Fusion")
    assert fakes.proposals == [1]


async def test_dismissing_a_suspected_incident_closes_it_as_dismissed(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection(suspected=True))
        await handle.signal(
            "dismiss", CloseRequest("operator@aegis.test", "user", "A test load, not a fault")
        )
        assert await handle.result() == "closed"
    [close] = fakes.closed
    assert (close.close_reason, close.reason) == ("dismissed", "A test load, not a fault")
    assert fakes.proposals == [] and fakes.confirmed == []


async def test_confirm_and_dismiss_mean_nothing_to_an_open_incident(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        await handle.signal("dismiss", CloseRequest("operator@aegis.test", "user", "no"))
        await handle.signal("confirm", ConfirmRequest("operator@aegis.test", "user", "yes"))
        assert await handle.result() == "closed"
    [close] = fakes.closed
    assert close.close_reason == "fault_cleared"
    assert fakes.confirmed == [] and fakes.proposals == [1]


# --- the solution step (story 22, decision G25) ------------------------------------------------


async def test_an_open_incident_gets_its_solution_drafted_beside_the_proposal(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        assert await handle.result() == "closed"
    [solution] = fakes.solutions
    assert solution.trigger == "opened"
    assert fakes.proposals == [1]


async def test_a_suspected_incident_gets_a_solution_only_once_confirmed(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection(suspected=True))
        await env.sleep(timedelta(minutes=1))
        assert fakes.solutions == []
        await handle.signal(
            "confirm",
            ConfirmRequest(actor="operator@aegis.test", actor_type="user", reason="It is real"),
        )
        assert await handle.result() == "closed"
    assert [s.trigger for s in fakes.solutions] == ["confirmed"]


async def test_whoever_confirms_a_suspected_incident_caused_its_proposal(
    env: WorkflowEnvironment,
) -> None:
    """G30: the person who confirmed it can't approve what it proposes."""
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection(suspected=True))
        await handle.signal(
            "confirm",
            ConfirmRequest(actor="operator2@aegis.test", actor_type="user", reason="Real"),
        )
        assert await handle.result() == "closed"
    [proposed] = fakes.requests
    assert (proposed.requested_by, proposed.caused_by, proposed.solution_version) == (
        "operator2@aegis.test",
        "confirmed",
        None,
    )


async def test_a_person_asking_for_the_solutions_plan_gets_a_new_proposal(
    env: WorkflowEnvironment,
) -> None:
    """Story 23's gap: the solution recommends an action; a person asks for it."""
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        await env.sleep(timedelta(minutes=1))
        await handle.signal(
            "propose_solution_plan",
            PlanRequest(
                actor="operator2@aegis.test", actor_type="user", version=1, reason="Re-queue it"
            ),
        )
        assert await handle.result() == "closed"
    assert fakes.proposals == [1, 2]
    first, asked = fakes.requests
    assert (first.solution_version, first.requested_by) == (None, None)
    assert (asked.solution_version, asked.requested_by, asked.reason) == (
        1,
        "operator2@aegis.test",
        "Re-queue it",
    )


async def test_an_incident_with_nothing_running_can_be_done_by_hand(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, detection())
        await handle.signal(
            "do_it_myself",
            CloseRequest(actor="ops@aegis.test", actor_type="user", reason="Quicker by hand"),
        )
        await env.sleep(timedelta(hours=2))
        assert fakes.closed == [] and len(fakes.taken) == 1
        await handle.signal(
            "manual_done",
            CloseRequest(actor="ops@aegis.test", actor_type="user", reason="Re-queued it"),
        )
        assert await handle.result() == "closed"
    [closed] = fakes.closed
    assert (closed.close_reason, closed.reason) == ("manual_fix", "Re-queued it")


# --- Diagnose first (Aegis v2 B3, patch "diagnose-first-v2") -----------------------------------


async def test_planning_waits_for_diagnose_on_every_incident(env: WorkflowEnvironment) -> None:
    fakes = FakeActivities()
    fakes.draft_seconds = 1.0
    async with worker(env, fakes):
        handle = await start(env, detection())
        assert await handle.result() == "closed"
    assert fakes.order == ["diagnose started", "diagnose done", "planning"]
    assert fakes.timeouts == []


async def test_planning_goes_ahead_when_diagnose_runs_out_of_budget(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    fakes.diagnose_seconds = 1
    fakes.draft_seconds = 3.0
    async with worker(env, fakes):
        handle = await start(env, detection())
        assert await handle.result() == "closed"
    # Diagnose is abandoned, not cancelled: it still finishes, after Planning went ahead.
    assert fakes.order[:3] == ["diagnose started", "timed out", "planning"]
    [timeout] = fakes.timeouts
    assert (timeout.trigger, timeout.waited_seconds) == ("opened", 1)
    assert fakes.proposals == [1]


async def test_a_confirmed_incident_waits_for_diagnose_before_its_proposal(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    fakes.draft_seconds = 1.0
    async with worker(env, fakes):
        handle = await start(env, detection(suspected=True))
        await env.sleep(timedelta(seconds=30))
        assert fakes.order == []
        await handle.signal(
            "confirm",
            ConfirmRequest(actor="operator@aegis.test", actor_type="user", reason="Looks real"),
        )
        assert await handle.result() == "closed"
    assert fakes.order == ["diagnose started", "diagnose done", "planning"]
