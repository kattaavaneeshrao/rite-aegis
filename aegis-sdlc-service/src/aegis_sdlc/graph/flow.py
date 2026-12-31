"""The work item's graph: the Supervisor decides every step, the agents run, and the Dev team is a subgraph.

    START -> collect -> supervisor -> <agent> -> collect -> supervisor -> ...
                                   -> dispatch -> await_run (paused until the agent's run is admitted) -> <agent>
                                   -> dev_team (Dev Lead -> Coder / Dev QA ... -> the team's result)
                                   -> hold (wait or ask) -> await_signal (paused until something arrives) -> collect
                                   -> conclude -> END

Every agent runs in a stage run that `admit` created (slots and stops hold as before): the agent of the run a task
executes runs at once; any other agent is queued (`dispatch`) and the graph pauses until its run is admitted. Nothing
here chooses a route: every edge out of `supervisor` and `lead` follows a decision. The code holds only the hard
limits (rounds, tokens) and the business rule that only a change Dev QA passed is ready for review. Writes on the
work item sit in their own nodes, before a pause, and are written once (by decision id).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt

from aegis_sdlc.core.domain import TERMINAL_STATUSES
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.dev_team.decision import CODER, DEV_QA, TEAM_RESULTS
from aegis_sdlc.dev_team.lead import LeadDecided, LeadView
from aegis_sdlc.graph.agents import DEV_TEAM, SUPERVISOR_AGENTS, TARGET_STATUS
from aegis_sdlc.graph.state import Entry, SdlcState, TeamState
from aegis_sdlc.pipeline.outcomes import StageOutcome
from aegis_sdlc.supervisor.agent import Decided, SupervisorUnavailable, SupervisorView
from aegis_sdlc.supervisor.gates import Gates

type Record = Mapping[str, JsonValue]
_ENDED = frozenset(status.value for status in TERMINAL_STATUSES)
_HISTORY = 40
_DECISIONS = 20


class SupervisorPort(Protocol):
    """The Supervisor as the graph uses it (tests pass a scripted one)."""

    async def decide(self, view: SupervisorView) -> Decided:
        """Return the next decision. Raises `SupervisorUnavailable` when there is none."""
        ...


class LeadPort(Protocol):
    """The Dev Lead as the graph uses it (tests pass a scripted one)."""

    async def decide(self, view: LeadView) -> LeadDecided:
        """Return the team's next decision. Raises `LeadUnavailable` when there is none."""
        ...


@dataclass(frozen=True)
class AgentRun:
    """What one agent run gave: its outcome and the model tokens it used."""

    outcome: StageOutcome
    tokens: int = 0


@dataclass(frozen=True)
class FlowDeps:
    """What the graph's nodes call. Built for each task (each task executes one stage run, or none).

    Args:
        supervisor: Decides the work item's next step.
        lead: Decides the Dev team's next step.
        available: What the Supervisor may run.
        gates: The service's gates (steps refused whatever the Supervisor decides).
        max_rounds: Rework rounds a work item may have (a hard limit): each Dev team run starts one, unless the team
            goes on after a question.
        max_tokens: Model tokens a work item may use (a hard limit).
        max_coder_runs: Coder runs one round may have, crashed ones included (a hard limit; the team then reports
            failure to the Supervisor).
        max_decisions: Supervisor decisions a work item may have (a hard limit).
        max_repeats: Runs of one agent without a new change from the Dev team (a hard limit; the deployment check,
            which checks again later as a rule, is bounded by the stall limit instead).
        current_agent: The agent of the stage run this task executes, until it has run (None after, or without one).
        run_agent: Runs an agent in that stage run, with guidance.
        write: Writes a decision on the work item (a queued run, a wait, a question or the end), with every input
            since the last write (oldest first; the decision is taken on the newest) and, for the Dev team, the round
            its Coder run starts.
        log_decision: Logs a decision that writes nothing on the work item (an agent run at once in the stage run
            this task executes, or the Dev Lead's result for the Supervisor).
        signals_after: The inbox signals after an id, with their ids.
        item_facts: The work item now (status, round, pull request).
    """

    supervisor: SupervisorPort
    lead: LeadPort
    available: tuple[str, ...]
    gates: Gates
    max_rounds: int
    max_tokens: int
    current_agent: Callable[[], str | None]
    run_agent: Callable[[str, str | None], Awaitable[AgentRun]]
    write: Callable[[Record, list[Entry], int | None], Awaitable[None]]
    log_decision: Callable[[Record], Awaitable[None]]
    signals_after: Callable[[int], Awaitable[list[tuple[int, Entry]]]]
    item_facts: Callable[[], Awaitable[Entry]]
    max_coder_runs: int = 3
    max_decisions: int = 100
    max_repeats: int = 3


