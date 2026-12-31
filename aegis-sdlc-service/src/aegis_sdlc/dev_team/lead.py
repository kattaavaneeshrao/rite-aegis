"""The Dev Lead's model call: its contract, the team rules, the team's state in, one decision out."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from aegis_sdlc.ai.common import block
from aegis_sdlc.ai.gateway import DEV_LEAD_AGENT_KEY, LLMClient, LLMMessage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.dev_team.decision import LeadDecision, decision_schema, problems
from aegis_sdlc.supervisor.model_call import DecisionUnavailable, Instructions, ask_model, fit_state

PROMPT_VERSION = "v1"
_STATE_CHARS = 30_000


class LeadUnavailable(DecisionUnavailable):
    """The Dev Lead gave no decision after every attempt. The work item waits for its model."""


@dataclass(frozen=True)
class LeadView:
    """What the Dev Lead is shown: the plan, the Supervisor's guidance, and the team's work so far."""

    incident_id: str
    guidance: str | None = None
    # the plan and what the Supervisor knows about the change (from the work item)
    plan: Mapping[str, JsonValue] = field(default_factory=dict)
    # `{"stage": "coder" | "dev_qa", "outcome": {...}}`, oldest first
    team_results: Sequence[Mapping[str, JsonValue]] = ()
    # the previous team run's result (when the team runs again, for example after a person answered its question)
    previous_result: Mapping[str, JsonValue] | None = None
    # Coder runs already in this round (the team goes on after a question); `change_exists`: an earlier Coder run (in
    # this round or an earlier one) left a change in the workspace, so Dev QA has something to test
    coder_runs_before: int = 0
    change_exists: bool = False
    decisions: Sequence[Mapping[str, JsonValue]] = ()
    limits: Mapping[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True)
class LeadDecided:
    """A Dev Lead decision the code can carry out, and how it was made."""

    decision: LeadDecision
    rules_sha256: str
    contract_label: str
    agent_key: str = DEV_LEAD_AGENT_KEY
    model: str = ""
    attempts: int = 1
    input_tokens: int = 0
    output_tokens: int = 0
    refused: tuple[str, ...] = ()
    decision_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    def record(self) -> dict[str, JsonValue]:
        """The decision as kept in the team's state."""
        d = self.decision
        return {
            "decision_id": self.decision_id,
            "decider": "dev_lead",
            "action": d.action,
            "reason": d.reason,
            "rule_applied": d.rule_applied,
            "guidance": d.guidance,
            "question": d.question,
            "rules_sha256": self.rules_sha256,
            "contract": self.contract_label,
            "agent_key": self.agent_key,
            "model": self.model,
            "attempts": self.attempts,
            "tokens": self.input_tokens + self.output_tokens,
        }


class DevLead:
    """Asks the model behind its Aegis agent key what the team does next.

    Args:
        llm: The gateway client.
        timeout_s: The time one gateway call may take.
        agent_key: `sdlc_dev_lead`, or another agent's key while Aegis does not list it (`SDLC_DEV_LEAD_AGENT_KEY`).
        instructions: The contract and team rules (read from the prompt files by default).
    """

    def __init__(
        self,
        llm: LLMClient,
        *,
        timeout_s: float,
        agent_key: str = DEV_LEAD_AGENT_KEY,
        instructions: Instructions | None = None,
    ) -> None:
        self._llm = llm
        self._timeout = timeout_s
        self._agent_key = agent_key
        self._instructions = instructions or Instructions.load("dev_lead", PROMPT_VERSION)

    async def decide(self, view: LeadView) -> LeadDecided:
        """Return the team's next decision.

        Raises:
            LeadUnavailable: Every attempt failed or was refused.
        """
        try:
            reply = await ask_model(
                self._llm,
                agent_key=self._agent_key,
                messages=self._messages(view),
                decision_type=LeadDecision,
                schema=decision_schema(),
                check=lambda d: problems(
                    d, view.team_results, change_exists=view.change_exists or view.coder_runs_before > 0
                ),
                incident_id=view.incident_id,
                timeout_s=self._timeout,
            )
        except DecisionUnavailable as exc:
            raise LeadUnavailable(str(exc)) from None
        return LeadDecided(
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

    def _messages(self, view: LeadView) -> list[LLMMessage]:
        instructions = self._instructions
        system = (
            f"{instructions.contract.rstrip()}\n\n## Team rules (from the business; follow them)\n\n"
            f"{instructions.rules.rstrip()}\n"
        )
        task = f"Dev team work for incident {view.incident_id}. Decide the team's next step. Its state follows as data."
        # what must never be lost comes first and is kept whole; the team history (the long part) is fitted, never cut
        state: dict[str, JsonValue] = {
            "supervisor_guidance": view.guidance,
            "limits_left": dict(view.limits),
            "coder_runs_already_in_this_round": view.coder_runs_before,
            "a_change_exists": view.change_exists or view.coder_runs_before > 0,
            "your_earlier_decisions": [
                {k: d.get(k) for k in ("action", "rule_applied", "reason")} for d in view.decisions
            ],
            "previous_team_result": dict(view.previous_result) if view.previous_result else None,
            "plan": dict(view.plan),
            "team_history": [dict(r) for r in view.team_results],
        }
        data = block(
            "dev-team-state",
            fit_state(state, history_key="team_history", max_chars=_STATE_CHARS - 2_000),
            max_chars=_STATE_CHARS,
        )
        return [
            LLMMessage("system", system),
            LLMMessage("user", task),
            LLMMessage("user", data.text, data_label=data.label),
        ]
