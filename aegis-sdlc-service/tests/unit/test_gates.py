"""The service's gates: steps refused whatever the Supervisor decides (they are checks, not routes)."""

from __future__ import annotations

import pytest

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.supervisor.decision import SupervisorDecision
from aegis_sdlc.supervisor.gates import Gates

type Entry = dict[str, JsonValue]

GATES = Gates()


def stage(name: str, kind: str, **fields: JsonValue) -> Entry:
    return {"stage": name, "outcome": {"kind": kind, **fields}}


def team(action: str) -> Entry:
    return {"team": {"action": action, "coder_runs": 1}}


def signal(kind: str, **fields: JsonValue) -> Entry:
    return {"signal": {"kind": kind, **fields}}


PLANNED: list[Entry] = [
    stage("pre_qa", "reproduced", cause="code"),
    stage("planner", "plan_ready", reproducible=True),
]
CHECKED: list[Entry] = [
    *PLANNED,
    team("ready_for_review"),
    stage("security_scan", "clean"),
    stage("reviewer", "no_blockers"),
]
PUBLISHED: list[Entry] = [*CHECKED, stage("pr_agent", "published")]
MERGED: list[Entry] = [*PUBLISHED, signal("ci", state="green"), signal("pr_merged", by="alice")]
DEPLOYED: list[Entry] = [*MERGED, stage("deploy_checker", "deployed")]
VERIFIED: list[Entry] = [*DEPLOYED, stage("post_qa", "verified")]


def run(target: str) -> SupervisorDecision:
    return SupervisorDecision(action="run", target=target, reason="r")


def finish(end: str) -> SupervisorDecision:
    return SupervisorDecision.model_validate({"action": "finish", "end_reason": end, "reason": "r"})


@pytest.mark.parametrize(
    ("history", "missing"),
    [
        (PLANNED, "there is no change yet"),
        ([*PLANNED, team("needs_info")], "Dev QA has not passed"),
        ([*PLANNED, team("ready_for_review")], "the security scan has not passed"),
        (
            [*PLANNED, team("ready_for_review"), stage("security_scan", "clean")],
            "the code review has not passed",
        ),
        # a scan and a review of an earlier version do not count once the Dev team changed the code again
        ([*CHECKED, team("ready_for_review")], "the security scan has not passed"),
        ([*PLANNED, team("ready_for_review"), stage("security_scan", "blockers")], "the security scan"),
    ],
)
def test_the_pull_request_needs_every_check_on_the_latest_change(history: list[Entry], missing: str) -> None:
    found = GATES.problems(run("pr_agent"), history, {})
    assert len(found) == 1 and missing in found[0]


def test_a_checked_change_may_be_published() -> None:
    assert GATES.problems(run("pr_agent"), CHECKED, {}) == []


def test_an_admin_may_require_fewer_checks() -> None:
    history = [*PLANNED, team("ready_for_review")]
    assert Gates(required_before_pr=("dev_qa",)).problems(run("pr_agent"), history, {}) == []
    assert Gates(required_before_pr=()).problems(run("pr_agent"), [*PLANNED, team("needs_info")], {}) == []


def test_after_the_pull_request_a_merge_then_a_deployment_come_first() -> None:
    assert GATES.problems(run("deploy_checker"), PUBLISHED, {}) != []
    assert GATES.problems(run("deploy_checker"), MERGED, {}) == []
    assert GATES.problems(run("post_qa"), MERGED, {}) != []
    assert GATES.problems(run("post_qa"), DEPLOYED, {}) == []
    # an item the earlier pipeline merged carries it in its status
    assert GATES.problems(run("deploy_checker"), PLANNED, {"status": "MERGED"}) == []


@pytest.mark.parametrize(
    ("history", "allowed"),
    [
        (PLANNED, False),
        (DEPLOYED, False),
        ([*DEPLOYED, stage("post_qa", "not_verified")], False),
        (VERIFIED, True),
        # a later deployment needs Post QA's verdict again
        ([*VERIFIED, stage("deploy_checker", "deployed")], False),
    ],
)
def test_resolved_needs_post_qas_verdict_on_the_deployed_fix(history: list[Entry], allowed: bool) -> None:
    assert (GATES.problems(finish("resolved"), history, {}) == []) is allowed


def test_the_other_ends_need_their_evidence() -> None:
    assert GATES.problems(finish("closed"), PUBLISHED, {}) != []
    assert GATES.problems(finish("closed"), [*PUBLISHED, signal("pr_closed", by="bob")], {}) == []
    assert GATES.problems(finish("not_reproducible"), PLANNED, {}) != []
    assert GATES.problems(finish("not_reproducible"), [stage("pre_qa", "not_reproduced")], {}) == []
    assert (
        GATES.problems(finish("not_reproducible"), [stage("planner", "plan_ready", reproducible=False)], {})
        == []
    )
    assert GATES.problems(finish("environment_issue"), PLANNED, {}) != []
    assert (
        GATES.problems(finish("environment_issue"), [stage("pre_qa", "reproduced", cause="environment")], {})
        == []
    )
    # failing is always allowed, and so is every other step
    assert GATES.problems(finish("failed"), [], {}) == []
    assert GATES.problems(run("reviewer"), [], {}) == []


def test_what_is_blocked_is_shown_with_why() -> None:
    blocked = GATES.blocked(CHECKED, {})
    assert "run pr_agent" not in blocked
    assert blocked["run deploy_checker"] == "the pull request of the latest change has not been merged"
    assert blocked["finish resolved"] == "Post QA has not verified the deployed fix"


def test_a_new_change_needs_its_own_merge_deployment_and_verdict() -> None:
    # PR1 was merged and deployed, and Post QA failed; the Dev team made a new change and opened PR2
    failed_once = [*DEPLOYED, stage("post_qa", "not_verified", details="still drops the item")]
    pr2 = [
        *failed_once,
        stage("planner", "plan_ready", reproducible=True),
        team("ready_for_review"),
        stage("security_scan", "clean"),
        stage("reviewer", "no_blockers"),
        stage("pr_agent", "published"),
    ]
    assert GATES.problems(run("deploy_checker"), pr2, {}) != []
    assert GATES.problems(run("post_qa"), pr2, {}) != []
    assert GATES.problems(finish("resolved"), [*pr2, stage("post_qa", "verified")], {}) != []

    merged2 = [*pr2, signal("pr_merged", by="alice")]
    assert GATES.problems(run("deploy_checker"), merged2, {}) == []
    assert GATES.problems(run("post_qa"), merged2, {}) != []
    deployed2 = [*merged2, stage("deploy_checker", "deployed")]
    assert GATES.problems(run("post_qa"), deployed2, {}) == []
    assert GATES.problems(finish("resolved"), [*deployed2, stage("post_qa", "verified")], {}) == []


def test_a_handed_over_item_carries_its_progress_until_something_newer_happens() -> None:
    handover: Entry = {"handover": {"status": "POST_QA"}}
    history = [*PUBLISHED, handover]
    assert GATES.problems(run("post_qa"), history, {"status": "POST_QA"}) == []
    assert (
        GATES.problems(finish("resolved"), [*history, stage("post_qa", "verified")], {"status": "POST_QA"})
        == []
    )
    # a new change after the handover needs its own pull request, merge and deployment
    newer = [*history, team("ready_for_review")]
    assert GATES.problems(run("deploy_checker"), newer, {"status": "POST_QA"}) != []