# a Dev team run that ended with these goes on in the same round when the team runs again (after a person's answer, or
# work the earlier pipeline handed over)
_CONTINUED = frozenset({"needs_info", "handed_over"})
# agents a check-again-later is normal for: not held to the repeat limit (the stall limit bounds them)
_REPEATS_ALLOWED = frozenset({"deploy_checker"})

type Limit = Literal["rounds", "budget", "decisions", "repeats"]


def coder_runs(results: list[Entry]) -> int:
    """All Coder runs so far, from the Dev team results in the history."""
    total = 0
    for entry in results:
        team = entry.get("team")
        if isinstance(team, dict) and isinstance(team.get("coder_runs"), int):
            total += int(team["coder_runs"])  # type: ignore[arg-type]
    return total


def _team_rounds(results: list[Entry]) -> list[tuple[int, Entry]]:
    """Each Dev team result with the round it worked in (a result without one: the next round, or the same one after a
    result the team goes on from)."""
    rounds: list[tuple[int, Entry]] = []
    for entry in results:
        team = entry.get("team")
        if not isinstance(team, dict):
            continue
        given = team.get("round")
        if isinstance(given, int):
            number = given
        elif rounds:
            previous_round, previous = rounds[-1]
            number = previous_round if previous.get("action") in _CONTINUED else previous_round + 1
        else:
            number = 1
        rounds.append((number, team))
    return rounds


def rounds_started(results: list[Entry]) -> int:
    """Rework rounds the Dev team has started (the round the work item shows)."""
    rounds = _team_rounds(results)
    return rounds[-1][0] if rounds else 0


def next_team_round(results: list[Entry]) -> tuple[int, int]:
    """`(round, Coder runs already in it)` for the Dev team's next run: a new round, unless the team goes on after a
    question (or from work the earlier pipeline handed over)."""
    rounds = _team_rounds(results)
    if not rounds:
        return 1, 0
    number, last = rounds[-1]
    if last.get("action") not in _CONTINUED:
        return number + 1, 0
    in_round = 0
    for n, team in rounds:
        runs = team.get("coder_runs")
        if n == number and isinstance(runs, int):
            in_round += runs
    return number, in_round


def runs_since_change(results: list[Entry], agent: str) -> int:
    """Runs of `agent` since the Dev team last ran (since the start, before it ever did)."""
    count = 0
    for entry in reversed(results):
        if isinstance(entry.get("team"), dict):
            break
        if entry.get("stage") == agent:
            count += 1
    return count


def limit_record(limit: Limit, reason: str) -> dict[str, JsonValue]:
    """A decision the hard limits make: the work item ends as failed."""
    return {
        "decision_id": uuid.uuid4().hex,
        "decider": "limit",
        "action": "finish",
        "end_reason": "failed",
        "limit": limit,
        "reason": reason,
        "rule_applied": f"hard limit: {limit}",
    }


def _runs_here(deps: FlowDeps, target: str) -> bool:
    """True when the stage run this task executes is the one `target` works in."""
    current = deps.current_agent()
    if current is None:
        return False
    if target == DEV_TEAM:
        return current in (CODER, DEV_QA)
    return current == target


