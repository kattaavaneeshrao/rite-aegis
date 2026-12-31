"""DetectionWorkflow paths in Core's time-skipping test environment, with fake activities.

Like the incident workflow tests, these run only when AEGIS_WORKFLOW_TESTS=1 (set in CI). The
activities are covered against PostgreSQL in test_detection_activities.py.
"""

import asyncio
import os
from collections.abc import AsyncGenerator
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.client import WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.detection.types import (
    AgentVerdict,
    CandidateRef,
    DecideRequest,
    DecisionResult,
    DetectionInput,
)
from app.detection.workflow import DetectionWorkflow
from app.workflows import lifecycle

pytestmark = pytest.mark.skipif(
    os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
    reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's test server",
)

TASK_QUEUE = lifecycle.detection_task_queue("RITESYNC")
GROUP = "anomaly:ritesync-loader:1"


def ref(n: int) -> CandidateRef:
    return CandidateRef(f"01JA9Z00000000000000000{n:03d}", "RITESYNC", "LOCAL_STACK", GROUP)


class FakeActivities:
    def __init__(self, classify: str = "not deployed", apply_failures: int = 0) -> None:
        self.classify = classify  # "not deployed", "fail" or "slow"
        self.apply_failures = apply_failures
        self.decided: list[DecideRequest] = []
        self.apply_attempts = 0

    @activity.defn(name="classify_candidate")
    async def classify_candidate(self, ref: CandidateRef) -> AgentVerdict:
        if self.classify == "fail":
            raise RuntimeError("model endpoint refused the connection")
        if self.classify == "slow":
            await asyncio.sleep(5)  # past the 1 s agent timeout these tests use
        return AgentVerdict(available=False, reason="not deployed")

    @activity.defn(name="apply_decision")
    async def apply_decision(self, request: DecideRequest) -> DecisionResult:
        self.apply_attempts += 1
        if self.apply_attempts <= self.apply_failures:
            raise RuntimeError("database unavailable")
        self.decided.append(request)
        return DecisionResult("pending", "fallback", "waiting")


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    environment = await WorkflowEnvironment.start_time_skipping()
    try:
        yield environment
    finally:
        await environment.shutdown()


async def start(
    env: WorkflowEnvironment, first: CandidateRef
) -> WorkflowHandle[DetectionWorkflow, str]:
    return await env.client.start_workflow(
        DetectionWorkflow.run,
        DetectionInput(product="RITESYNC", idle_seconds=600, agent_timeout_seconds=1),
        id=lifecycle.detection_workflow_id("RITESYNC", "LOCAL_STACK", GROUP),
        task_queue=TASK_QUEUE,
        start_signal="candidate",
        start_signal_args=[first],
    )


def worker(env: WorkflowEnvironment, fakes: FakeActivities) -> Worker:
    return Worker(
        env.client,
        task_queue=TASK_QUEUE,
        workflows=[DetectionWorkflow],
        activities=[fakes.classify_candidate, fakes.apply_decision],
    )


async def test_the_fallback_decides_while_the_agent_is_not_deployed(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, ref(1))
        assert await handle.result() == "decided 1"  # then idle for 600 s, and done
    [decision] = fakes.decided
    assert decision.candidate == ref(1)
    assert decision.verdict == AgentVerdict(available=False, reason="not deployed")


@pytest.mark.parametrize("behaviour", ["fail", "slow"])
async def test_a_failing_or_slow_agent_leaves_it_to_the_fallback(
    env: WorkflowEnvironment, behaviour: str
) -> None:
    fakes = FakeActivities(classify=behaviour)
    async with worker(env, fakes):
        handle = await start(env, ref(1))
        assert await handle.result() == "decided 1"
    [decision] = fakes.decided
    assert decision.verdict == AgentVerdict(available=False, reason="slow or unavailable")


async def test_candidates_of_one_group_are_decided_in_order_in_one_workflow(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities()
    async with worker(env, fakes):
        handle = await start(env, ref(1))
        await handle.signal("candidate", ref(2))
        await env.sleep(timedelta(seconds=300))  # inside the idle window
        await handle.signal("candidate", ref(3))
        assert await handle.result() == "decided 3"
    assert [d.candidate for d in fakes.decided] == [ref(1), ref(2), ref(3)]


async def test_recording_a_decision_is_retried_until_it_succeeds(
    env: WorkflowEnvironment,
) -> None:
    fakes = FakeActivities(apply_failures=3)
    async with worker(env, fakes):
        handle = await start(env, ref(1))
        assert await handle.result() == "decided 1"
    assert fakes.apply_attempts == 4
    assert [d.candidate for d in fakes.decided] == [ref(1)]
