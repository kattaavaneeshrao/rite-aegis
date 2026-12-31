"""The Supervisor's model call: structure checks, retries with the refusal reason, and no route of its own."""

from __future__ import annotations

import json

import pytest

from aegis_sdlc.ai.gateway import SUPERVISOR_AGENT_KEY
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.errors import LLMError
from aegis_sdlc.supervisor.agent import (
    ATTEMPTS,
    Instructions,
    Supervisor,
    SupervisorUnavailable,
    SupervisorView,
)
from aegis_sdlc.supervisor.decision import AVAILABLE_TARGETS, SupervisorDecision, problems
from aegis_sdlc.supervisor.model_call import fit_state
from tests.agent_helpers import ScriptedLLM

VIEW = SupervisorView(incident_id="INC-1", available=AVAILABLE_TARGETS)
RUN_PRE_QA: JsonValue = {"action": "run", "target": "pre_qa", "reason": "start", "rule_applied": "R1"}


def _supervisor(llm: ScriptedLLM) -> Supervisor:
    return Supervisor(llm, timeout_s=5.0)


@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        ({"action": "run", "target": "pre_qa", "reason": "r"}, []),
        ({"action": "run", "reason": "r"}, ["`run` needs a `target`"]),
        ({"action": "run", "target": "coder", "reason": "r"}, ["`coder` is not an available agent"]),
        ({"action": "ask_person", "question": "  ", "reason": "r"}, ["`ask_person` needs a `question`"]),
        ({"action": "ask_person", "question": "Which env?", "reason": "r"}, []),
        ({"action": "finish", "reason": "r"}, ["`finish` needs an `end_reason`"]),
        ({"action": "finish", "end_reason": "failed", "reason": "r"}, []),
    ],
)
def test_only_the_structure_of_a_decision_is_checked(decision: dict[str, str], expected: list[str]) -> None:
    found = problems(SupervisorDecision.model_validate(decision), AVAILABLE_TARGETS)
    assert len(found) == len(expected)
    for message, start in zip(found, expected, strict=True):
        assert message.startswith(start)


async def test_a_valid_decision_is_returned_with_the_rules_version() -> None:
    llm = ScriptedLLM([RUN_PRE_QA], tokens=(100, 20))
    decided = await _supervisor(llm).decide(VIEW)

    assert decided.decision.target == "pre_qa"
    assert decided.attempts == 1
    assert decided.rules_sha256 == Instructions.load("supervisor", "v2").rules_sha256
    assert (decided.input_tokens, decided.output_tokens) == (100, 20)
    agent, messages, incident, _ = llm.calls[0]
    assert (agent, incident) == (SUPERVISOR_AGENT_KEY, "INC-1")
    # the business rules are part of the instructions; the work item's state is sent as data
    assert "R1." in messages[0].content
    assert messages[-1].data_label == "work-item-state"
    record = decided.record()
    assert (record["rule_applied"], record["target"]) == ("R1", "pre_qa")


async def test_a_test_setup_can_borrow_another_agents_key() -> None:
    llm = ScriptedLLM([RUN_PRE_QA])
    decided = await Supervisor(llm, timeout_s=5.0, agent_key="sdlc_planner").decide(VIEW)
    assert llm.calls[0][0] == "sdlc_planner"
    assert decided.record()["agent_key"] == "sdlc_planner"


async def test_a_refused_reply_is_sent_back_with_the_reason() -> None:
    llm = ScriptedLLM([{"action": "jump"}, {"action": "run", "target": "coder", "reason": "x"}, RUN_PRE_QA])
    decided = await _supervisor(llm).decide(VIEW)

    assert decided.attempts == 3
    assert len(decided.refused) == 2
    retry_messages = llm.calls[2][1]
    assert retry_messages[-1].content.startswith("Your previous reply was refused")
    assert "`coder` is not an available agent" in retry_messages[-1].content


async def test_gateway_errors_are_retried() -> None:
    llm = ScriptedLLM([LLMError("timeout", "slow"), RUN_PRE_QA])
    decided = await _supervisor(llm).decide(VIEW)
    assert decided.attempts == 2


async def test_no_decision_after_every_attempt_makes_the_supervisor_unavailable() -> None:
    llm = ScriptedLLM([LLMError("unavailable", "no model")] * ATTEMPTS)
    with pytest.raises(SupervisorUnavailable, match="model gateway failed"):
        await _supervisor(llm).decide(VIEW)
    assert len(llm.calls) == ATTEMPTS


async def test_a_decision_the_gates_refuse_is_sent_back_and_the_next_one_taken() -> None:
    resolved: JsonValue = {"action": "finish", "end_reason": "resolved", "reason": "the log says it works"}
    llm = ScriptedLLM([resolved, RUN_PRE_QA])
    refused = "the service does not allow `finish resolved` now: Post QA has not verified the deployed fix"
    view = SupervisorView(
        incident_id="INC-1",
        available=AVAILABLE_TARGETS,
        not_allowed={"finish resolved": "Post QA has not verified the deployed fix"},
        guard=lambda d: [refused] if d.action == "finish" else [],
    )
    decided = await _supervisor(llm).decide(view)

    assert (decided.decision.target, decided.attempts) == ("pre_qa", 2)
    assert refused in llm.calls[1][1][-1].content
    # the refused steps are in the data the model reads
    assert "not_allowed_now" in llm.calls[0][1][-1].content


def test_a_long_history_is_fitted_and_never_cuts_the_answer_or_the_json() -> None:
    # a long Coder and test output, many times over
    history: list[JsonValue] = [
        {
            "stage": "dev_qa",
            "outcome": {"kind": "tests_failed", "summary": "E" * 9000, "new_failures": ["t"] * 50},
        }
        for _ in range(40)
    ]
    state: dict[str, JsonValue] = {
        "answer_from_a_person": "use the EU tenant",
        "your_earlier_decisions": [{"action": "run", "target": "dev_team", "reason": "R13"}] * 20,
        "history": history,
    }
    text = fit_state(state, history_key="history", max_chars=28_000)

    assert len(text) <= 28_000
    parsed = json.loads(text)
    assert parsed["answer_from_a_person"] == "use the EU tenant"
    assert len(parsed["your_earlier_decisions"]) == 20
    # the newest entries are kept, shortened; the oldest are left out, with how many
    assert parsed["history_older_entries_left_out"] > 0
    assert len(parsed["history"]) + parsed["history_older_entries_left_out"] == 40
    assert "more characters]" in parsed["history"][-1]["outcome"]["summary"]


def test_a_short_state_is_sent_whole() -> None:
    state: dict[str, JsonValue] = {"answer_from_a_person": "yes", "history": [{"stage": "pre_qa"}]}
    assert json.loads(fit_state(state, history_key="history", max_chars=28_000)) == state