def build_flow(
    deps: FlowDeps, checkpointer: BaseCheckpointSaver[Any]
) -> CompiledStateGraph[Any, Any, Any, Any]:
    """Compile the work item's graph (with the Dev team subgraph) on a checkpointer."""
    team = _build_team(deps)

    async def collect(state: SdlcState) -> dict[str, Any]:
        new = await deps.signals_after(state.get("inbox_after", 0))
        if not new:
            return {}
        update: dict[str, Any] = {
            "results": [{"signal": signal} for _, signal in new],
            "inbox_after": max(i for i, _ in new),
            "last_input": new[-1][1],
            "unwritten": [*state.get("unwritten", []), *(signal for _, signal in new)],
        }
        answers = [s for _, s in new if s.get("kind") == "answer"]
        if answers:
            update["answer"] = answers[-1].get("text")
        return update

    async def supervisor(
        state: SdlcState,
    ) -> Command[str]:
        results = state.get("results", [])
        used = sum(state.get("usage", []))
        if used >= deps.max_tokens:
            record = limit_record(
                "budget", f"the work item used {used} of its {deps.max_tokens} model tokens"
            )
            return Command(goto="conclude", update={"decisions": [record]})
        facts = await deps.item_facts()
        if facts.get("status") in _ENDED:
            # a person ended the item outside the graph (a cancel) while it worked: nothing left to decide
            ended: dict[str, JsonValue] = {
                "decision_id": uuid.uuid4().hex,
                "decider": "supervisor",
                "action": "ended",
                "reason": f"the work item is {facts.get('status')}",
            }
            return Command(goto="conclude", update={"decisions": [ended]})
        decided_so_far = sum(1 for d in state.get("decisions", []) if d.get("decider") == "supervisor")
        if decided_so_far >= deps.max_decisions:
            record = limit_record(
                "decisions", f"the Supervisor decided {decided_so_far} times on this work item"
            )
            return Command(goto="conclude", update={"decisions": [record]})
        rounds = rounds_started(results)
        # the gates read the whole history (the Supervisor is shown the newest part of it)
        view = SupervisorView(
            incident_id=state.get("incident_id", ""),
            available=deps.available,
            results=results[-_HISTORY:],
            decisions=state.get("decisions", [])[-_DECISIONS:],
            question=state.get("question"),
            answer=state.get("answer"),
            item=facts,
            limits={
                "rounds_left": max(deps.max_rounds - rounds, 0),
                "coder_runs_per_round": deps.max_coder_runs,
                "tokens_left": deps.max_tokens - used,
                "decisions_left": deps.max_decisions - decided_so_far,
            },
            not_allowed=deps.gates.blocked(results, facts),
            guard=lambda d: deps.gates.problems(d, results, facts),
        )
        decided = await deps.supervisor.decide(view)
        record = decided.record()
        decision = decided.decision
        # every decider is held to the gates (the Supervisor's model already had its refusals sent back)
        refused = deps.gates.problems(decision, results, facts)
        if refused:
            raise SupervisorUnavailable(f"the decision was refused: {'; '.join(refused)}")
        update: dict[str, Any] = {
            "decisions": [record],
            "usage": [decided.input_tokens + decided.output_tokens],
        }
        if decision.action == "run" and decision.target is not None:
            target = decision.target
            if target == DEV_TEAM:
                team_round, before = next_team_round(results)
                if team_round > deps.max_rounds:
                    limit = limit_record("rounds", f"the {deps.max_rounds} rounds of coding are spent")
                    return Command(goto="conclude", update={**update, "decisions": [record, limit]})
                update["team_round"] = team_round
                update["team_coder_runs_before"] = before
            elif target not in _REPEATS_ALLOWED and runs_since_change(results, target) >= deps.max_repeats:
                why = f"{target} ran {deps.max_repeats} times without a new change from the Dev team"
                limit = limit_record("repeats", why)
                return Command(goto="conclude", update={**update, "decisions": [record, limit]})
            update["guidance"] = decision.guidance
            if not decision.delay_seconds and _runs_here(deps, target):
                await deps.log_decision(record)
                return Command(goto=target, update=update)
            return Command(goto="dispatch", update={**update, "pending": target})
        if decision.action == "ask_person":
            return Command(goto="hold", update={**update, "question": decision.question, "answer": None})
        if decision.action == "wait":
            return Command(goto="hold", update=update)
        return Command(goto="conclude", update=update)

    async def dispatch(state: SdlcState) -> dict[str, Any]:
        pending = state.get("pending")
        round_ = state.get("team_round") if pending == DEV_TEAM else None
        await deps.write(_last(state), _inputs(state), round_)
        return {"unwritten": []}

    async def await_run(
        state: SdlcState,
    ) -> Command[str]:
        pending = state.get("pending") or ""
        # resumed with the agent whose stage run was admitted (the Coder or Dev QA run inside the Dev team)
        admitted = interrupt({"await": "run", "agent": pending})
        if admitted in (CODER, DEV_QA):
            return Command(goto=DEV_TEAM)
        return Command(goto=admitted if admitted in SUPERVISOR_AGENTS else pending)

    def agent_node(name: str) -> Callable[[SdlcState], Awaitable[dict[str, Any]]]:
        async def run(state: SdlcState) -> dict[str, Any]:
            done = await deps.run_agent(name, state.get("guidance"))
            outcome = done.outcome.model_dump(mode="json")
            return {
                "results": [{"stage": name, "outcome": outcome}],
                "usage": [done.tokens],
                "last_input": outcome,
                "unwritten": [*state.get("unwritten", []), outcome],
                "guidance": None,
                "answer": None,
                "pending": None,
            }

        return run

    async def dev_team(state: SdlcState, config: RunnableConfig) -> Command[str]:
        results = state.get("results", [])
        out = await team.ainvoke(
            {
                "work_item_id": state.get("work_item_id", ""),
                "incident_id": state.get("incident_id", ""),
                "guidance": state.get("guidance"),
                "plan": _plan(results),
                "round": state.get("team_round") or next_team_round(results)[0],
                "coder_runs_before": state.get("team_coder_runs_before") or 0,
                "change_exists": coder_runs(results) > 0,
                "previous": _previous_team(results),
                "tokens_left": deps.max_tokens - sum(state.get("usage", [])),
            },
            config,
        )
        result: Entry = dict(out.get("result") or {"action": "failed", "reason": "the team gave no result"})
        update: dict[str, Any] = {
            "results": [{"team": result}],
            "usage": [sum(out.get("usage", []))],
            "guidance": None,
            "answer": None,
            "pending": None,
        }
        last = result.get("last_outcome")
        if isinstance(last, dict):
            update["last_input"] = last
            update["unwritten"] = [*state.get("unwritten", []), last]
        limit = result.get("limit")
        # the work item's hard limits end it; a round's Coder runs spent is the team's failure, for the Supervisor
        if limit in ("rounds", "budget"):
            record = limit_record(limit, str(result.get("reason") or limit))  # type: ignore[arg-type]
            return Command(goto="conclude", update={**update, "decisions": [record]})
        return Command(goto="collect", update=update)

    async def hold(state: SdlcState) -> dict[str, Any]:
        await deps.write(_last(state), _inputs(state), None)
        return {"unwritten": []}

    async def await_signal(state: SdlcState) -> dict[str, Any]:
        interrupt({"await": "signal", "question": state.get("question")})
        return {}

    async def conclude(state: SdlcState) -> dict[str, Any]:
        await deps.write(_last(state), _inputs(state), None)
        return {"unwritten": []}

    builder: StateGraph[SdlcState, Any, SdlcState, SdlcState] = StateGraph(SdlcState)
    builder.add_node("collect", collect)
    builder.add_node(
        "supervisor", supervisor, destinations=(*SUPERVISOR_AGENTS, DEV_TEAM, "dispatch", "hold", "conclude")
    )
    builder.add_node("dispatch", dispatch)
    builder.add_node("await_run", await_run, destinations=(*SUPERVISOR_AGENTS, DEV_TEAM))
    for name in SUPERVISOR_AGENTS:
        builder.add_node(name, agent_node(name))  # type: ignore[arg-type]
        builder.add_edge(name, "collect")
    builder.add_node(DEV_TEAM, dev_team, destinations=("collect", "conclude"))
    builder.add_node("hold", hold)
    builder.add_node("await_signal", await_signal)
    builder.add_node("conclude", conclude)
    builder.add_edge(START, "collect")
    builder.add_edge("collect", "supervisor")
    builder.add_edge("dispatch", "await_run")
    builder.add_edge("hold", "await_signal")
    builder.add_edge("await_signal", "collect")
    builder.add_edge("conclude", END)
    return builder.compile(checkpointer=checkpointer)


