"""Supervisor Lab, the logic behind the screens (`app.py`): a playground for the whole graph (the Supervisor, every
agent and the Dev team), and a read-only monitor of real work items.

The playground runs the real graph (`aegis_sdlc.graph.flow`) with the real Supervisor and Dev Lead (their models
through the Aegis gateway), on an in-memory checkpointer. The agents' results are the ones you script, and signals
from outside (CI, a merge, change requests, a person's answer) are the ones you send. Admission is immediate: a run
the Supervisor or the Lead queues starts on the next step. Nothing is written to a database: what the service would
write on the work item is computed (`aegis_sdlc.graph.project.to_item_decision`) and shown.

The monitor only reads: work items, stage runs, the decisions in the audit log, questions, events, and the LangGraph
checkpoints of a work item's thread.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# psycopg's async connections need the selector event loop on Windows
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())  # type: ignore[attr-defined]

import sqlalchemy as sa
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command

import aegis_sdlc.prompts as aegis_prompts
from aegis_sdlc.ai.gateway import llm_client_from_settings
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.database import create_engine
from aegis_sdlc.core.domain import WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.dev_team import lead as lead_module
from aegis_sdlc.dev_team.lead import DevLead
from aegis_sdlc.graph.flow import AgentRun, FlowDeps, build_flow
from aegis_sdlc.graph.project import read_input, to_item_decision
from aegis_sdlc.graph.runner import checkpoint_url
from aegis_sdlc.graph.state import SdlcState
from aegis_sdlc.pipeline.machine import ItemState, Limits
from aegis_sdlc.pipeline.outcomes import (
    Blockers,
    CannotRun,
    ChangeReady,
    Clean,
    Deployed,
    Failed,
    Finding,
    NeedsInfo,
    NoBlockers,
    NotDeployed,
    NotReproduced,
    NotVerified,
    NotYet,
    Passed,
    PlanReady,
    Published,
    Reproduced,
    StageError,
    StageOutcome,
    TestsFailed,
    Verified,
    parse_input,
)
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.supervisor import agent as supervisor_module
from aegis_sdlc.supervisor.agent import Supervisor, SupervisorView
from aegis_sdlc.supervisor.decision import AVAILABLE_TARGETS
from aegis_sdlc.supervisor.gates import Gates
from aegis_sdlc.supervisor.model_call import DecisionUnavailable, Instructions

REPO = Path(__file__).resolve().parents[2]
# the prompt files of the installed service (in a container: the package in the image, with rules.md mounted from the repo)
PROMPTS = Path(aegis_prompts.__file__).resolve().parent
SUPERVISOR_RULES = PROMPTS / "supervisor" / "rules.md"
LEAD_RULES = PROMPTS / "dev_lead" / "rules.md"
AGENT_KEYS = (
    "sdlc_supervisor",
    "sdlc_dev_lead",
    "sdlc_pre_qa",
    "sdlc_planner",
    "sdlc_coder",
    "sdlc_reviewer",
    "sdlc_post_qa",
)
MAX_STEPS = 40


def run[T](coro: Any) -> T:
    """Run one coroutine to the end (Streamlit runs the script without an event loop)."""
    result: T = asyncio.run(coro)
    return result


def to_json(value: Any) -> Any:
    """A JSON-safe copy (checkpoints can hold values JSON does not know)."""
    return json.loads(json.dumps(value, default=str))


# ---------------------------------------------------------------- settings


def read_env_file(path: Path) -> dict[str, str]:
    """`KEY=VALUE` lines of a .env file (comments and blank lines skipped, surrounding quotes removed)."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_settings(env: Mapping[str, str]) -> Settings:
    """Settings from these `SDLC_*` values (they replace whatever the process environment had)."""
    for key in [k for k in os.environ if k.startswith("SDLC_")]:
        del os.environ[key]
    os.environ.update({k: v for k, v in env.items() if k.startswith("SDLC_") and v != ""})
    return Settings()  # type: ignore[call-arg]


# ---------------------------------------------------------------- what the agents report

AGENTS = (
    "pre_qa",
    "planner",
    "coder",
    "dev_qa",
    "security_scan",
    "reviewer",
    "pr_agent",
    "deploy_checker",
    "post_qa",
)


