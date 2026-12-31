"""A rule's fix as a plan, filled from the incident, and the gate's answer for it (story 21,
decision G22). Against RiteSync's real catalog, without a database."""

import uuid
from typing import Any

import pytest

from app.models.catalog import Action, Rule
from app.models.incident import Incident
from app.schemas.gate import Decision, GateResult, Outcome
from app.services.packs import PACKS_DIR, read_pack
from app.services.plans import (
    PlanError,
    PlanStep,
    check_parameters,
    combine,
    describe,
    resolve_plan,
)

PACK = read_pack(PACKS_DIR / "ritesync")
XDM_LINE = (
    "Error While Creating the Data Model: PublicReportServiceImpl::executeCreateObject Failure: "
    "due to object [/~svc/ConverRiteTest/2404_0.xdm] already exists."
)


def rule(code: str) -> Rule:
    [found] = [r for r in PACK.rules if r["code"] == code]
    return Rule(**{k: v for k, v in found.items() if k in Rule.__table__.columns})


def action(code: str) -> Action:
    [found] = [a for a in PACK.actions if a["code"] == code]
    return Action(**{k: v for k, v in found.items() if k in Action.__table__.columns})


def incident(
    rule_code: str, lines: list[str] | None = None, entity: str = "PO_HEADERS_ALL"
) -> Incident:
    return Incident(
        id=uuid.uuid4(),
        rule_id=rule_code,
        product="RITESYNC",
        environment="LOCAL_STACK",
        entity=entity,
        diagnostic_pack={"evidence": [{"line": line} for line in lines or []]},
    )


def test_f04s_plan_takes_the_leftover_object_from_the_error_line() -> None:
    steps = resolve_plan(rule("F04"), incident("F04", ["INFO starting", XDM_LINE]))
    assert steps == [
        PlanStep("A02", {"table": "PO_HEADERS_ALL", "object": "2404_0.xdm"}),
        PlanStep("A03", {"table": "PO_HEADERS_ALL"}),
    ]
    for step in steps:
        check_parameters(step, action(step.code))
    shown = [describe(step, action(step.code))["preview"] for step in steps]
    assert shown == [
        "Delete 2404_0.xdm from the ConverRite folder of the BI Publisher catalog for "
        "PO_HEADERS_ALL",
        "Run an initial (full) load of PO_HEADERS_ALL",
    ]


def test_without_the_line_the_plan_cant_be_filled() -> None:
    with pytest.raises(PlanError) as error:
        resolve_plan(rule("F04"), incident("F04", ["no object named here"]))
    assert error.value.reason == "missing_parameters"
    assert "xdm_object" in str(error.value)


def test_the_object_is_also_read_from_the_summary_when_the_evidence_lines_were_cut() -> None:
    found = incident("F04", ["INFO the error line was cut short"])
    found.summary = XDM_LINE
    steps = resolve_plan(rule("F04"), found)
    assert steps[0] == PlanStep("A02", {"table": "PO_HEADERS_ALL", "object": "2404_0.xdm"})


def test_a_one_action_rule_is_a_one_step_plan() -> None:
    [step] = resolve_plan(rule("F01"), incident("F01", entity="INV_SUPPLY"))
    assert step == PlanStep("A01", {"table": "INV_SUPPLY"})


def test_f05_asks_for_an_incremental_load() -> None:
    [step] = resolve_plan(rule("F05"), incident("F05", entity="WMS_ORDERS"))
    assert step.parameters == {"table": "WMS_ORDERS", "load_type": "IncrementalLoad"}


def test_parameters_the_action_refuses_are_caught_before_proposing() -> None:
    bad = PlanStep("A02", {"table": "T", "object": "/~svc/not-a-data-model.txt"})
    with pytest.raises(PlanError) as error:
        check_parameters(bad, action("A02"))
    assert error.value.reason == "invalid_parameters"


def gate(outcome: str, check: int = 0, reason: str = "r", **kw: Any) -> Decision:
    return Decision(outcome=outcome, check=check, reason=reason, **kw)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("steps", "expected"),
    [
        ([gate("RUN"), gate("RUN")], ("RUN", 0)),
        ([gate("RUN"), gate("NEEDS_APPROVAL", 7)], ("NEEDS_APPROVAL", 7)),
        # A step no approval can release (not on the allow-list) is stricter than one it can.
        ([gate("NEEDS_APPROVAL", 7), gate("NEEDS_APPROVAL", 5)], ("NEEDS_APPROVAL", 5)),
        ([gate("NEEDS_APPROVAL", 7), gate("NO_ACTION")], ("NO_ACTION", 0)),
        ([gate("RUN"), gate("HOLD", 1, "killswitch")], ("HOLD", 1)),
    ],
)
def test_the_plan_takes_its_strictest_steps_answer(
    steps: list[Decision], expected: tuple[str, int]
) -> None:
    combined = combine(steps)
    assert (combined.outcome, combined.check) == expected


def test_in_shadow_the_would_be_answers_combine() -> None:
    def shadow(outcome: Outcome, check: int) -> Decision:
        return gate(
            "SHADOW",
            4,
            "shadow_mode",
            would_be=GateResult(outcome=outcome, check=check, reason="w"),
        )

    combined = combine([shadow("RUN", 0), shadow("NEEDS_APPROVAL", 7)])
    assert combined.outcome == "SHADOW"
    assert combined.would_be is not None
    assert (combined.would_be.outcome, combined.would_be.check) == ("NEEDS_APPROVAL", 7)
