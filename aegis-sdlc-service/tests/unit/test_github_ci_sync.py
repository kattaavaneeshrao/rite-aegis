"""CI verdicts (git/ci.py), webhook mapping and signature (git/webhooks.py), branch and repository checks (git/github.py)."""

from __future__ import annotations

import hashlib
import hmac

import pytest

from aegis_sdlc.integrations.code_hosts import ci, webhooks
from aegis_sdlc.integrations.code_hosts.github import check_branch, split_repo
from aegis_sdlc.integrations.code_hosts.github_api import CheckRun, CheckSuite, CiEvidence, CommitStatus
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

SHA = "a" * 40


def _run(status: str, conclusion: str | None = None, name: str = "t") -> CheckRun:
    return CheckRun(name, status, conclusion)


def test_nothing_reported_is_none() -> None:
    assert ci.summarize(CiEvidence()).verdict == "none"


def test_all_finished_well_is_green() -> None:
    evidence = CiEvidence(
        check_runs=(_run("completed", "success"), _run("completed", "skipped")),
        suites=(CheckSuite("actions", "completed", "success"),),
        statuses=(CommitStatus("ci", "success"),),
    )

    assert ci.summarize(evidence).verdict == "green"


def test_a_queued_suite_keeps_an_early_green_run_at_running() -> None:
    evidence = CiEvidence(
        check_runs=(_run("completed", "success"),), suites=(CheckSuite("actions", "queued", None),)
    )

    assert ci.summarize(evidence).verdict == "running"


def test_a_failure_is_red_even_while_other_checks_run() -> None:
    evidence = CiEvidence(
        check_runs=(_run("in_progress"), _run("completed", "failure", "lint")),
    )

    summary = ci.summarize(evidence)

    assert summary.verdict == "red"
    assert "lint" in summary.detail


@pytest.mark.parametrize("state", ["failure", "error"])
def test_failing_commit_statuses_are_red(state: str) -> None:
    assert ci.summarize(CiEvidence(statuses=(CommitStatus("ci/x", state),))).verdict == "red"


def test_a_pending_status_is_running() -> None:
    assert ci.summarize(CiEvidence(statuses=(CommitStatus("ci/x", "pending"),))).verdict == "running"


def test_a_suite_failure_without_a_failed_run_is_red_and_named_by_its_app() -> None:
    summary = ci.summarize(CiEvidence(suites=(CheckSuite("actions", "completed", "startup_failure"),)))

    assert summary.verdict == "red"
    assert "actions" in summary.detail


def test_a_red_detail_is_cut_and_redacted() -> None:
    runs = tuple(_run("completed", "failure", f"job-{i}") for i in range(20))

    summary = ci.summarize(CiEvidence(check_runs=runs))

    assert "and 12 more" in summary.detail
    assert len(summary.detail) <= 400


def test_a_secret_in_a_check_name_is_redacted() -> None:
    name = "deploy ghp_" + "A" * 36
    summary = ci.summarize(CiEvidence(check_runs=(_run("completed", "failure", name),)))

    assert "ghp_" + "A" * 36 not in summary.detail


def test_signature_roundtrip_and_failures() -> None:
    body = b'{"a": 1}'
    good = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()

    assert webhooks.verify_signature(b"secret", body, good)
    assert not webhooks.verify_signature(b"secret", body, None)
    assert not webhooks.verify_signature(b"secret", body, "")
    assert not webhooks.verify_signature(b"secret", body + b" ", good)
    assert not webhooks.verify_signature(b"other", body, good)
    assert not webhooks.verify_signature(b"secret", body, good.removeprefix("sha256="))


def _payload(**extra: object) -> dict[str, object]:
    return {"action": "completed", "repository": {"full_name": "acme/shop"}, **extra}


def test_ci_events_map_to_the_commit() -> None:
    hook = webhooks.parse_hook("check_run", _payload(check_run={"head_sha": SHA}))

    assert hook is not None
    assert (hook.head_sha, hook.pr_number, hook.repository) == (SHA, None, "acme/shop")
    status = webhooks.parse_hook(
        "status", {"sha": SHA, "state": "success", "repository": {"full_name": "a/b"}}
    )
    assert status is not None and status.head_sha == SHA


@pytest.mark.parametrize(
    ("event", "payload"),
    [
        ("check_run", _payload(check_run={"head_sha": "not-a-sha"})),
        ("check_run", _payload(action="deleted", check_run={"head_sha": SHA})),
        ("check_suite", _payload(check_suite={})),
        ("pull_request", _payload(action="labeled", pull_request={"number": 1})),
        ("pull_request", _payload(pull_request={"number": "1"})),
        ("pull_request_review", _payload(action="dismissed", pull_request={"number": 1})),
        ("push", _payload()),
        ("check_run", {"action": "completed", "repository": {"full_name": "no-slash"}}),
        ("check_run", {"action": "completed"}),
    ],
)
def test_events_that_change_nothing_map_to_none(event: str, payload: dict[str, object]) -> None:
    assert webhooks.parse_hook(event, payload) is None


def test_pull_request_closed_maps_to_the_number() -> None:
    hook = webhooks.parse_hook("pull_request", _payload(action="closed", pull_request={"number": 7}))

    assert hook is not None and hook.pr_number == 7 and hook.head_sha is None


def test_a_review_carries_the_association_of_its_author() -> None:
    hook = webhooks.parse_hook(
        "pull_request_review",
        _payload(
            action="submitted",
            pull_request={"number": 7},
            review={
                "state": "CHANGES_REQUESTED",
                "body": "fix it",
                "author_association": "NONE",
                "user": {"login": "stranger"},
            },
        ),
    )

    assert hook is not None
    assert (hook.review_state, hook.review_association, hook.sender) == (
        "changes_requested",
        "NONE",
        "stranger",
    )


def test_repository_and_installation_extraction() -> None:
    assert webhooks.repository_of({"repository": {"full_name": "a/b/c"}}) is None
    assert webhooks.installation_of({"installation": {"id": "5"}}) is None
    assert webhooks.installation_of({"installation": {"id": 5}}) == 5


@pytest.mark.parametrize(
    "branch", ["main", "master", "feature/x", "aegis", "aegis/../main", "aegis/x.lock", "aegis/x/"]
)
def test_branches_outside_aegis_or_odd_are_refused(branch: str) -> None:
    with pytest.raises(PublishRefused):
        check_branch(branch, "main")


def test_the_base_branch_is_refused_even_under_the_prefix() -> None:
    with pytest.raises(PublishRefused):
        check_branch("aegis/", "aegis/")
    check_branch("aegis/fix-1", "main")


@pytest.mark.parametrize("name", ["noslash", "a/", "/b", "../b", "a/..", "a b/c", "a/b/c"])
def test_split_repo_refuses_malformed_names(name: str) -> None:
    with pytest.raises(PublishRefused):
        split_repo(name)


def test_split_repo_accepts_owner_name() -> None:
    assert split_repo("acme/shop.git-x") == ("acme", "shop.git-x")