def _finding(text: str) -> list[Finding]:
    return [Finding(source="lab", severity="blocker", message=text)]


# `agent -> {kind -> outcome from the row's text}`
OUTCOMES: dict[str, dict[str, Callable[[str], StageOutcome]]] = {
    "pre_qa": {
        "reproduced (code)": lambda t: Reproduced(cause="code", evidence=t, summary=t[:200]),
        "reproduced (environment)": lambda t: Reproduced(cause="environment", evidence=t, summary=t[:200]),
        "not reproduced": lambda t: NotReproduced(reason=t),
        "needs info": lambda t: NeedsInfo(question=t),
        "failed": lambda t: Failed(reason=t),
    },
    "planner": {
        "plan ready": lambda t: PlanReady(plan=t, reproducible=True),
        "needs info": lambda t: NeedsInfo(question=t),
        "failed": lambda t: Failed(reason=t),
    },
    "coder": {
        "change ready": lambda t: ChangeReady(summary=t, files=["src/app.py"]),
        "needs info": lambda t: NeedsInfo(question=t),
        "failed": lambda t: Failed(reason=t),
    },
    "dev_qa": {
        "passed": lambda t: Passed(summary=t),
        "tests failed": lambda t: TestsFailed(new_failures=["tests/test_app.py::test_fix"], summary=t),
        "cannot run (question)": lambda t: CannotRun(question=t),
    },
    "security_scan": {
        "clean": lambda t: Clean(),
        "blockers": lambda t: Blockers(findings=_finding(t)),
    },
    "reviewer": {
        "no blockers": lambda t: NoBlockers(findings=[]),
        "blockers": lambda t: Blockers(findings=_finding(t)),
    },
    "pr_agent": {
        "published": lambda t: Published(
            branch="sdlc/lab",
            pr_number=1,
            pr_url="https://example.test/pull/1",
            first=True,
            head_sha="abc1234",
        ),
        "failed": lambda t: Failed(reason=t),
    },
    "deploy_checker": {
        "deployed": lambda t: Deployed(head_sha="abc1234", evidence=t),
        "not yet": lambda t: NotYet(waiting_for=t or "the deployment", since="2026-01-01T00:00:00Z"),
        "not deployed": lambda t: NotDeployed(reason=t),
    },
    "post_qa": {
        "verified": lambda t: Verified(evidence=t),
        "not verified": lambda t: NotVerified(details=t),
    },
}
# every agent can also fail to run at all
for _kinds in OUTCOMES.values():
    _kinds["error (could not run)"] = lambda t: StageError(detail=t)

OUTCOME_CHOICES = tuple(f"{agent} · {kind}" for agent in AGENTS for kind in OUTCOMES[agent])


def make_outcome(choice: str, text: str) -> tuple[str, StageOutcome]:
    """`(agent, outcome)` from a row of the playground's table (`choice` is one of `OUTCOME_CHOICES`)."""
    agent, kind = choice.split(" · ", 1)
    return agent, OUTCOMES[agent][kind](text.strip() or "(no text)")


DEFAULT_SCRIPT: list[dict[str, str]] = [
    {"outcome": "pre_qa · reproduced (code)", "text": "POST /orders returns 500: KeyError 'discount'"},
    {"outcome": "planner · plan ready", "text": "Default the discount to 0 in orders/total.py"},
    {"outcome": "coder · change ready", "text": "Use .get('discount', 0)"},
    {"outcome": "dev_qa · tests failed", "text": "test_total_without_discount still fails"},
    {"outcome": "coder · change ready", "text": "Also default it in the serializer"},
    {"outcome": "dev_qa · passed", "text": "all tests green"},
    {"outcome": "security_scan · clean", "text": ""},
    {"outcome": "reviewer · no blockers", "text": ""},
    {"outcome": "pr_agent · published", "text": ""},
    {"outcome": "deploy_checker · deployed", "text": "the new build serves the fix"},
    {"outcome": "post_qa · verified", "text": "POST /orders returns 201 without a discount"},
]

# ---------------------------------------------------------------- signals from outside

