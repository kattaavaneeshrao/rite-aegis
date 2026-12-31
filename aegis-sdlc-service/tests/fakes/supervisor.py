"""Deciders for tests: scripted ones, and ones that follow the default rules (the v5 flow) without a model.

`V5Supervisor` and `V5Lead` decide exactly as `prompts/supervisor/rules.md` and `prompts/dev_lead/rules.md` say, so a
test can drive a work item through the graph end to end and compare what is written with the v5 flow.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.dev_team.decision import LeadDecision
from aegis_sdlc.dev_team.lead import LeadDecided, LeadView
from aegis_sdlc.supervisor.agent import Decided, SupervisorView
from aegis_sdlc.supervisor.decision import SupervisorDecision

type Entry = Mapping[str, JsonValue]


@dataclass
class ScriptedSupervisor:
    """Answers with the scripted decisions in order; an exception item is raised. Every view is recorded."""

    script: list[dict[str, JsonValue] | Exception]
    views: list[SupervisorView] = field(default_factory=list)

    async def decide(self, view: SupervisorView) -> Decided:
        self.views.append(view)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return Decided(
            SupervisorDecision.model_validate(item), rules_sha256="sha", contract_label="supervisor.v2"
        )


@dataclass
class ScriptedLead:
    """The Dev Lead with scripted decisions."""

    script: list[dict[str, JsonValue] | Exception]
    views: list[LeadView] = field(default_factory=list)

    async def decide(self, view: LeadView) -> LeadDecided:
        self.views.append(view)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return LeadDecided(
            LeadDecision.model_validate(item), rules_sha256="sha", contract_label="dev_lead.v1"
        )


def run(target: str, guidance: str | None = None, rule: str = "R1") -> dict[str, JsonValue]:
    """A decision to run `target`."""
    return {
        "action": "run",
        "target": target,
        "reason": f"rule {rule}",
        "rule_applied": rule,
        "guidance": guidance,
    }


def ask(question: str) -> dict[str, JsonValue]:
    """A decision to ask a person."""
    return {"action": "ask_person", "question": question, "reason": "rule R22", "rule_applied": "R22"}


def wait(*waiting_for: str) -> dict[str, JsonValue]:
    """A decision to wait for something from outside."""
    return {"action": "wait", "waiting_for": list(waiting_for), "reason": "rule R11", "rule_applied": "R11"}


def finish(
    end_reason: str, reason: str = "the rules say so", lesson: str | None = None
) -> dict[str, JsonValue]:
    """A decision to end the work item."""
    return {
        "action": "finish",
        "end_reason": end_reason,
        "reason": reason,
        "rule_applied": "R4",
        "lesson": lesson,
    }


def lead(action: str, guidance: str | None = None, question: str | None = None) -> dict[str, JsonValue]:
    """A Dev Lead decision."""
    return {
        "action": action,
        "reason": f"team rule for {action}",
        "rule_applied": "T1",
        "guidance": guidance,
        "question": question,
    }


def _kind(entry: Entry) -> str:
    for key in ("outcome", "signal", "team"):
        value = entry.get(key)
        if isinstance(value, dict):
            kind = value.get("kind") if key != "team" else value.get("action")
            return str(kind)
    return ""


def _value(entry: Entry) -> Mapping[str, JsonValue]:
    for key in ("outcome", "signal", "team"):
        value = entry.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _comments(value: Mapping[str, JsonValue]) -> str:
    comments = value.get("comments")
    return "; ".join(str(c) for c in comments) if isinstance(comments, list) else ""


def _ci_green_since_publish(results: Sequence[Entry]) -> bool:
    """True when a green CI result came after the newest publish of the pull request."""
    for entry in reversed(results):
        if _kind(entry) == "published":
            return False
        signal = entry.get("signal")
        if isinstance(signal, dict) and signal.get("kind") == "ci" and signal.get("state") == "green":
            return True
    return False


def _asked_by(results: Sequence[Entry]) -> str:
    """The agent (or the Dev team) whose question a person just answered."""
    for entry in reversed(results):
        if isinstance(entry.get("team"), dict) and _kind(entry) == "needs_info":
            return "dev_team"
        stage = entry.get("stage")
        if isinstance(stage, str) and _kind(entry) in ("needs_info", "cannot_run"):
            return stage
    return "pre_qa"


@dataclass
class V5Supervisor:
    """Decides by the default Supervisor rules (R1-R26) without a model."""

    views: list[SupervisorView] = field(default_factory=list)

    async def decide(self, view: SupervisorView) -> Decided:
        self.views.append(view)
        return Decided(
            SupervisorDecision.model_validate(self._decision(view.results)),
            rules_sha256="v5",
            contract_label="supervisor.v2",
        )

    @staticmethod
    def _decision(results: Sequence[Entry]) -> dict[str, JsonValue]:
        if not results:
            return run("pre_qa", rule="R1")
        last = results[-1]
        kind = _kind(last)
        value = _value(last)
        stage = last.get("stage")
        handover = last.get("handover")
        if isinstance(handover, dict):
            queued = handover.get("queued_for")
            return run(queued, rule="R0") if isinstance(queued, str) else wait("answer", "ci", "merge")
        if "signal" in last:
            return {
                "answer": run(_asked_by(results[:-1]), guidance=str(value.get("text") or ""), rule="R23"),
                "no_answer": finish("failed", "nobody answered in time"),
                "ci": wait("merge", "change_request", "pr_closed")
                if value.get("state") == "green"
                else run("dev_team", guidance=str(value.get("detail") or ""), rule="R13"),
                "changes_requested": run("dev_team", guidance=_comments(value), rule="R13")
                if _ci_green_since_publish(results[:-1])
                else {**wait("ci", "merge", "pr_closed"), "rule_applied": "R13a"},
                "pr_merged": run("deploy_checker", rule="R16"),
                "pr_closed": finish("closed", "the pull request was closed"),
                "ci_timeout": finish("failed", "no CI result in time"),
            }.get(kind, wait("ci", "merge"))
        if "team" in last:
            return {
                "ready_for_review": run("security_scan", rule="R6"),
                "needs_replan": run("planner", guidance=str(value.get("reason") or ""), rule="R7"),
                "needs_info": ask(str(value.get("question") or "")),
            }.get(kind, finish("failed", str(value.get("reason") or "the team failed")))
        if kind == "reproduced":
            if value.get("cause") == "environment":
                return finish("environment_issue", str(value.get("summary") or "the environment is at fault"))
            return run("planner", rule="R2")
        simple: dict[str, dict[str, JsonValue]] = {
            "not_reproduced": finish("not_reproducible", str(value.get("reason") or "not reproduced")),
            "needs_info": ask(str(value.get("question") or "")),
            "failed": finish("failed", str(value.get("reason") or "the agent failed")),
            "plan_ready": run("dev_team", rule="R5"),
            "clean": run("reviewer", rule="R8"),
            "blockers": run("dev_team", guidance="fix the blockers", rule="R9"),
            "no_blockers": run("pr_agent", rule="R10"),
            "published": wait("ci", "change_request", "merge", "pr_closed"),
            "deployed": run("post_qa", rule="R18"),
            "not_yet": run("deploy_checker", rule="R17"),
            "not_deployed": finish("failed", "the deployment could not be confirmed"),
            "verified": finish("resolved", "the fix is verified"),
        }
        if kind in simple:
            return simple[kind]
        if kind == "not_verified":
            failures = sum(1 for e in results if _kind(e) == "not_verified")
            return run("planner", rule="R21") if failures < 2 else finish("failed", "post QA failed twice")
        if kind == "error" and isinstance(stage, str):
            before = [e for e in results[:-1] if e.get("stage") == stage]
            if before and _kind(before[-1]) == "error":
                return finish("failed", f"{stage} errored twice")
            return run(stage, rule="R25")
        return finish("failed", f"no rule for {kind}")


@dataclass
class V5Lead:
    """Decides by the default team rules (T1-T7) without a model."""

    views: list[LeadView] = field(default_factory=list)

    async def decide(self, view: LeadView) -> LeadDecided:
        self.views.append(view)
        return LeadDecided(
            LeadDecision.model_validate(self._decision(view.team_results, view.previous_result)),
            rules_sha256="v5",
            contract_label="dev_lead.v1",
        )

    @staticmethod
    def _decision(team: Sequence[Entry], previous: Entry | None) -> dict[str, JsonValue]:
        if not team and previous is not None and previous.get("action") == "handed_over":
            return lead("run_dev_qa" if previous.get("queued_for") == "dev_qa" else "run_coder")
        if not team:
            outcome = previous.get("last_outcome") if previous is not None else None
            if (
                previous is not None
                and previous.get("action") == "needs_info"
                and isinstance(outcome, dict)
                and outcome.get("kind") == "cannot_run"
            ):
                return lead("run_dev_qa")
            return lead("run_coder")
        last = team[-1]
        kind = _kind(last)
        value = _value(last)
        if last.get("stage") == "coder":
            if kind == "change_ready":
                return lead("run_dev_qa")
            if kind == "needs_info":
                return lead("needs_info", question=str(value.get("question") or ""))
            if kind == "error" and len(team) > 1 and _kind(team[-2]) == "error":
                return lead("failed")
            if kind == "error":
                return lead("run_coder")
            return lead("failed")
        if kind == "passed":
            return lead("ready_for_review")
        if kind == "cannot_run":
            return lead("needs_info", question=str(value.get("question") or ""))
        if kind == "error" and len(team) > 1 and _kind(team[-2]) == "error":
            return lead("failed")
        if kind == "error":
            return lead("run_dev_qa")
        return lead("run_coder", guidance=str(value.get("summary") or "fix the failing tests"))