def _build_team(deps: FlowDeps) -> CompiledStateGraph[Any, Any, Any, Any]:
    """The Dev team: the Lead decides, the Coder and Dev QA run, until the team has a result for the Supervisor."""

    def own_coder_runs(state: TeamState) -> int:
        return sum(1 for r in state.get("team_results", []) if r.get("stage") == CODER)

    def result_of(state: TeamState, action: str, reason: str, **extra: JsonValue) -> Entry:
        team_results = state.get("team_results", [])
        last = team_results[-1].get("outcome") if team_results else None
        return {
            "action": action,
            "reason": reason,
            "round": state.get("round", 1),
            "coder_runs": own_coder_runs(state),
            "last_outcome": last if isinstance(last, dict) else None,
            **extra,
        }

    async def lead(
        state: TeamState,
    ) -> Command[str]:
        used = sum(state.get("usage", []))
        tokens_left = state.get("tokens_left", deps.max_tokens)
        if used >= tokens_left:
            result = result_of(state, "failed", "the work item's model tokens are spent", limit="budget")
            return Command(goto=END, update={"result": result})
        in_round = state.get("coder_runs_before", 0) + own_coder_runs(state)
        view = LeadView(
            incident_id=state.get("incident_id", ""),
            guidance=state.get("guidance"),
            plan=state.get("plan", {}),
            team_results=state.get("team_results", []),
            previous_result=state.get("previous"),
            coder_runs_before=state.get("coder_runs_before", 0),
            change_exists=bool(state.get("change_exists")),
            decisions=state.get("lead_decisions", []),
            limits={
                "round": state.get("round", 1),
                "coder_runs_left_in_this_round": max(deps.max_coder_runs - in_round, 0),
                "tokens_left": tokens_left - used,
            },
        )
        decided = await deps.lead.decide(view)
        record = decided.record()
        decision = decided.decision
        update: dict[str, Any] = {
            "lead_decisions": [record],
            "usage": [decided.input_tokens + decided.output_tokens],
        }
        if decision.action in TEAM_RESULTS:
            extra: dict[str, JsonValue] = {"question": decision.question} if decision.question else {}
            update["result"] = result_of(state, decision.action, decision.reason, **extra)
            # the Lead reports to the Supervisor: the report is in the audit log like every decision
            await deps.log_decision(record)
            return Command(goto=END, update=update)
        target = CODER if decision.action == "run_coder" else DEV_QA
        if target == CODER:
            if in_round >= deps.max_coder_runs:
                # a hard limit (crashed runs count): the team reports failure to the Supervisor
                round_no = state.get("round", 1)
                reason = f"the Coder ran {in_round} times in round {round_no} (the most a round allows)"
                update["result"] = result_of(state, "failed", reason, limit="coder_runs")
                await deps.log_decision(record)
                return Command(goto=END, update=update)
            update["coder_guidance"] = decision.guidance
        if deps.current_agent() == target:
            await deps.log_decision(record)
            return Command(goto=target, update=update)
        return Command(goto="team_dispatch", update={**update, "pending": target})

    async def team_dispatch(state: TeamState) -> dict[str, Any]:
        pending = state.get("pending")
        team_results = state.get("team_results", [])
        last = team_results[-1].get("outcome") if team_results else None
        decisions = state.get("lead_decisions", [])
        record = {**decisions[-1], "target": pending} if decisions else {"target": pending}
        await deps.write(
            record,
            [last] if isinstance(last, dict) else [],
            state.get("round", 1) if pending == CODER else None,
        )
        return {}

    async def team_await(state: TeamState) -> Command[str]:
        pending = state.get("pending") or CODER
        admitted = interrupt({"await": "run", "agent": pending})
        return Command(goto=admitted if admitted in (CODER, DEV_QA) else pending)

    def member(name: str) -> Callable[[TeamState], Awaitable[dict[str, Any]]]:
        async def run(state: TeamState) -> dict[str, Any]:
            guidance = state.get("coder_guidance") if name == CODER else None
            done = await deps.run_agent(name, guidance)
            return {
                "team_results": [{"stage": name, "outcome": done.outcome.model_dump(mode="json")}],
                "usage": [done.tokens],
                "coder_guidance": None,
                "pending": None,
            }

        return run

    builder: StateGraph[TeamState, Any, TeamState, TeamState] = StateGraph(TeamState)
    builder.add_node("lead", lead, destinations=(CODER, DEV_QA, "team_dispatch", END))
    builder.add_node("team_dispatch", team_dispatch)
    builder.add_node("team_await", team_await, destinations=(CODER, DEV_QA))
    builder.add_node(CODER, member(CODER))  # type: ignore[arg-type]
    builder.add_node(DEV_QA, member(DEV_QA))  # type: ignore[arg-type]
    builder.add_edge(START, "lead")
    builder.add_edge("team_dispatch", "team_await")
    builder.add_edge(CODER, "lead")
    builder.add_edge(DEV_QA, "lead")
    return builder.compile()