SIGNALS: dict[str, Callable[[str], dict[str, JsonValue]]] = {
    "a person answers": lambda t: {
        "kind": "answer",
        "question_id": "lab",
        "text": t,
        "answered_by": "lab user",
    },
    "CI green": lambda t: {"kind": "ci", "state": "green", "detail": t, "head_sha": None},
    "CI red": lambda t: {"kind": "ci", "state": "red", "detail": t, "head_sha": None},
    "changes requested on the PR": lambda t: {"kind": "changes_requested", "by": "lab user", "comments": [t]},
    "PR merged": lambda t: {"kind": "pr_merged", "by": "lab user"},
    "PR closed": lambda t: {"kind": "pr_closed", "by": "lab user"},
    "nobody answered in time": lambda t: {"kind": "no_answer"},
    "no CI result in time": lambda t: {"kind": "ci_timeout"},
}


def make_signal(choice: str, text: str) -> dict[str, JsonValue]:
    """A signal as the service keeps it (checked against the contract's models)."""
    signal = SIGNALS[choice](text.strip())
    parse_input(signal)
    return signal


# ---------------------------------------------------------------- playground


@dataclass
class Entry:
    """One line of the playground's timeline."""

    kind: str  # decision | lead | agent | written | signal | paused
    title: str
    data: dict[str, Any] = field(default_factory=dict)


def _target(record: Mapping[str, JsonValue]) -> str | None:
    action = record.get("action")
    if action == "run_coder":
        return "coder"
    if action == "run_dev_qa":
        return "dev_qa"
    if action == "run":
        target = record.get("target")
        return "coder" if target == "dev_team" else str(target)
    return None


def _what(record: Mapping[str, JsonValue]) -> str:
    action = str(record.get("action"))
    if action == "run":
        return f"run {record.get('target')}"
    if action == "ask_person":
        return f"ask a person: {record.get('question')}"
    if action == "wait":
        waiting = record.get("waiting_for")
        return f"wait for {', '.join(str(w) for w in waiting)}" if isinstance(waiting, list) else "wait"
    if action == "finish":
        return f"finish as {record.get('end_reason')}"
    return action.replace("_", " ")


class _Watched:
    """The Supervisor or the Dev Lead as the playground uses it: records each decision, or simulates an outage."""

    def __init__(self, lab: Playground, who: str, decider: Any, model_down: bool) -> None:
        self._lab = lab
        self._who = who
        self._decider = decider
        self._down = model_down

    async def decide(self, view: Any) -> Any:
        if self._down or self._decider is None:
            why = "simulated: the model is down" if self._down else f"no {self._who} model configured"
            self._lab.timeline.append(Entry("paused", f"Waiting for the {self._who}'s model ({why})"))
            raise DecisionUnavailable(why)
        try:
            decided = await self._decider.decide(view)
        except DecisionUnavailable as exc:
            self._lab.timeline.append(Entry("paused", f"Waiting for the {self._who}'s model: {exc}"))
            raise
        record = decided.record()
        seen: dict[str, Any]
        if isinstance(view, SupervisorView):
            seen = {"results": list(view.results), "question": view.question, "answer": view.answer}
        else:
            seen = {
                "team results": list(view.team_results),
                "guidance": view.guidance,
                "previous": view.previous_result,
            }
        self._lab.timeline.append(
            Entry(
                "decision" if self._who == "Supervisor" else "lead",
                f"{self._who}: {_what(record)}  ·  rule {record.get('rule_applied') or '-'}",
                {
                    **record,
                    "tokens": {"input": decided.input_tokens, "output": decided.output_tokens},
                    "refused replies before this one": list(decided.refused),
                    "what it saw": seen,
                    "limits it was given": view.limits,
                },
            )
        )
        return decided


