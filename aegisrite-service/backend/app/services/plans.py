"""A rule's fix as a plan of steps, filled from the incident (story 21, decision G22).

A catalog fault's `action_plan` is an ordered list of actions, e.g. F04: A02 (remove the
leftover data model) then A03 (initial load). A rule with a single `action` is a one-step plan.
Each step's parameters are filled from the incident:
- `{entity}`, `{product}`, `{environment}`, `{rule}`;
- the named groups of the rule's own pattern, from the first evidence line it matches, e.g.
  F04's `{xdm_object}` is the `.xdm` file name in the "already exists" line.

The gate decides each step and the plan takes the strictest answer (`combine`), so one
approval covers the whole plan.
"""

import re
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator

from app.models.catalog import Action, Rule
from app.models.incident import Incident
from app.schemas.gate import Decision, GateResult
from app.services.packs import PLACEHOLDER, render_preview
from app.workflows.lifecycle import APPROVABLE_CHECKS


class PlanError(ValueError):
    """The plan can't be filled or checked; `reason` is the decision's reason."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


@dataclass(frozen=True)
class PlanStep:
    code: str
    parameters: dict[str, str]


def plan_templates(rule: Rule) -> list[dict[str, Any]]:
    """The rule's steps with their parameter templates; empty when it proposes nothing."""
    if rule.action_plan:
        return [dict(step) for step in rule.action_plan]
    if rule.action_code:
        return [{"code": rule.action_code, "parameters": dict(rule.action_parameters or {})}]
    return []


def evidence_values(detection: dict[str, Any] | None, lines: list[str]) -> dict[str, str]:
    """The named groups of the rule's pattern, from the first evidence line it matches."""
    regex = ((detection or {}).get("match") or {}).get("message_regex")
    if not regex:
        return {}
    pattern = re.compile(regex)
    for line in lines:
        found = pattern.search(line)
        if found:
            return {k: v for k, v in found.groupdict().items() if v and k != "entity_id"}
    return {}


def evidence_lines(incident: Incident) -> list[str]:
    evidence = (incident.diagnostic_pack or {}).get("evidence")
    if not isinstance(evidence, list):
        return []
    return [str(item.get("line", "")) for item in evidence if isinstance(item, dict)]


def resolve_plan(rule: Rule, incident: Incident) -> list[PlanStep]:
    """Fill each step's parameters. Raises PlanError when a value isn't in the incident."""
    # The evidence lines first; the title and summary repeat the text when a line was cut.
    lines = evidence_lines(incident) + [t for t in (incident.title, incident.summary) if t]
    values = {
        "entity": incident.entity,
        "product": incident.product,
        "environment": incident.environment,
        "rule": incident.rule_id,
        **evidence_values(rule.detection, lines),
    }
    steps: list[PlanStep] = []
    for template in plan_templates(rule):
        parameters: dict[str, str] = {}
        for name, text in (template.get("parameters") or {}).items():
            missing = [p for p in PLACEHOLDER.findall(str(text)) if p not in values]
            if missing:
                raise PlanError(
                    "missing_parameters",
                    f"{template['code']}.{name}: "
                    f"no {', '.join(missing)} in the incident's evidence",
                )
            parameters[name] = PLACEHOLDER.sub(lambda m: values[m.group(1)], str(text))
        steps.append(PlanStep(code=str(template["code"]), parameters=parameters))
    return steps


def plan_is_rule_bound(rule: Rule | None, incident: Incident, steps: list[PlanStep]) -> bool:
    """Whether the steps are exactly the rule's own plan for this incident: the rule's actions,
    with every parameter (the target included) filled from the incident's own entity and
    evidence, not taken from a model's answer. Only such a plan may run without a person."""
    if rule is None:
        return False
    try:
        expected = resolve_plan(rule, incident)
    except PlanError:
        return False
    return [(s.code, s.parameters) for s in steps] == [(s.code, s.parameters) for s in expected]


def step_is_rule_bound(
    rule: Rule | None, incident: Incident, index: int, code: str, parameters: dict[str, Any]
) -> bool:
    """Whether step `index` of the plan to run is the rule's own step for this incident."""
    if rule is None:
        return False
    try:
        expected = resolve_plan(rule, incident)
    except PlanError:
        return False
    return index < len(expected) and (code, dict(parameters)) == (
        expected[index].code,
        expected[index].parameters,
    )


def check_parameters(step: PlanStep, action: Action) -> None:
    problems = [
        e.message
        for e in Draft202012Validator(action.parameters_schema).iter_errors(step.parameters)
    ]
    if problems:
        raise PlanError("invalid_parameters", f"{step.code}: {'; '.join(problems)}"[:500])


def describe(step: PlanStep, action: Action) -> dict[str, Any]:
    """A step as the approval and the timeline show it."""
    return {
        "code": action.code,
        "name": action.name,
        "parameters": step.parameters,
        "preview": render_preview(action.preview or action.name, step.parameters),
    }


# The strictest answer wins: anything held holds the plan, a step with nothing to do stops it,
# then approval, then run.
_SEVERITY = {"HOLD": 0, "NO_ACTION": 1, "NEEDS_APPROVAL": 2, "RUN": 3}


def _strictest(decisions: list[Decision]) -> Decision:
    def key(decision: Decision) -> tuple[int, int]:
        # An approval no person can give (check 5) is stricter than one they can.
        unapprovable = (
            decision.outcome == "NEEDS_APPROVAL" and decision.check not in APPROVABLE_CHECKS
        )
        return _SEVERITY[decision.outcome], 0 if unapprovable else 1

    return min(decisions, key=key)


def combine(decisions: list[Decision]) -> Decision:
    """The plan's decision from its steps'. In Shadow the steps' would-be answers combine."""
    if not decisions:
        raise ValueError("a plan has at least one step")
    held = [d for d in decisions if d.outcome == "HOLD"]
    if held:
        return held[0]
    shadow = [d for d in decisions if d.outcome == "SHADOW" and d.would_be is not None]
    if shadow:
        would = _strictest(
            [Decision(**d.would_be.model_dump()) for d in shadow if d.would_be is not None]
        )
        first = shadow[0]
        return Decision(
            outcome="SHADOW",
            check=first.check,
            reason=first.reason,
            policy_version=first.policy_version,
            would_be=GateResult(outcome=would.outcome, check=would.check, reason=would.reason),
        )
    return _strictest(decisions)
