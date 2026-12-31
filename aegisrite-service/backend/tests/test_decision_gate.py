import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.schemas.gate import (
    SCHEMA_DIR,
    Decision,
    DecisionInput,
    GateAction,
    GateApproval,
    GateCounters,
    GateKillswitch,
    GateLimits,
    TimeWindow,
    json_schemas,
)
from app.services.decision_gate import DECIDE_PATH, DecisionGate


def gate_input(**changes: Any) -> DecisionInput:
    fields: dict[str, Any] = {
        "now": datetime(2026, 10, 20, 9, 14, 3, tzinfo=UTC),
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "entity": "STG_O2C_ORDERS",
        "rule": "F01",
        "agent": "planning",
        "tier": "auto",
        "env_mode": "shadow",
        "action": GateAction(id="A01", enabled=True, entity_count=1),
        "approval": GateApproval(present=False),
        "killswitch": GateKillswitch(on=False, unreadable=False),
        "agent_pauses": [],
        "holds": [],
        "forced_shadow": [],
        "allow_list": ["A01"],
        "limits": GateLimits(),
        "counters": GateCounters(actions_last_hour=0),
    }
    return DecisionInput(**(fields | changes))


def gate_answering(handler: Any) -> DecisionGate:
    return DecisionGate(
        base_url="http://opa.test", timeout_seconds=1, transport=httpx.MockTransport(handler)
    )


SHADOW_RESULT = {
    "outcome": "SHADOW",
    "check": 4,
    "reason": "shadow",
    "would_be": {"outcome": "RUN", "check": 10, "reason": "all_checks_passed"},
    "policy_version": "2026.10.1",
}


async def test_the_gate_receives_the_input_and_its_answer_is_returned() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"result": SHADOW_RESULT})

    decision = await gate_answering(handler).decide(gate_input())

    assert seen["path"] == DECIDE_PATH
    assert seen["body"]["input"]["now"] == "2026-10-20T09:14:03Z"
    assert seen["body"]["input"]["limits"] == {
        "per_hour": None,
        "per_action_entities": None,
        "windows": [],
        "freezes": [],
    }
    assert decision.outcome == "SHADOW"
    assert decision.would_be is not None
    assert decision.would_be.outcome == "RUN"
    assert decision.policy_version == "2026.10.1"


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _timeout,
        _refused,
        lambda request: httpx.Response(500, json={"code": "internal_error"}),
        lambda request: httpx.Response(200, json={}),
        lambda request: httpx.Response(200, text="not json"),
        lambda request: httpx.Response(200, json={"result": {"outcome": "MAYBE", "check": 1}}),
        lambda request: httpx.Response(
            200, json={"result": {"outcome": "SHADOW", "check": 4, "reason": "shadow"}}
        ),
    ],
    ids=["timeout", "refused", "500", "undefined", "not-json", "bad-outcome", "shadow-no-would-be"],
)
async def test_every_gate_failure_holds(handler: Any) -> None:
    decision = await gate_answering(handler).decide(gate_input())
    assert decision.outcome == "HOLD"
    assert decision.check == 0
    assert decision.reason == "policy_unavailable"


def test_input_rejects_loose_types_and_bad_windows() -> None:
    with pytest.raises(ValidationError):
        GateKillswitch(on="false", unreadable=False)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        GateAction(id="A01", enabled=True, entity_count=0)
    with pytest.raises(ValidationError):
        TimeWindow(days=[2], start="11:00", end="10:00")
    with pytest.raises(ValidationError):
        TimeWindow(days=[8], start="09:00", end="10:00")
    with pytest.raises(ValidationError):
        gate_input(tier="manual")


def test_decision_requires_would_be_exactly_in_shadow() -> None:
    with pytest.raises(ValidationError):
        Decision.model_validate({**SHADOW_RESULT, "outcome": "RUN", "check": 10})
    with pytest.raises(ValidationError):
        Decision.model_validate({"outcome": "SHADOW", "check": 4, "reason": "shadow"})
    assert Decision.model_validate(SHADOW_RESULT).would_be is not None


def test_committed_json_schemas_match_the_models() -> None:
    for name, schema in json_schemas().items():
        committed = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
        assert committed == schema, f"{name} is stale: run `python -m app.schemas.gate`"