@dataclass
class Playground:
    """One simulated work item: an in-memory checkpointer, a timeline, and the agents' scripted results."""

    incident_id: str = "INC-LAB-1"
    thread_id: str = field(default_factory=lambda: f"lab-{uuid.uuid4().hex[:8]}")
    saver: InMemorySaver = field(default_factory=InMemorySaver)
    timeline: list[Entry] = field(default_factory=list)
    scripts: dict[str, list[StageOutcome]] = field(default_factory=dict)
    runs: dict[str, int] = field(default_factory=dict)
    inbox: list[tuple[int, dict[str, JsonValue]]] = field(default_factory=list)
    admitted: str | None = "pre_qa"
    item: ItemState = field(default_factory=lambda: ItemState(status=WorkItemStatus.PRE_QA, round=0))
    max_rounds: int = 3
    max_tokens: int = 2_000_000
    # simulate an outage of the Supervisor's or the Dev Lead's model
    supervisor_down: bool = False
    lead_down: bool = False

    @property
    def config(self) -> Any:
        return {"configurable": {"thread_id": self.thread_id}, "recursion_limit": 200}

    def set_script(self, rows: list[tuple[str, StageOutcome]]) -> None:
        """Each agent's results in order (after an agent's last one, that one repeats)."""
        self.scripts = {}
        for agent, outcome in rows:
            self.scripts.setdefault(agent, []).append(outcome)

    def _deps(self, agent: str | None, deciders: tuple[Any, Any] | None = None) -> FlowDeps:
        """The graph's dependencies for one task; without `deciders`, for reading the graph only."""
        used = {"done": agent is None}
        supervisor_port: Any = _NoModel()
        lead_port: Any = _NoModel()
        if deciders is not None:
            supervisor_port = _Watched(self, "Supervisor", deciders[0], self.supervisor_down)
            lead_port = _Watched(self, "Dev Lead", deciders[1], self.lead_down)

        def current() -> str | None:
            return None if used["done"] else agent

        async def run_agent(name: str, guidance: str | None) -> AgentRun:
            used["done"] = True
            script = self.scripts.get(name) or [StageError(detail=f"no result scripted for {name}")]
            n = self.runs.get(name, 0)
            outcome = script[min(n, len(script) - 1)]
            self.runs[name] = n + 1
            self.timeline.append(
                Entry(
                    "agent",
                    f"{name} run {n + 1}: {outcome.kind}",
                    {"guidance it got": guidance, "outcome": outcome.model_dump(mode="json")},
                )
            )
            return AgentRun(outcome)

        async def write(record: Mapping[str, JsonValue], inputs: list[Any], coder_round: int | None) -> None:
            used["done"] = True
            self.admitted = _target(record)
            earlier = [e for e in (read_input(i) for i in inputs[:-1]) if e is not None]
            try:
                decision = to_item_decision(
                    self.item,
                    record,
                    read_input(inputs[-1]) if inputs else None,
                    Limits(self.max_rounds),
                    coder_round=coder_round,
                    earlier=earlier,
                )
            except ValueError as exc:
                self.timeline.append(Entry("written", f"Nothing written: {exc}", to_json(dict(record))))
                return
            status = decision.queue or decision.status or self.item.status
            self.item = dataclasses.replace(
                self.item,
                status=status,
                round=decision.round if decision.round is not None else self.item.round,
                pr_url=decision.update.pr_url or self.item.pr_url,
                head_sha=decision.update.head_sha or self.item.head_sha,
            )
            update = {k: v for k, v in vars(decision.update).items() if v is not None}
            where = (
                f"queued for {decision.queue.value}"
                if decision.queue
                else (decision.status.value if decision.status else "stays as it is")
            )
            self.timeline.append(
                Entry(
                    "written",
                    f"Written on the work item: {where}",
                    to_json(
                        {
                            "label (audit log)": decision.label,
                            "reason": decision.rationale,
                            "round": decision.round,
                            "events to Aegis": [
                                {"type": e.type.value, "data": e.data} for e in decision.events
                            ],
                            "question": decision.question.question if decision.question else None,
                            "work item fields": update,
                        }
                    ),
                )
            )

        async def log_decision(record: Mapping[str, JsonValue]) -> None:
            return None

        async def signals_after(after: int) -> list[tuple[int, Any]]:
            return [(i, s) for i, s in self.inbox if i > after]

        async def item_facts() -> Any:
            return {"status": self.item.status.value, "round": self.item.round, "pr_url": self.item.pr_url}

        return FlowDeps(
            supervisor=supervisor_port,
            lead=lead_port,
            available=AVAILABLE_TARGETS,
            gates=Gates(),
            max_rounds=self.max_rounds,
            max_tokens=self.max_tokens,
            current_agent=current,
            run_agent=run_agent,
            write=write,
            log_decision=log_decision,
            signals_after=signals_after,
            item_facts=item_facts,
        )

    async def _task(self, agent: str | None, supervisor: Any, lead: Any) -> bool:
        """One task (one admitted run, or a wake-up). False when a decider's model was unavailable."""
        graph = build_flow(self._deps(agent, (supervisor, lead)), self.saver)
        snapshot = await graph.aget_state(self.config)
        start: Any
        if snapshot.interrupts:
            start = Command(resume=agent or "signal")
        elif snapshot.next:
            start = None
        else:
            start = {"work_item_id": self.thread_id, "incident_id": self.incident_id}
        try:
            await graph.ainvoke(start, self.config)
        except DecisionUnavailable:
            return False
        return True

    async def advance(self, supervisor: Any, lead: Any, *, wake: bool = False) -> None:
        """Run admitted agents until the work item waits for something from outside, pauses, or ends.

        `wake` first continues the graph without a run (after a signal, or when a model is back).
        """
        if wake and not await self._task(None, supervisor, lead):
            return
        for _ in range(MAX_STEPS):
            if self.admitted is None:
                return
            agent, self.admitted = self.admitted, None
            # when a decider's model fails, the graph keeps the agent's result and waits at that decider; it is
            # woken (without a run) once the model is back, as the service does
            if not await self._task(agent, supervisor, lead):
                return
        self.timeline.append(Entry("paused", f"Stopped after {MAX_STEPS} steps (the playground's own limit)"))

    async def send(self, signal: dict[str, JsonValue], supervisor: Any, lead: Any) -> None:
        """A signal arrives: it goes to the inbox and the graph is woken."""
        self.inbox.append((len(self.inbox) + 1, signal))
        self.timeline.append(Entry("signal", f"Signal: {signal.get('kind')}", to_json(signal)))
        await self.advance(supervisor, lead, wake=True)

    async def status(self) -> tuple[str, str | None]:
        """`(state, question)`: `new`, `waiting_for_signal`, `waiting_for_model` or `ended`."""
        graph = build_flow(self._deps(None), self.saver)
        snapshot = await graph.aget_state(self.config)
        if not snapshot.values:
            return "new", None
        if snapshot.interrupts:
            value = snapshot.interrupts[0].value
            question = value.get("question") if isinstance(value, dict) else None
            return "waiting_for_signal", question
        if snapshot.next:
            return "waiting_for_model", None
        return "ended", None

    async def checkpoints(self) -> list[dict[str, Any]]:
        """Every saved checkpoint of this thread (the graph's and the Dev team's), newest first."""
        rows: list[dict[str, Any]] = []
        async for tup in self.saver.alist({"configurable": {"thread_id": self.thread_id}}):
            meta = tup.metadata or {}
            rows.append(
                {
                    "namespace": tup.config["configurable"].get("checkpoint_ns") or "(graph)",
                    "step": meta.get("step"),
                    "source": meta.get("source"),
                    "created": tup.checkpoint.get("ts"),
                }
            )
        return rows

    async def state(self) -> SdlcState:
        graph = build_flow(self._deps(None), self.saver)
        snapshot = await graph.aget_state(self.config)
        values: SdlcState = to_json(snapshot.values)
        return values


