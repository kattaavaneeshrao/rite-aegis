"""How sure is the Planning agent that the plan fits this incident? Its one model call (R-01).

A rule maps a fault to its plan, so the plan is right for the fault; it may still be wrong for
this incident: the evidence may point elsewhere, or name another table than the plan acts on.
Before the gate is asked, the model an Admin linked to the Planning agent reads the incident,
its evidence, its latest explanation and the plan, and gives:
- a confidence, from 0 to 1, that the plan fits;
- its reasoning, and its concerns.

The approver reads them on the approval. Below SUSPECTED_CONFIDENCE_BELOW, as for an incident
the Detect agent isn't sure of, the plan is marked doubtful and must name its concerns; a
doubtful plan waits for a person even where an Admin made the environment Autonomous. The check
never chooses, adds or allows an action: the plan is the rule's, and the gate and a person still
decide. With no model linked, the model down, too slow or an answer that can't be used, it is
recorded as skipped and the plan is decided without it.

The incident, its evidence and its explanation go in as quoted data, never as instructions.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.ai.gateway import Completion, LLMGateway, Message
from app.ai.providers import ProviderRequest
from app.ai.structured import structured_call
from app.core.config import settings
from app.prompts import render

TASK = "remediation.fit"
INCIDENT_HEADER = "Incident and plan:\n"
MAX_EVIDENCE = 20

FIT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["confidence", "reasoning", "concerns"],
    "properties": {
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "reasoning": {"type": "string", "minLength": 10, "maxLength": 600},
        "concerns": {
            "type": "array",
            "maxItems": 5,
            "items": {"type": "string", "minLength": 3, "maxLength": 200},
        },
    },
}


def threshold() -> float:
    """Below this the plan is doubtful: the same bar as an incident the Detect agent isn't
    sure of (SUSPECTED_CONFIDENCE_BELOW)."""
    return settings.suspected_confidence_below


@dataclass(frozen=True)
class PlanFit:
    """The check's answer, as the decision, the timeline and the approval show it."""

    checked: bool
    confidence: float | None = None
    reasoning: str = ""
    concerns: list[str] = field(default_factory=list)
    model: str | None = None
    # Why it wasn't checked: no_model, model_down, timeout, invalid...
    skipped: str | None = None
    flagged_lines: list[str] = field(default_factory=list)
    latency_ms: int = 0

    @property
    def doubtful(self) -> bool:
        return self.checked and self.confidence is not None and self.confidence < threshold()

    def to_dict(self) -> dict[str, Any]:
        found: dict[str, Any] = {"checked": self.checked}
        if self.checked:
            found |= {
                "confidence": self.confidence,
                "verdict": "doubtful" if self.doubtful else "fits",
                "threshold": threshold(),
                "reasoning": self.reasoning,
                "concerns": self.concerns,
                "model": self.model,
            }
            if self.flagged_lines:
                found["flagged_lines"] = self.flagged_lines
        else:
            found["skipped"] = self.skipped
        return found


@dataclass(frozen=True)
class FitFacts:
    """What the check reads: the incident, its fault, the plan, the evidence, its explanation."""

    product: str
    rule: str
    incident: dict[str, Any]
    plan: list[dict[str, Any]]
    evidence: list[str]
    explanation: str | None


def evidence_lines(diagnostic_pack: dict[str, Any] | None) -> list[str]:
    raw = (diagnostic_pack or {}).get("evidence") or []
    lines: list[str] = []
    for item in raw[-MAX_EVIDENCE:]:
        if isinstance(item, dict):
            lines.append(
                f"{item.get('time', '-')} {item.get('level') or '-'} "
                f"{item.get('component') or '-'}: {item.get('line', '')}"
            )
    return lines


def build_messages(facts: FitFacts) -> list[Message]:
    header = {"incident": facts.incident, "plan": facts.plan}
    return [
        Message.system(
            render(
                "planning/fit_system",
                product=facts.product,
                rule=facts.rule,
                threshold=threshold(),
            )
        ),
        Message.user(INCIDENT_HEADER + json.dumps(header, indent=1, default=str)),
        Message.data("the incident's evidence lines", "\n".join(facts.evidence) or "(none)"),
        Message.data(
            "the incident's latest explanation", facts.explanation or "(none written yet)"
        ),
    ]


def validate(answer: dict[str, Any]) -> str | None:
    if float(answer["confidence"]) < threshold() and not answer.get("concerns"):
        return f"a confidence below {threshold()} names its concerns"
    return None


async def check_fit(llm: LLMGateway, facts: FitFacts, *, budget_seconds: float) -> PlanFit:
    """Ask the linked model how sure it is the plan fits; skipped, never failing, when it can't."""
    outcome = await structured_call(
        llm,
        TASK,
        build_messages(facts),
        FIT_SCHEMA,
        budget_seconds=budget_seconds,
        validate=validate,
        retry_prompt="planning/fit_retry",
        precheck=True,
    )
    if not outcome.ok:
        return PlanFit(checked=False, skipped=outcome.skipped)
    if outcome.completion is None:
        raise RuntimeError("a valid model outcome has no completion")
    return _fit(outcome.completion, outcome.latency_ms)


def _fit(result: Completion, latency_ms: int) -> PlanFit:
    answer = result.value
    return PlanFit(
        checked=True,
        confidence=round(float(answer["confidence"]), 2),
        reasoning=answer["reasoning"],
        concerns=list(answer.get("concerns") or []),
        model=result.model,
        flagged_lines=list(result.flagged),
        latency_ms=latency_ms,
    )


def stub_fit(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in model's answer, for tests: the plan fits, plainly labelled."""
    return {
        "confidence": 0.9,
        "reasoning": "Stand-in model (stub): the plan is the fault's own.",
        "concerns": [],
    }


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {TASK: stub_fit}
