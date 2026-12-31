"""Without a person, only the rule's own plan, filled from the incident, may run (SEC-A fix 2)."""

from types import SimpleNamespace
from typing import Any

from app.services.plans import PlanStep, plan_is_rule_bound, step_is_rule_bound


def _rule(**changes: Any) -> Any:
    fields: dict[str, Any] = {
        "action_plan": None,
        "action_code": "A01",
        "action_parameters": {"table": "{entity}"},
        "detection": None,
    }
    return SimpleNamespace(**(fields | changes))


def _incident() -> Any:
    return SimpleNamespace(
        entity="STG_O2C_ORDERS",
        product="RITESYNC",
        environment="LOCAL_STACK",
        rule_id="F01",
        title="t",
        summary="s",
        diagnostic_pack=None,
    )


def test_the_rules_own_step_is_bound() -> None:
    step = PlanStep("A01", {"table": "STG_O2C_ORDERS"})
    assert plan_is_rule_bound(_rule(), _incident(), [step])
    assert step_is_rule_bound(_rule(), _incident(), 0, "A01", {"table": "STG_O2C_ORDERS"})


def test_another_action_is_not_bound() -> None:
    assert not plan_is_rule_bound(
        _rule(), _incident(), [PlanStep("A02", {"table": "STG_O2C_ORDERS"})]
    )
    assert not step_is_rule_bound(_rule(), _incident(), 0, "A02", {"table": "STG_O2C_ORDERS"})


def test_another_target_is_not_bound() -> None:
    assert not plan_is_rule_bound(
        _rule(), _incident(), [PlanStep("A01", {"table": "PROD_CUSTOMERS"})]
    )
    assert not step_is_rule_bound(_rule(), _incident(), 0, "A01", {"table": "PROD_CUSTOMERS"})


def test_an_extra_step_or_parameter_is_not_bound() -> None:
    own = PlanStep("A01", {"table": "STG_O2C_ORDERS"})
    assert not plan_is_rule_bound(_rule(), _incident(), [own, own])
    assert not plan_is_rule_bound(
        _rule(), _incident(), [PlanStep("A01", {"table": "STG_O2C_ORDERS", "all": "true"})]
    )
    assert not step_is_rule_bound(_rule(), _incident(), 1, "A01", {"table": "STG_O2C_ORDERS"})


def test_no_rule_or_an_unfillable_rule_is_not_bound() -> None:
    step = PlanStep("A01", {"table": "STG_O2C_ORDERS"})
    assert not plan_is_rule_bound(None, _incident(), [step])
    unfillable = _rule(action_parameters={"table": "{missing_value}"})
    assert not plan_is_rule_bound(unfillable, _incident(), [step])
