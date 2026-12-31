"""Test doubles for Core and OPA, so tests run without either.

- `RecordingStarter` stands in for starting an incident workflow.
- `oracle_gate()` is a DecisionGate whose "OPA" is the independent oracle in
  policies/tools/generate_matrix.py, so activity tests get real gate semantics.
- `run_activity()` runs an activity outside Core, as a given workflow run.
"""

import dataclasses
import importlib.util
import json
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar

import httpx
from temporalio.testing import ActivityEnvironment

from app.services.decision_gate import DecisionGate
from app.workflows.types import Detection

ORACLE_PATH = Path(__file__).resolve().parents[2] / "policies" / "tools" / "generate_matrix.py"
TEST_POLICY_VERSION = "test-oracle"

T = TypeVar("T")


class RecordingStarter:
    """Records each incident-workflow start instead of calling Core."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, str, Detection]] = []

    async def __call__(self, workflow_id: str, task_queue: str, detection: Detection) -> None:
        if self.fail:
            raise ConnectionError("Core is down")
        self.calls.append((workflow_id, task_queue, detection))


def _load_oracle() -> ModuleType:
    spec = importlib.util.spec_from_file_location("gate_oracle", ORACLE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ORACLE = _load_oracle()


class OracleGate:
    """A DecisionGate backed by the oracle. `inputs` records what the gate was asked."""

    def __init__(self) -> None:
        self.inputs: list[dict[str, Any]] = []
        self.gate = DecisionGate(
            base_url="http://opa.test", timeout_seconds=1, transport=httpx.MockTransport(self._opa)
        )

    def _opa(self, request: httpx.Request) -> httpx.Response:
        gate_input = json.loads(request.content)["input"]
        self.inputs.append(gate_input)
        result = dict(ORACLE.decide(gate_input))
        if result["check"] != 0:
            result["policy_version"] = TEST_POLICY_VERSION
        return httpx.Response(200, json={"result": result})


def unreachable_gate() -> DecisionGate:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("OPA is down", request=request)

    return DecisionGate(
        base_url="http://opa.test", timeout_seconds=1, transport=httpx.MockTransport(refuse)
    )


async def run_activity(
    fn: Callable[..., Any],
    *args: Any,
    workflow_id: str = "incident:test",
    workflow_run_id: str = "run-1",
) -> Any:
    env = ActivityEnvironment()
    env.info = dataclasses.replace(
        env.info, workflow_id=workflow_id, workflow_run_id=workflow_run_id
    )
    return await env.run(fn, *args)