def _inputs(state: SdlcState) -> list[Entry]:
    """What happened since the last write, oldest first (at least the newest input, when there is one)."""
    unwritten = state.get("unwritten") or []
    if unwritten:
        return list(unwritten)
    last = state.get("last_input")
    return [last] if last else []


def _last(state: SdlcState) -> Record:
    decisions = state.get("decisions", [])
    if not decisions:
        raise RuntimeError("no decision to carry out")
    return decisions[-1]


def _plan(results: list[Entry]) -> Entry:
    """The newest plan in the history, for the Dev Lead."""
    for entry in reversed(results):
        outcome = entry.get("outcome")
        if (
            entry.get("stage") == "planner"
            and isinstance(outcome, dict)
            and outcome.get("kind") == "plan_ready"
        ):
            return {k: outcome.get(k) for k in ("plan", "affected_files", "acceptance_criteria", "test_hint")}
    return {}


__all__ = ["TARGET_STATUS", "AgentRun", "FlowDeps", "LeadPort", "SupervisorPort", "build_flow", "coder_runs"]


def _previous_team(results: list[Entry]) -> Entry | None:
    """The newest Dev team result in the history (the team runs again after a question, blockers or CI)."""
    for entry in reversed(results):
        team = entry.get("team")
        if isinstance(team, dict):
            return team
    return None
