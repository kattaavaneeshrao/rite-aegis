"""The service's gates: steps the code refuses whatever the Supervisor (or its rules) decides.

These are not routes. The Supervisor still chooses every step; a decision that breaks a gate is refused, the model is
told why and asked again (and the item pauses if it keeps insisting). The gates keep the work honest:

- The pull request is opened only for a change that passed every required check on its latest version: Dev QA, the
  security scan and the code review by default (`SDLC_REQUIRED_BEFORE_PR`, set by an admin; never by the model or the
  rules file).
- The deployment check runs only after a person merged the pull request, and Post QA only after the deployment was
  confirmed.
- A work item ends `resolved` only after Post QA verified the deployed fix, `closed` only after a person closed the pull
  request, `not_reproducible` only when an agent found it does not reproduce, and `environment_issue` only when Pre QA
  found the environment at fault. `failed` is always allowed.

Everything is read from the work item's whole history (what agents reported, what came from outside) and its status
(an item the earlier pipeline worked on carries its progress in its status).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.supervisor.decision import (
    DEPLOY_CHECKER,
    POST_QA,
    PR_AGENT,
    REVIEWER,
    SECURITY_SCAN,
    SupervisorDecision,
)

type Entry = Mapping[str, JsonValue]

# the checks a change can be required to pass before its pull request is opened
PR_CHECKS: tuple[str, ...] = ("dev_qa", SECURITY_SCAN, REVIEWER)
_MERGED_STATUSES = frozenset({"MERGED", "DEPLOYING", "POST_QA"})


def _outcome_kind(entry: Entry, stage: str) -> str | None:
    """The outcome kind of an agent's result, when the entry is that agent's."""
    outcome = entry.get("outcome")
    if entry.get("stage") == stage and isinstance(outcome, dict):
        kind = outcome.get("kind")
        return kind if isinstance(kind, str) else None
    return None


def _signal_kind(entry: Entry) -> str | None:
    signal = entry.get("signal")
    if isinstance(signal, dict):
        kind = signal.get("kind")
        return kind if isinstance(kind, str) else None
    return None


def _last_index(results: Sequence[Entry], match: Callable[[Entry], bool]) -> int:
    """The index of the newest entry `match(entry)` accepts, or -1."""
    for i in range(len(results) - 1, -1, -1):
        if match(results[i]):
            return i
    return -1


@dataclass(frozen=True)
class Gates:
    """The gates, with the checks this deployment requires before a pull request."""

    required_before_pr: tuple[str, ...] = PR_CHECKS

    def blocked(self, results: Sequence[Entry], item: Mapping[str, JsonValue]) -> dict[str, str]:
        """What is not allowed now, with why: `run <target>` and `finish <end_reason>` keys."""
        status = item.get("status")
        blocked: dict[str, str] = {}

        # the pull request: every required check passed the latest change
        team = _last_index(results, lambda e: isinstance(e.get("team"), dict))
        later = results[team + 1 :] if team >= 0 else ()
        team_result = results[team].get("team") if team >= 0 else None
        dev_qa_passed = isinstance(team_result, dict) and team_result.get("action") == "ready_for_review"
        latest_scan = _last_index(later, lambda e: _outcome_kind(e, SECURITY_SCAN) is not None)
        scan_passed = latest_scan >= 0 and _outcome_kind(later[latest_scan], SECURITY_SCAN) == "clean"
        if "dev_qa" in self.required_before_pr and not dev_qa_passed:
            blocked[f"run {SECURITY_SCAN}"] = "Dev QA has not passed the latest change"
        if SECURITY_SCAN in self.required_before_pr and not scan_passed:
            blocked[f"run {REVIEWER}"] = "the security scan has not passed the latest change"

        missing: list[str] = []
        if team < 0:
            missing.append("there is no change yet (run the Dev team)")
        else:
            if "dev_qa" in self.required_before_pr and not dev_qa_passed:
                missing.append("Dev QA has not passed the latest change")
            if SECURITY_SCAN in self.required_before_pr and not scan_passed:
                missing.append("the security scan has not passed the latest change")
            if REVIEWER in self.required_before_pr and not any(
                _outcome_kind(e, REVIEWER) == "no_blockers" for e in later
            ):
                missing.append("the code review has not passed the latest change")
        if missing:
            blocked[f"run {PR_AGENT}"] = "; ".join(missing)

        # after the pull request of the latest change: its merge, then its deployment, then Post QA's verdict on it.
        # Each step counts only after the one before, so a new change (after Post QA failed, say) starts over: an
        # earlier pull request's merge and deployment say nothing about it
        published_at = _last_index(results, lambda e: _outcome_kind(e, PR_AGENT) == "published")
        if published_at < team:
            published_at = -1
        # an item the earlier pipeline worked on carries its progress in its status, when nothing newer happened here
        handover_at = _last_index(results, lambda e: isinstance(e.get("handover"), dict))
        carried = handover_at > max(team, published_at) or (team < 0 and published_at < 0)
        carried_at = max(handover_at, 0)
        merged_at = _last_index(results, lambda e: _signal_kind(e) == "pr_merged")
        if published_at < 0 or merged_at < published_at:
            merged_at = carried_at if carried and status in _MERGED_STATUSES else -1
        if merged_at < 0:
            blocked[f"run {DEPLOY_CHECKER}"] = "the pull request of the latest change has not been merged"
        deployed_at = _last_index(results, lambda e: _outcome_kind(e, DEPLOY_CHECKER) == "deployed")
        if merged_at < 0 or deployed_at <= merged_at:
            deployed_at = carried_at if merged_at >= 0 and carried and status == "POST_QA" else -1
        if deployed_at < 0:
            blocked[f"run {POST_QA}"] = "the deployment of the merged fix has not been confirmed"
        verdict_at = _last_index(results, lambda e: _outcome_kind(e, POST_QA) is not None)
        verified = (
            deployed_at >= 0
            and verdict_at > deployed_at
            and _outcome_kind(results[verdict_at], POST_QA) == "verified"
        )
        if not verified:
            blocked["finish resolved"] = "Post QA has not verified the deployed fix"

        # the other ends need what an agent or a person reported
        closed_at = _last_index(results, lambda e: _signal_kind(e) == "pr_closed")
        if closed_at < 0 or closed_at < published_at:
            blocked["finish closed"] = "nobody closed the pull request"
        if not any(_not_reproduced(e) for e in results):
            blocked["finish not_reproducible"] = "no agent found that the problem does not reproduce"
        if not any(_environment_at_fault(e) for e in results):
            blocked["finish environment_issue"] = "Pre QA did not find the environment at fault"
        return blocked

    def problems(
        self, decision: SupervisorDecision, results: Sequence[Entry], item: Mapping[str, JsonValue]
    ) -> list[str]:
        """Why the service refuses this decision (empty when it may be carried out)."""
        if decision.action == "run" and decision.target:
            key = f"run {decision.target}"
        elif decision.action == "finish" and decision.end_reason:
            key = f"finish {decision.end_reason}"
        else:
            return []
        why = self.blocked(results, item).get(key)
        return [f"the service does not allow `{key}` now: {why}"] if why else []


def _not_reproduced(entry: Entry) -> bool:
    if _outcome_kind(entry, "pre_qa") == "not_reproduced":
        return True
    outcome = entry.get("outcome")
    return (
        _outcome_kind(entry, "planner") == "plan_ready"
        and isinstance(outcome, dict)
        and outcome.get("reproducible") is False
    )


def _environment_at_fault(entry: Entry) -> bool:
    outcome = entry.get("outcome")
    return (
        _outcome_kind(entry, "pre_qa") == "reproduced"
        and isinstance(outcome, dict)
        and outcome.get("cause") == "environment"
    )
