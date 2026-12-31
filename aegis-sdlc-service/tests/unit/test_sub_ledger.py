from __future__ import annotations

from datetime import UTC, datetime, timedelta

from aegis_sdlc.services.sub_ledger import StepFacts, build_attempt, ledger_status, merge_status

T0 = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)


def test_ledger_status_follows_the_latest_item() -> None:
    assert ledger_status("RESOLVED") == "resolved"
    assert ledger_status("FAILED") == "failed"
    assert ledger_status("NOT_REPRODUCIBLE") == "failed"
    assert ledger_status("CLOSED") == "closed"
    assert ledger_status("CODING") == "open"
    assert ledger_status(None) == "open"


def test_closure_status_survives_until_a_newer_item_starts() -> None:
    older = T0 - timedelta(hours=1)
    newer = T0 + timedelta(seconds=1)
    assert (
        merge_status(
            "resolved", previous_status="closed", previous_updated_at=T0, latest_item_created_at=older
        )
        == "closed"
    )
    assert (
        merge_status("open", previous_status="reopened", previous_updated_at=T0, latest_item_created_at=newer)
        == "open"
    )
    assert (
        merge_status("failed", previous_status="resolved", previous_updated_at=T0, latest_item_created_at=T0)
        == "failed"
    )
    assert (
        merge_status("open", previous_status=None, previous_updated_at=None, latest_item_created_at=T0)
        == "open"
    )


def test_attempt_collects_stages_pull_request_deployment_and_post_qa() -> None:
    steps = [
        StepFacts("pre_qa", "reproduced", T0, {}),
        StepFacts("coder", "pr opened", T0 + timedelta(minutes=1), {}),
        StepFacts("deploy_checker", "deployed", T0 + timedelta(minutes=5), {"merged_sha": "abc1234"}),
        StepFacts("post_qa", "passed", T0 + timedelta(minutes=6), {"checks": 3}),
    ]
    attempt = build_attempt(
        work_item_id="w1",
        round=1,
        status="RESOLVED",
        pr_url="https://github.com/acme/shop/pull/7",
        pr_number=7,
        summary=None,
        steps=steps,
    )

    stages = attempt["stages"]
    assert isinstance(stages, list)
    assert [s["stage"] for s in stages if isinstance(s, dict)] == [
        "pre_qa",
        "coder",
        "deploy_checker",
        "post_qa",
    ]
    assert attempt["pull_request"] == {
        "url": "https://github.com/acme/shop/pull/7",
        "number": 7,
        "merged_sha": "abc1234",
    }
    deployment = attempt["deployment"]
    post_qa = attempt["post_qa"]
    assert isinstance(deployment, dict) and deployment["outcome"] == "deployed"
    assert isinstance(post_qa, dict) and post_qa["checks"] == 3
    assert attempt["final_status"] == "RESOLVED"


def test_attempt_takes_the_merge_commit_from_the_deployment_the_orchestrator_recorded() -> None:
    # the step log of a real run carries no `merged_sha`; the deployment check stores it as summary.deployed.head_sha
    attempt = build_attempt(
        work_item_id="w3",
        round=1,
        status="RESOLVED",
        pr_url="https://github.com/acme/shop/pull/8",
        pr_number=8,
        summary={"deployed": {"head_sha": "7236b58fa3ac", "deployed_at": "2026-11-11T20:09:16Z"}},
        steps=[StepFacts("deploy_checker", "deployed: post QA next", T0, {"round": 1})],
    )
    assert attempt["pull_request"] == {
        "url": "https://github.com/acme/shop/pull/8",
        "number": 8,
        "merged_sha": "7236b58fa3ac",
    }


def test_attempt_without_a_pull_request_has_no_optional_parts() -> None:
    attempt = build_attempt(
        work_item_id="w2",
        round=0,
        status="NOT_REPRODUCIBLE",
        pr_url=None,
        pr_number=None,
        summary=None,
        steps=[],
    )
    assert set(attempt) == {"work_item_id", "round", "stages", "final_status"}