class _NoModel:
    """A decider that is never asked (the playground's read-only views of the graph)."""

    async def decide(self, view: Any) -> Any:
        raise DecisionUnavailable("not configured")


def _instructions(folder: str, version: str, rules_text: str) -> Instructions:
    contract = (PROMPTS / folder / f"{folder}.{version}.md").read_text(encoding="utf-8")
    return Instructions(
        contract=contract,
        contract_label=f"{folder}.{version}",
        rules=rules_text,
        rules_sha256=hashlib.sha256(rules_text.encode()).hexdigest(),
    )


def make_deciders(
    settings: Settings, supervisor_key: str, lead_key: str, supervisor_rules: str, lead_rules: str
) -> tuple[Supervisor, DevLead]:
    """The real Supervisor and Dev Lead: their models through the Aegis gateway, with these rules."""
    signer = LocalKeySigner.from_file(settings.signing_key_file, settings.signing_key_id, settings.app_env)
    llm = llm_client_from_settings(settings, signer)
    supervisor = Supervisor(
        llm,
        timeout_s=settings.llm_timeout_seconds,
        agent_key=supervisor_key,
        instructions=_instructions("supervisor", supervisor_module.PROMPT_VERSION, supervisor_rules),
    )
    lead = DevLead(
        llm,
        timeout_s=settings.llm_timeout_seconds,
        agent_key=lead_key,
        instructions=_instructions("dev_lead", lead_module.PROMPT_VERSION, lead_rules),
    )
    return supervisor, lead


