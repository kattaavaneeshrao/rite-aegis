"""The Supervisor's model call: its contract, the business rules, the work item's state in, one decision out."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from aegis_sdlc.ai.common import block
from aegis_sdlc.ai.gateway import SUPERVISOR_AGENT_KEY, LLMClient, LLMMessage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.supervisor.decision import SupervisorDecision, decision_schema, problems
from aegis_sdlc.supervisor.model_call import (
    ATTEMPTS,
    DecisionUnavailable,
    Instructions,
    ask_model,
    fit_state,
)

__all__ = [
    "ATTEMPTS",
    "PROMPT_VERSION",
    "Decided",
    "Instructions",
    "Supervisor",
    "SupervisorUnavailable",
    "SupervisorView",
]

PROMPT_VERSION = "v2"
_STATE_CHARS = 30_000
# room for what cleaning the text may add (redaction marks)
_MARGIN = 2_000


class SupervisorUnavailable(DecisionUnavailable):
    """The Supervisor gave no decision after every attempt. The work item waits for its model."""


@dataclass(frozen=True)
class SupervisorView:
    """What the Supervisor is shown about one work item."""

    incident_id: str
    available: tuple[str, ...]
    # what happened so far, oldest first: `{"stage": ..., "outcome": {...}}` for an agent's result,
    # `{"team": {...}}` for the Dev team's, `{"signal": {...}}` for something from outside
    results: Sequence[Mapping[str, JsonValue]] = ()
    # the Supervisor's earlier decisions on this item, oldest first
    decisions: Sequence[Mapping[str, JsonValue]] = ()
    question: str | None = None
    answer: str | None = None
    # the work item now: status, round, pull request, deployment
    item: Mapping[str, JsonValue] = field(default_factory=dict)
    # what is left of the hard limits (rounds, tokens)
    limits: Mapping[str, JsonValue] = field(default_factory=dict)
    # what the service's gates refuse now, with why (`run pr_agent`, `finish resolved`, ...)
    not_allowed: Mapping[str, str] = field(default_factory=dict)
    # the gates' check of a decision (refusals are sent back to the model like any other)
    guard: Callable[[SupervisorDecision], list[str]] | None = None


@dataclass(frozen=True)
class Decided:
    """A decision the code can carry out, and what the audit log records about how it was made."""

    decision: SupervisorDecision
    rules_sha256: str
    contract_label: str
    agent_key: str = SUPERVISOR_AGENT_KEY
    model: str = ""
    attempts: int = 1
    input_tokens: int = 0
    output_tokens: int = 0
    refused: tuple[str, ...] = ()
    decision_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def record(self) -> dict[str, JsonValue]:
        """The decision as kept in the work item's graph state."""
        d = self.decision
        return {
            "decision_id": self.decision_id,
            "decider": "supervisor",
            "action": d.action,
            "target": d.target,
            "delay_seconds": d.delay_seconds,
            "waiting_for": list(d.waiting_for) if d.waiting_for else None,
            "reason": d.reason,
            "rule_applied": d.rule_applied,
            "guidance": d.guidance,
            "question": d.question,
            "end_reason": d.end_reason,
            "lesson": d.lesson,
            "rules_sha256": self.rules_sha256,
            "contract": self.contract_label,
            "agent_key": self.agent_key,
            "model": self.model,
            "attempts": self.attempts,
            "tokens": self.input_tokens + self.output_tokens,
        }


class Supervisor:
    """Asks the model behind its Aegis agent key what happens next.

    Args:
        llm: The gateway client.
        timeout_s: The time one gateway call may take.
        agent_key: The Aegis agent key to call as: `sdlc_supervisor`, or another agent's key while Aegis does not
            list the Supervisor yet (`SDLC_SUPERVISOR_AGENT_KEY`).
        instructions: The contract and rules (read from the prompt files by default).
    """

    def __init__(
        self,
        llm: LLMClient,
        *,
        timeout_s: float,
        agent_key: str = SUPERVISOR_AGENT_KEY,
        instructions: Instructions | None = None,
    ) -> None:
        self._llm = llm
        self._timeout = timeout_s
        self._agent_key = agent_key
        self._instructions = instructions or Instructions.load("supervisor", PROMPT_VERSION)

    async def decide(self, view: SupervisorView) -> Decided:
        """Return the next decision for the work item.

        Raises:
            SupervisorUnavailable: Every attempt failed or was refused.
        """
        try:
            reply = await ask_model(
                self._llm,
                agent_key=self._agent_key,
                messages=self._messages(view),
                decision_type=SupervisorDecision,
                schema=decision_schema(),
                check=lambda d: problems(d, view.available) + (view.guard(d) if view.guard else []),
                incident_id=view.incident_id,
                timeout_s=self._timeout,
            )
        except DecisionUnavailable as exc:
            raise SupervisorUnavailable(str(exc)) from None
        return Decided(
            decision=reply.decision,
            rules_sha256=self._instructions.rules_sha256,
            contract_label=self._instructions.contract_label,
            agent_key=self._agent_key,
            model=reply.model,
            attempts=reply.attempts,
            input_tokens=reply.input_tokens,
            output_tokens=reply.output_tokens,
            refused=reply.refused,
        )

    def _messages(self, view: SupervisorView) -> list[LLMMessage]:
        instructions = self._instructions
        system = (
            f"{instructions.contract.rstrip()}\n\n## Rules (from the business; follow them)\n\n"
            f"{instructions.rules.rstrip()}\n\n## Agents you may run for this work item now\n\n"
            f"{', '.join(view.available)}\n"
        )
        task = (
            f"Work item for incident {view.incident_id}. Decide what happens next. "
            "The work item's state follows as data."
        )
        # what must never be lost comes first and is kept whole; the history (the long part) is fitted, never cut
        state: dict[str, JsonValue] = {
            "last_question": view.question,
            "answer_from_a_person": view.answer,
            # the service refuses these whatever the rules say; choose another step
            "not_allowed_now": dict(view.not_allowed),
            "limits_left": dict(view.limits),
            "your_earlier_decisions": [
                {k: d.get(k) for k in ("action", "target", "end_reason", "rule_applied", "reason")}
                for d in view.decisions
            ],
            "work_item": dict(view.item),
            "history": [dict(r) for r in view.results],
        }
        data = block(
            "work-item-state",
            fit_state(state, history_key="history", max_chars=_STATE_CHARS - _MARGIN),
            max_chars=_STATE_CHARS,
        )
        return [
            LLMMessage("system", system),
            LLMMessage("user", task),
            LLMMessage("user", data.text, data_label=data.label),
        ]
