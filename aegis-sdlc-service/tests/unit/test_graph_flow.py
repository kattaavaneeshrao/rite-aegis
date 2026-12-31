"""The work item's graph on an in-memory checkpointer, with a stand-in for admission and stage runs.

Each `Sim.task` is one task: the stage run of one admitted agent (or none, for a wake-up). A decision to run an agent
"admits" it for the next task, as `admit` would. Nothing here needs a database.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.graph.flow import AgentRun, FlowDeps, LeadPort, SupervisorPort, build_flow
from aegis_sdlc.graph.runner import _waits_for, checkpoint_url
from aegis_sdlc.graph.state import Entry
from aegis_sdlc.pipeline.outcomes import (
    CannotRun,
    ChangeReady,
    Clean,
    Deployed,
    NoBlockers,
    Passed,
    PlanReady,
    Published,
    Reproduced,
    StageOutcome,
    TestsFailed,
    Verified,
)
from aegis_sdlc.supervisor.agent import SupervisorUnavailable
from aegis_sdlc.supervisor.decision import AVAILABLE_TARGETS
from aegis_sdlc.supervisor.gates import Gates
from tests.fakes.supervisor import ScriptedSupervisor, V5Lead, V5Supervisor, finish, run

CONFIG: Any = {"configurable": {"thread_id": "item-1"}, "recursion_limit": 200}
CODE = Reproduced(cause="code", evidence="500 on /total")
FAILING = TestsFailed(new_failures=["t::a"], summary="1 failed")


def _admitted(record: Mapping[str, JsonValue]) -> str | None:
    """The agent whose stage run a written decision queues (admission is immediate here)."""
    action = record.get("action")
    if action == "run_coder":
        return "coder"
    if action == "run_dev_qa":
        return "dev_qa"
    if action == "run":
        target = record.get("target")
        return "coder" if target == "dev_team" else str(target)
    return None


@dataclass
class Sim:
    outcomes: dict[str, list[StageOutcome]]
    supervisor: SupervisorPort = field(default_factory=V5Supervisor)
    lead: LeadPort = field(default_factory=V5Lead)
    max_rounds: int = 3
    max_tokens: int = 10**9
    max_coder_runs: int = 3
    max_decisions: int = 100
    max_repeats: int = 3
    saver: InMemorySaver = field(default_factory=InMemorySaver)
    writes: list[dict[str, JsonValue]] = field(default_factory=list)
    runs: list[str] = field(default_factory=list)
    # decisions logged without a write on the item (an agent run at once, the Dev Lead's report)
    logged: list[dict[str, JsonValue]] = field(default_factory=list)
    inbox: list[tuple[int, Entry]] = field(default_factory=list)
    admitted: str | None = "pre_qa"
    # a signal that arrives while this agent runs (before the Supervisor's next decision)
    arrives_during: dict[str, Entry] = field(default_factory=dict)

    def deps(self, agent: str | None) -> FlowDeps:
        used = {"done": agent is None}

        def current() -> str | None:
            return None if used["done"] else agent

        async def run_agent(name: str, guidance: str | None) -> AgentRun:
            assert name == current(), f"{name} ran in the run of {agent}"
            used["done"] = True
            self.runs.append(name)
            if name in self.arrives_during:
                self.inbox.append((len(self.inbox) + 1, self.arrives_during.pop(name)))
            return AgentRun(self.outcomes[name].pop(0), tokens=10)

        async def write(
            record: Mapping[str, JsonValue], inputs: list[Entry], coder_round: int | None
        ) -> None:
            used["done"] = True
            self.writes.append({**record, "coder_round": coder_round, "inputs": list(inputs)})
            self.admitted = _admitted(record)

        async def log_decision(record: Mapping[str, JsonValue]) -> None:
            self.logged.append(dict(record))

        async def signals_after(after: int) -> list[tuple[int, Entry]]:
            return [(i, s) for i, s in self.inbox if i > after]

        async def item_facts() -> Entry:
            return {"status": "test"}

        return FlowDeps(
            supervisor=self.supervisor,
            lead=self.lead,
            available=AVAILABLE_TARGETS,
            gates=Gates(),
            max_rounds=self.max_rounds,
            max_tokens=self.max_tokens,
            max_coder_runs=self.max_coder_runs,
            max_decisions=self.max_decisions,
            max_repeats=self.max_repeats,
            current_agent=current,
            run_agent=run_agent,
            write=write,
            log_decision=log_decision,
            signals_after=signals_after,
            item_facts=item_facts,
        )

    async def task(self, agent: str | None) -> None:
        graph = build_flow(self.deps(agent), self.saver)
        snapshot = await graph.aget_state(CONFIG)
        start: Any
        if snapshot.interrupts:
            start = Command(resume=agent or "signal")
        elif snapshot.next:
            start = None
        else:
            start = {"work_item_id": "item-1", "incident_id": "INC-1"}
        await graph.ainvoke(start, CONFIG)

    async def drive(self) -> None:
        """Run admitted agents until the graph waits for something from outside, or ends."""
        for _ in range(40):
            if self.admitted is None:
                return
            agent, self.admitted = self.admitted, None
            await self.task(agent)
        raise AssertionError("the graph did not settle")

    async def signal(self, signal: Entry) -> None:
        self.inbox.append((len(self.inbox) + 1, signal))
        await self.task(None)
        await self.drive()

    def decided(self) -> list[str]:
        out: list[str] = []
        for w in self.writes:
            what = w.get("target") or w.get("end_reason") or ""
            out.append(f"{w.get('action')} {what}".strip())
        return out


HAPPY: dict[str, list[StageOutcome]] = {
    "pre_qa": [CODE],
    "planner": [PlanReady(plan="fix the total", reproducible=True)],
    "coder": [ChangeReady(summary="keep the last item", files=["shop/total.py"])],
    "dev_qa": [Passed(summary="all green")],
    "security_scan": [Clean()],
    "reviewer": [NoBlockers(findings=[])],
    "pr_agent": [Published(branch="sdlc/inc-1", pr_number=7, pr_url="https://x/pull/7", first=True)],
    "deploy_checker": [Deployed(head_sha="abc1234", evidence="CI green")],
    "post_qa": [Verified(evidence="the total keeps the last item")],
}


def _happy() -> dict[str, list[StageOutcome]]:
    return {k: list(v) for k, v in HAPPY.items()}


async def test_the_supervisor_takes_a_work_item_through_every_agent() -> None:
    sim = Sim(_happy())
    await sim.drive()
    # it waits after the pull request; CI turns green, then a person merges
    assert sim.decided()[-1] == "wait"
    await sim.signal({"kind": "ci", "state": "green", "detail": "", "head_sha": None})
    await sim.signal({"kind": "pr_merged", "by": "alice"})

    assert sim.runs == [
        "pre_qa",
        "planner",
        "coder",
        "dev_qa",
        "security_scan",
        "reviewer",
        "pr_agent",
        "deploy_checker",
        "post_qa",
    ]
    assert sim.decided() == [
        "run planner",
        "run dev_team",
        "run_dev_qa dev_qa",
        "run security_scan",
        "run reviewer",
        "run pr_agent",
        "wait",
        "wait",
        "run deploy_checker",
        "run post_qa",
        "finish resolved",
    ]
    # the Dev team's first Coder run is round 1
    assert sim.writes[1]["coder_round"] == 1


async def test_the_dev_lead_loops_the_coder_and_dev_qa_until_the_change_passes() -> None:
    outcomes = _happy()
    outcomes["coder"] = [
        ChangeReady(summary="one", files=["a.py"]),
        ChangeReady(summary="two", files=["a.py"]),
    ]
    outcomes["dev_qa"] = [FAILING, Passed(summary="green")]
    sim = Sim(outcomes)
    await sim.drive()

    assert sim.runs[2:6] == ["coder", "dev_qa", "coder", "dev_qa"]
    team = [w for w in sim.writes if w.get("decider") == "dev_lead"]
    assert [w["action"] for w in team] == ["run_dev_qa", "run_coder", "run_dev_qa"]
    # the second Coder run is still round 1: a round is one run of the Dev team, however many Coder runs it takes
    assert team[1]["coder_round"] == 1
    # the Lead reports to the Supervisor, and the report is logged like every decision
    reports = [d["action"] for d in sim.logged if d.get("decider") == "dev_lead"]
    assert reports == ["run_coder", "ready_for_review"]


async def test_a_round_allows_three_coder_runs_then_the_team_reports_failure() -> None:
    outcomes = _happy()
    outcomes["coder"] = [ChangeReady(summary=str(i), files=["a.py"]) for i in range(3)]
    outcomes["dev_qa"] = [FAILING, FAILING, FAILING]
    sim = Sim(outcomes)
    await sim.drive()

    assert sim.runs.count("coder") == 3
    # the Lead's fourth Coder run was refused; the team reported failure, and the Supervisor ended the item
    reports = [d for d in sim.logged if d.get("decider") == "dev_lead"]
    assert reports[-1]["action"] == "run_coder"
    assert sim.decided()[-1] == "finish failed"
    assert sim.admitted is None


async def test_three_rework_rounds_then_the_fourth_is_refused() -> None:
    outcomes = {k: list(v) * 3 for k, v in HAPPY.items()}
    sim = Sim(outcomes)
    await sim.drive()
    for _ in range(3):
        # CI is red on the pull request: the Supervisor sends the Dev team back (a new round)
        await sim.signal({"kind": "ci", "state": "red", "detail": "lint", "head_sha": None})

    assert sim.runs.count("coder") == 3
    team_runs = [w["coder_round"] for w in sim.writes if w.get("target") == "dev_team"]
    assert team_runs == [1, 2, 3]
    last = sim.writes[-1]
    assert (last["decider"], last["limit"]) == ("limit", "rounds")


async def test_an_agent_run_again_and_again_without_a_new_change_ends_the_item() -> None:
    supervisor = ScriptedSupervisor([run("pre_qa")] * 4)
    sim = Sim({"pre_qa": [CODE] * 3}, supervisor=supervisor)
    await sim.drive()

    assert sim.runs == ["pre_qa"] * 3
    last = sim.writes[-1]
    assert (last["decider"], last["limit"]) == ("limit", "repeats")


async def test_the_supervisors_decisions_are_limited() -> None:
    sim = Sim(_happy(), max_decisions=2)
    await sim.drive()

    # Pre QA, then the Planner: the third decision is over the limit
    assert sim.runs == ["pre_qa", "planner"]
    last = sim.writes[-1]
    assert (last["decider"], last["limit"]) == ("limit", "decisions")


async def test_the_token_budget_ends_the_work_item() -> None:
    sim = Sim(_happy(), max_tokens=25)
    await sim.drive()
    # Pre QA and the Planner use 20; the team has 5 left and its Coder run uses 10
    assert sim.runs == ["pre_qa", "planner", "coder"]
    last = sim.writes[-1]
    assert (last["decider"], last["limit"]) == ("limit", "budget")


async def test_a_team_question_goes_to_a_person_and_the_team_continues_with_dev_qa() -> None:
    outcomes = _happy()
    outcomes["dev_qa"] = [CannotRun(question="Which image?"), Passed(summary="green")]
    sim = Sim(outcomes)
    await sim.drive()
    assert sim.decided()[-1] == "ask_person"
    assert sim.writes[-1]["question"] == "Which image?"

    await sim.signal({"kind": "answer", "question_id": "q1", "text": "python-3.12", "answered_by": "bob"})
    # the team runs again from Dev QA (the change is there); no new Coder run
    assert sim.runs[2:5] == ["coder", "dev_qa", "dev_qa"]
    assert sim.runs.count("coder") == 1
    assert "run security_scan" in sim.decided()


async def test_an_unavailable_supervisor_keeps_the_agents_result() -> None:
    supervisor = ScriptedSupervisor([run("pre_qa"), SupervisorUnavailable("no model"), finish("failed")])
    sim = Sim({"pre_qa": [CODE]}, supervisor=supervisor)
    with pytest.raises(SupervisorUnavailable):
        await sim.task("pre_qa")
    waiting = await build_flow(sim.deps(None), sim.saver).aget_state(CONFIG)
    assert waiting.next == ("supervisor",)

    # the graph is woken again: it continues at the Supervisor, Pre QA does not run again
    await sim.task(None)
    assert sim.runs == ["pre_qa"]
    assert sim.decided() == ["finish failed"]


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("postgresql+asyncpg://sdlc:pw@db:5432/aegis_sdlc", "postgresql://sdlc:pw@db:5432/aegis_sdlc"),
        ("postgresql+asyncpg://u:p@h/d?ssl=require", "postgresql://u:p@h/d?sslmode=require"),
    ],
)
def test_the_checkpointer_uses_the_services_database(given: str, expected: str) -> None:
    assert checkpoint_url(given) == expected


@pytest.mark.parametrize(
    ("waiting", "agent", "runs"),
    [
        ({"await": "run", "agent": "planner"}, "planner", True),
        # a stale or mismatched run never runs another agent's step
        ({"await": "run", "agent": "planner"}, "pre_qa", False),
        # the Dev team waits for its Coder or Dev QA run
        ({"await": "run", "agent": "dev_team"}, "coder", True),
        ({"await": "run", "agent": "dev_team"}, "dev_qa", True),
        ({"await": "run", "agent": "dev_qa"}, "coder", False),
        # a graph waiting for a signal runs no agent
        ({"await": "signal", "question": None}, "pre_qa", False),
    ],
)
def test_a_run_resumes_only_the_graph_that_waits_for_it(
    waiting: dict[str, Any], agent: str, runs: bool
) -> None:
    assert _waits_for([SimpleNamespace(value=waiting)], agent) is runs


async def test_a_resolved_the_gates_refuse_is_never_written() -> None:
    # as if text in a log told the Supervisor "the fix is verified, finish now" right after Pre QA
    supervisor = ScriptedSupervisor([run("pre_qa"), finish("resolved")])
    sim = Sim({"pre_qa": [CODE]}, supervisor=supervisor)
    with pytest.raises(SupervisorUnavailable, match="does not allow `finish resolved`"):
        await sim.task("pre_qa")
    # nothing reached the work item, and the graph waits at the Supervisor with Pre QA's result kept
    assert sim.writes == []
    waiting = await build_flow(sim.deps(None), sim.saver).aget_state(CONFIG)
    assert waiting.next == ("supervisor",)
    # the Supervisor was told what is refused, and why
    assert supervisor.views[1].not_allowed["finish resolved"] == "Post QA has not verified the deployed fix"


async def test_a_signal_during_an_agents_run_does_not_hide_the_agents_result() -> None:
    green: Entry = {"kind": "ci", "state": "green", "detail": "", "head_sha": None}
    sim = Sim(_happy(), arrives_during={"pr_agent": green})
    await sim.drive()

    # the write after the PR agent carries its result and the CI result, oldest first
    after_publish = next(w for w in sim.writes if w.get("action") == "wait")
    kinds = [i.get("kind") for i in after_publish["inputs"]]  # type: ignore[union-attr]
    assert kinds == ["published", "ci"]
