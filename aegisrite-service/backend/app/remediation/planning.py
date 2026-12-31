"""The Planning agent's one model call (Aegis v2, B4).

For an incident the model answers with exactly one of:
- `action_plan`: steps from the catalog's allowed actions, parameters filled from the incident
  (each step is checked with `services/plans.py::check_parameters`, so any action whose
  parameters can be filled is fair game);
- `code_change_needed`: the evidence shows a defect in the product's code or SQL, with a description
  for developers (never a credential, configuration, capacity or outside-system cause);
- `no_plan`: nothing safe to propose, or a cause only a person can fix, with the reason;
plus a fit score (0 to 1), a tier and its reasoning. For a known fault the rule's plan is the
starting point and the model scores it, and may say it does not fit.

A person who rejected a plan can give an instruction; Planning is then asked again with it, and
with what was proposed in the earlier rounds. The instruction, the incident, its evidence and
its explanation go in as quoted data, never as instructions to follow (the prompt says how the
person's instruction is read). The model never decides: the gate and the approver still do, and
a tier the model proposes can only tighten what the rule or the process already set
(`stricter_tier`), and the rule's plan, kept after the model itself says it leaves the cause in
place, cannot score as fitting (`capped_fit`).

With no model linked, the model down, too slow or an answer that can't be used, `Planned.skipped`
says why and the caller falls back to the rule's own plan, unscored, as before.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from app.ai.gateway import Completion, LLMGateway, Message
from app.ai.providers import ProviderRequest
from app.ai.structured import structured_call
from app.core.config import settings
from app.models.catalog import Action
from app.prompts import render
from app.remediation.fit import PlanFit, evidence_lines, threshold
from app.services.plans import PlanError, PlanStep, check_parameters

TASK = "planning.plan"
INCIDENT_HEADER = "Incident, starting plan and catalog:\n"
MAX_STEPS = 5
MAX_ROUNDS = 3
MAX_INSTRUCTION = 1000

ACTION_PLAN: Final = "action_plan"
CODE_CHANGE_NEEDED: Final = "code_change_needed"
NO_PLAN: Final = "no_plan"
PLAN_KINDS = (ACTION_PLAN, CODE_CHANGE_NEEDED, NO_PLAN)
PlanKind = Literal["action_plan", "code_change_needed", "no_plan"]
RESOLVES = ("yes", "no", "unsure", "not_applicable")

# From the least to the most supervision. `investigate` is the incident's own tier for a fault
# that needs a person to look; the model may only answer the first three.
TIER_ORDER = ("auto", "approve", "human", "investigate")

PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "cause",
        "starting_plan_resolves_cause",
        "kind",
        "steps",
        "fit_score",
        "tier",
        "reasoning",
        "concerns",
    ],
    "properties": {
        # Before the choice: what the evidence shows, and whether the rule's plan removes it, so
        # the model checks the starting plan before it is anchored on it (see `capped_fit`).
        "cause": {"type": "string", "minLength": 5, "maxLength": 300},
        "starting_plan_resolves_cause": {"enum": list(RESOLVES)},
        "kind": {"enum": list(PLAN_KINDS)},
        "steps": {
            "type": "array",
            "maxItems": MAX_STEPS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["code", "parameters"],
                "properties": {
                    "code": {"type": "string", "maxLength": 16},
                    "parameters": {
                        "type": "object",
                        "additionalProperties": {"type": ["string", "number", "boolean"]},
                    },
                },
            },
        },
        "code_change": {"type": "string", "maxLength": 1500},
        "no_plan_reason": {"type": "string", "maxLength": 600},
        "fit_score": {"type": "number", "minimum": 0, "maximum": 1},
        "tier": {"enum": ["auto", "approve", "human"]},
        "reasoning": {"type": "string", "minLength": 10, "maxLength": 600},
        "concerns": {
            "type": "array",
            "maxItems": 5,
            "items": {"type": "string", "minLength": 3, "maxLength": 200},
        },
    },
}


def stricter_tier(*tiers: str | None) -> str:
    """The most supervised of the tiers given (None is ignored); `approve` if none is given."""
    known = [t for t in tiers if t in TIER_ORDER]
    return max(known, key=TIER_ORDER.index) if known else "approve"


def capped_fit(answer: dict[str, Any], keeps_starting_plan: bool) -> float:
    """The answer's fit score, held below the doubtful threshold when the model keeps the rule's
    plan after saying that plan does not remove the cause the evidence shows
    (`starting_plan_resolves_cause` is "no"): a model that names a cause the plan leaves in
    place cannot also be sure the plan fits. It only lowers a score, never raises one, so it can
    only make a plan wait for a person."""
    score = float(answer["fit_score"])
    if keeps_starting_plan and answer.get("starting_plan_resolves_cause") == "no":
        return min(score, round(threshold() - 0.01, 2))
    return score


@dataclass(frozen=True)
class PlanningFacts:
    """What Planning reads: the incident, its starting plan (a known fault's), the catalog it may
    choose from, the evidence, the diagnosis, the earlier rounds and the person's instruction."""

    product: str
    incident: dict[str, Any]
    evidence: list[str]
    # The rule's own plan, described as the approver sees it; None for a new anomaly.
    starting_plan: list[dict[str, Any]] | None
    rule: str | None
    catalog: list[Action]
    explanation: str | None = None
    # B3's diagnosis scope, when there is one (older solutions have none).
    scope: Any = None
    # What earlier rounds proposed and what the person said: {round, kind, plan, instruction}.
    earlier_rounds: list[dict[str, Any]] = field(default_factory=list)
    instruction: str | None = None
    # The steps of the rule's plan, to tell whether an answer is the fault's own.
    starting_steps: list[PlanStep] | None = None


@dataclass(frozen=True)
class Planned:
    """The call's answer, validated; or why there is none (`skipped`)."""

    kind: PlanKind | None = None
    steps: list[PlanStep] = field(default_factory=list)
    actions: list[Action] = field(default_factory=list)
    code_change: str | None = None
    no_plan_reason: str | None = None
    tier: str | None = None
    fit: PlanFit = field(default_factory=lambda: PlanFit(checked=False))
    skipped: str | None = None

    @property
    def fit_score(self) -> float | None:
        return self.fit.confidence if self.fit.checked else None

    def same_as(self, steps: list[PlanStep] | None) -> bool:
        """Whether the plan is exactly the given steps (the rule's own plan)."""
        return steps is not None and [(s.code, s.parameters) for s in self.steps] == [
            (s.code, s.parameters) for s in steps
        ]


def catalog_entry(action: Action) -> dict[str, Any]:
    return {
        "code": action.code,
        "name": action.name,
        "does": action.description,
        "parameters": action.parameters_schema,
        "precondition": action.precondition,
        "verified_by": action.verification,
        "changes": list(action.affected_systems),
    }


def build_messages(facts: PlanningFacts) -> list[Message]:
    header: dict[str, Any] = {
        "incident": facts.incident,
        "starting_plan": facts.starting_plan,
        "catalog": [catalog_entry(a) for a in facts.catalog],
    }
    if facts.earlier_rounds:
        header["earlier_rounds"] = facts.earlier_rounds
    system = render(
        "planning/plan_system",
        product=facts.product,
        max_steps=MAX_STEPS,
        threshold=threshold(),
        known_fault=(
            render("planning/plan_known", rule=facts.rule, threshold=threshold())
            if facts.starting_plan is not None
            else render("planning/plan_new")
        ),
        instruction=render("planning/plan_instruction") if facts.instruction else "",
    )
    messages = [
        Message.system(system),
        Message.user(INCIDENT_HEADER + json.dumps(header, indent=1, default=str)),
        Message.data("the incident's evidence lines", "\n".join(facts.evidence) or "(none)"),
        Message.data(
            "the incident's latest explanation", facts.explanation or "(none written yet)"
        ),
    ]
    if facts.scope:
        messages.append(
            Message.data(
                "the diagnosis's scope", json.dumps(facts.scope, indent=1, default=str)[:4000]
            )
        )
    if facts.instruction:
        messages.append(
            Message.data("the person's instruction", facts.instruction[:MAX_INSTRUCTION])
        )
    return messages


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def validate(answer: dict[str, Any], catalog: list[Action]) -> str | None:
    """Why the answer can't be used, in a sentence the model can fix; None when it can."""
    kind = answer["kind"]
    if float(answer["fit_score"]) < threshold() and not answer.get("concerns"):
        return f"a fit_score below {threshold()} names its concerns"
    if answer.get("starting_plan_resolves_cause") == "no" and not answer.get("concerns"):
        return "a starting plan that does not remove the cause is explained in `concerns`"
    if kind == CODE_CHANGE_NEEDED and len(_text(answer.get("code_change"))) < 10:
        return "code_change_needed describes the change in `code_change`"
    if kind == NO_PLAN and len(_text(answer.get("no_plan_reason"))) < 5:
        return "no_plan says why in `no_plan_reason`"
    if kind == ACTION_PLAN:
        try:
            plan_steps(answer.get("steps") or [], catalog)
        except PlanError as exc:
            return str(exc)
    return None


def plan_steps(raw: list[dict[str, Any]], catalog: list[Action]) -> list[tuple[PlanStep, Action]]:
    """The answer's steps with their catalog actions. Raises PlanError for a step that is not
    from the catalog or whose parameters don't fit the action's schema."""
    if not raw:
        raise PlanError("no_plan_steps", "action_plan has at least one step in `steps`")
    by_code = {a.code: a for a in catalog if a.enabled}
    found: list[tuple[PlanStep, Action]] = []
    for item in raw:
        code = str(item.get("code", ""))
        action = by_code.get(code)
        if action is None:
            raise PlanError(
                "no_mapped_action", f"{code or 'a step'} is not an action in the catalog"
            )
        parameters = {
            str(k): ("true" if v is True else "false" if v is False else str(v))
            for k, v in (item.get("parameters") or {}).items()
        }
        step = PlanStep(code=code, parameters=parameters)
        check_parameters(step, action)
        found.append((step, action))
    return found


async def plan_with_model(
    llm: LLMGateway, facts: PlanningFacts, *, budget_seconds: float
) -> Planned:
    """Ask the linked model for the plan; skipped, never failing, when it can't answer."""
    outcome = await structured_call(
        llm,
        TASK,
        build_messages(facts),
        PLAN_SCHEMA,
        budget_seconds=budget_seconds,
        validate=lambda value: validate(value, facts.catalog),
        retry_prompt="planning/plan_retry",
        precheck=True,
    )
    if not outcome.ok:
        return Planned(skipped=outcome.skipped)
    if outcome.completion is None:
        raise RuntimeError("a valid model outcome has no completion")
    return _planned(outcome.completion, facts, outcome.latency_ms)


def _planned(result: Completion, facts: PlanningFacts, latency_ms: int) -> Planned:
    answer = result.value
    kind: PlanKind = answer["kind"]
    pairs = plan_steps(answer.get("steps") or [], facts.catalog) if kind == ACTION_PLAN else []
    steps = [step for step, _ in pairs]
    fit = PlanFit(
        checked=True,
        confidence=round(
            capped_fit(
                answer, kind == ACTION_PLAN and Planned(steps=steps).same_as(facts.starting_steps)
            ),
            2,
        ),
        reasoning=answer["reasoning"],
        concerns=list(answer.get("concerns") or []),
        model=result.model,
        flagged_lines=list(result.flagged),
        latency_ms=latency_ms,
    )
    return Planned(
        kind=kind,
        steps=steps,
        actions=[action for _, action in pairs],
        code_change=(_text(answer.get("code_change")) or None)
        if kind == CODE_CHANGE_NEEDED
        else None,
        no_plan_reason=(_text(answer.get("no_plan_reason")) or None) if kind == NO_PLAN else None,
        tier=answer["tier"],
        fit=fit,
    )


def planning_budget() -> float:
    return settings.remediation_fit_seconds


def skipped_reason(skipped: str, budget_seconds: float) -> str:
    """Why Planning has no plan when its model could not answer: plain words for the timeline
    and the people (never an empty reason)."""
    if skipped == "timeout":
        return f"Planning timed out after {budget_seconds:g} s"
    if skipped == "invalid":
        return "Planning's model gave answers that could not be used as a plan"
    if skipped == "no_model":
        return "Planning has no model linked, so it could not propose a plan"
    if skipped == "model_down":
        return "Planning's model is unavailable right now, so it could not propose a plan"
    return f"Planning's model could not answer ({skipped})"


def stub_plan(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in model's answer, for tests and the demo: the fault's own plan fits; with no
    starting plan, there is no plan. Plainly labelled."""
    starting: list[dict[str, Any]] | None = None
    for message in request.messages:
        content = message["content"]
        if content.startswith(INCIDENT_HEADER):
            header = json.loads(content[len(INCIDENT_HEADER) :])
            starting = header.get("starting_plan")
    if starting:
        return {
            "cause": "Stand-in model (stub): the fault's own cause.",
            "kind": ACTION_PLAN,
            "steps": [{"code": s["code"], "parameters": s["parameters"]} for s in starting],
            "starting_plan_resolves_cause": "yes",
            "fit_score": 0.9,
            "tier": "approve",
            "reasoning": "Stand-in model (stub): the plan is the fault's own.",
            "concerns": [],
        }
    return {
        "cause": "Stand-in model (stub): unknown without a linked model.",
        "kind": NO_PLAN,
        "steps": [],
        "starting_plan_resolves_cause": "not_applicable",
        "no_plan_reason": "Stand-in model (stub): no plan without a model.",
        "fit_score": 0.5,
        "tier": "human",
        "reasoning": "Stand-in model (stub): nothing to propose without a linked model.",
        "concerns": ["No model is linked to the Planning agent"],
    }


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {TASK: stub_plan}

__all__ = [
    "ACTION_PLAN",
    "CODE_CHANGE_NEEDED",
    "MAX_ROUNDS",
    "NO_PLAN",
    "PLAN_KINDS",
    "PLAN_SCHEMA",
    "PlanningFacts",
    "Planned",
    "evidence_lines",
    "plan_with_model",
    "stricter_tier",
]