# ---------------------------------------------------------------- live monitor


async def list_items(settings: Settings, limit: int = 50) -> list[dict[str, Any]]:
    """The most recently changed work items."""
    engine = create_engine(settings)
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                sa.text(
                    "SELECT id, incident_id, status, next_status, round, repo_full_name, updated_at "
                    "FROM work_items ORDER BY updated_at DESC LIMIT :limit"
                ),
                {"limit": limit},
            )
            return [to_json(dict(row._mapping)) for row in rows]
    finally:
        await engine.dispose()


async def item_detail(settings: Settings, item_id: str) -> dict[str, Any]:
    """Stage runs, the decisions, inbox signals, lessons, questions and events of one work item."""
    engine = create_engine(settings)
    queries = {
        "stage runs": "SELECT stage, round, attempt, status, dispatched_at, started_at, finished_at, "
        "result->>'kind' AS outcome FROM stage_runs WHERE work_item_id = :id ORDER BY dispatched_at",
        "decisions": "SELECT at, stage, kind, decision, rationale, input FROM step_log "
        "WHERE work_item_id = :id AND stage IN ('supervisor', 'dev_lead', 'limit', 'orchestrator', 'intake') "
        "ORDER BY id",
        "inbox": "SELECT id, received_at, taken_at, signal->>'kind' AS kind FROM item_inbox "
        "WHERE work_item_id = :id ORDER BY id",
        "lessons": "SELECT created_at, scope, key, lesson FROM supervisor_memory "
        "WHERE work_item_id = :id ORDER BY id",
        "questions": "SELECT asked_at, stage, question, answer, answered_by, answered_at FROM questions "
        "WHERE work_item_id = :id ORDER BY asked_at",
        "events": "SELECT occurred_at, type, delivered_at, payload->'data' AS data FROM work_item_events "
        "WHERE work_item_id = :id ORDER BY occurred_at",
    }
    detail: dict[str, Any] = {}
    try:
        async with engine.connect() as conn:
            for name, sql in queries.items():
                rows = await conn.execute(sa.text(sql), {"id": item_id})
                detail[name] = [to_json(dict(row._mapping)) for row in rows]
    finally:
        await engine.dispose()
    return detail


async def item_checkpoints(settings: Settings, item_id: str, limit: int = 100) -> list[dict[str, Any]]:
    """The LangGraph checkpoints of a work item's thread, newest first (empty before the graph first ran)."""
    url = checkpoint_url(settings.database_url.get_secret_value())
    rows: list[dict[str, Any]] = []
    async with AsyncPostgresSaver.from_conn_string(url) as saver:
        try:
            async for tup in saver.alist({"configurable": {"thread_id": item_id}}, limit=limit):
                meta = tup.metadata or {}
                rows.append(
                    {
                        "checkpoint": tup.config["configurable"].get("checkpoint_id"),
                        "namespace": tup.config["configurable"].get("checkpoint_ns") or "(graph)",
                        "step": meta.get("step"),
                        "source": meta.get("source"),
                        "created": tup.checkpoint.get("ts"),
                        "state": to_json(tup.checkpoint.get("channel_values", {})),
                    }
                )
        except Exception as exc:  # the checkpoint tables do not exist before the graph first ran
            if "does not exist" in str(exc):
                return []
            raise
    return rows
