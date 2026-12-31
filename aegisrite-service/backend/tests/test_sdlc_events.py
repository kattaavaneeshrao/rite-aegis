"""POST /api/v1/sdlc/events (story S7): the signed receiver and what each event does.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.sdlc.types import OUTCOME_ENDED, OUTCOME_MERGED
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s7_helpers import (  # noqa: F401  (the fixtures)
    Receiver,
    SignalLog,
    approved_fix,
    event_body,
    receiver,
    signals,
    ulid,
)

pytestmark = pytest.mark.usefixtures("seeded_catalog")
Factory = async_sessionmaker[AsyncSession]

# event, status it arrives in, status after, timeline entry
CASES = [
    ("accepted", "RECEIVED", "ACCEPTED", "CODE_FIX_ACCEPTED"),
    ("rejected", "RECEIVED", "REJECTED", "CODE_FIX_REFUSED"),
    ("needs_info", "CODING", "NEEDS_INFO", "CODE_FIX_QUESTION"),
    ("not_reproducible", "PRE_QA", "NOT_REPRODUCIBLE", "CODE_FIX_NOT_REPRODUCED"),
    ("environment_issue", "PRE_QA", "ENVIRONMENT_ISSUE", "CODE_FIX_ENVIRONMENT_ISSUE"),
    ("pr_opened", "CODING", "PR_OPEN", "CODE_FIX_PR_OPENED"),
    ("done", "PR_OPEN", "DONE", "CODE_FIX_READY"),
    ("rework", "PR_OPEN", "CODING", "CODE_FIX_REWORK"),
    ("merged", "DONE", "MERGED", "CODE_FIX_MERGED"),
    ("deployed", "MERGED", "POST_QA", "CODE_FIX_DEPLOYED"),
    ("post_qa_failed", "POST_QA", "CODING", "CODE_FIX_POST_QA_FAILED"),
    ("resolved", "POST_QA", "RESOLVED", "CODE_FIX_RESOLVED"),
    ("closed", "PR_OPEN", "CLOSED", "CODE_FIX_CLOSED"),
    ("failed", "CODING", "FAILED", "CODE_FIX_FAILED"),
]


@pytest.mark.parametrize(("type_", "before", "after", "entry"), CASES)
async def test_each_event_updates_the_work_item_and_the_timeline(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    type_: str,
    before: str,
    after: str,
    entry: str,
) -> None:
    fix = await approved_fix(session_factory, status=before)
    assert (await receiver.send(fix, type_, 1)).status_code == 204
    item = await receiver.item(fix)
    assert item.status == after and item.last_event_id == ulid(1)
    assert len(await receiver.timeline(fix, entry)) == 1
    assert await receiver.ledger(entry) == 1
    assert [e.outcome for e in await receiver.stored()] == ["applied"]


async def test_details_of_the_events(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "needs_info", 2)
    await receiver.send(fix, "pr_opened", 3)
    await receiver.send(fix, "rework", 4)
    item = await receiver.item(fix)
    assert item.mr_url == "https://github.com/rite/ritesync/pull/42"
    assert item.round == 2 and item.status == "CODING"
    (asked,) = await receiver.timeline(fix, "CODE_FIX_QUESTION")
    assert asked.data["question"].startswith("Which retry limit")


async def test_not_reproducible_ends_the_work_item_and_tells_the_workflow(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="PRE_QA")
    await receiver.send(fix, "not_reproducible", 1)
    item = await receiver.item(fix)
    assert item.status == "NOT_REPRODUCIBLE"
    assert item.not_reproduced and item.not_reproduced_reason == "The failure needs production data"
    ((_, outcome),) = signals.sent
    assert outcome.kind == OUTCOME_ENDED and outcome.reason == "not_reproducible"


async def test_environment_issue_is_stored_and_a_person_closes_it(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="PRE_QA")
    await receiver.send(fix, "environment_issue", 1)
    (entry,) = await receiver.timeline(fix, "CODE_FIX_ENVIRONMENT_ISSUE")
    assert entry.data["suggested_fix"] == "Raise the pool size to 20"
    assert entry.data["evidence"].startswith("TimeoutError")
    assert (await receiver.item(fix)).status == "ENVIRONMENT_ISSUE" and signals.sent == []
    closed = {"reason": "environment_resolved", "by": "ops@example.com"}
    assert (await receiver.send(fix, "closed", 2, data=closed)).status_code == 204
    item = await receiver.item(fix)
    assert (item.status, item.end_reason) == ("CLOSED", "environment_resolved")
    ((_, outcome),) = signals.sent
    assert outcome.reason == "environment_resolved" and outcome.by == "ops@example.com"


async def test_an_environment_issue_found_with_the_app_down_keeps_how_it_was_reproduced(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="PRE_QA")
    data = {
        "summary": "The app is down, but the same commit starts in the sandbox",
        "suggested_fix": "Check the deployed settings",
        "evidence": "KeyError: 'DATABASE_URL'",
        "reproduced_on": "sandbox (app down)",
        "app_down": {
            "probe": "GET / could not be reached",
            "deployed_commit": "9f2c1ab",
            "commit_source": "the app's version URL",
            "started_in_sandbox": True,
            "sandbox_result": "the app started and answered 200",
            "likely_causes": ["a required setting or secret is missing", "x" * 900],
            "unexpected": "dropped",
        },
    }
    await receiver.send(fix, "environment_issue", 1, data=data)
    (entry,) = await receiver.timeline(fix, "CODE_FIX_ENVIRONMENT_ISSUE")
    assert entry.data["reproduced_on"] == "sandbox (app down)"
    down = entry.data["app_down"]
    assert down["started_in_sandbox"] is True and down["deployed_commit"] == "9f2c1ab"
    assert down["likely_causes"][0] == "a required setting or secret is missing"
    assert len(down["likely_causes"][1]) == 300 and "unexpected" not in down


async def test_an_environment_issue_without_it_has_no_app_down_fields(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="PRE_QA")
    await receiver.send(fix, "environment_issue", 1)
    (entry,) = await receiver.timeline(fix, "CODE_FIX_ENVIRONMENT_ISSUE")
    assert entry.data["reproduced_on"] is None and entry.data["app_down"] is None


async def test_after_the_merge_the_work_item_goes_on_and_resolved_is_only_recorded(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="DONE")
    await receiver.send(fix, "merged", 1)
    assert (await receiver.item(fix)).status == "MERGED"  # not final
    await receiver.send(fix, "deployed", 2)
    await receiver.send(fix, "post_qa_failed", 3)
    item = await receiver.item(fix)
    assert (item.status, item.round) == ("CODING", 2)
    (failed,) = await receiver.timeline(fix, "CODE_FIX_POST_QA_FAILED")
    assert failed.data["details"].startswith("The failure still reproduces")
    await receiver.send(fix, "pr_opened", 4)
    await receiver.send(fix, "merged", 5)
    await receiver.send(fix, "resolved", 6)
    item = await receiver.item(fix)
    assert item.status == "RESOLVED"
    assert item.summary is not None
    assert item.summary["resolved"]["error_signature"] == "sig-7d1e"
    assert item.summary["resolved"]["merge_sha"] == "9f2c1ab"
    assert item.summary["resolved"]["deployed_at"] == "2026-11-11T10:00:00Z"
    # Only the merge is told to the workflow: resolved does not close the incident.
    assert [o.kind for _, o in signals.sent] == [OUTCOME_MERGED, OUTCOME_MERGED]
    assert [e.outcome for e in await receiver.stored()] == ["applied"] * 6
    # ... but it starts Oversight's watch, once.
    (started,) = receiver.watch_starts.started
    assert (started.watch_seconds, started.check_seconds) == (604_800, 86_400)
    (opened,) = await receiver.timeline(fix, "OVERSIGHT_WATCH_STARTED")
    assert opened.data["error_signature"] == "sig-7d1e" and opened.data["merge_sha"] == "9f2c1ab"
    # RESOLVED is final from the service's side.
    assert (await receiver.send(fix, "deployed", 7)).status_code == 204
    assert (await receiver.item(fix)).status == "RESOLVED"


async def test_a_reminder_does_not_repeat_the_timeline_entry(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "needs_info", 1)
    reminder = {**event_body(fix, "needs_info", 2)["data"], "reminder": True}
    assert (await receiver.send(fix, "needs_info", 2, data=reminder)).status_code == 204
    assert len(await receiver.timeline(fix, "CODE_FIX_QUESTION")) == 1
    assert (await receiver.item(fix)).open_question is not None


async def test_step_events_are_stored_and_change_nothing_else(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING", last_event_id=ulid(1))
    before = await receiver.timeline(fix)
    assert (await receiver.send(fix, "step", 9)).status_code == 204
    assert (await receiver.send(fix, "step", 5)).status_code == 204
    item = await receiver.item(fix)
    assert (item.status, item.last_event_id, item.last_event_seq) == ("CODING", ulid(1), 1)
    assert len(await receiver.timeline(fix)) == len(before)
    assert [e.type for e in await receiver.stored()] == ["step", "step"]
    assert signals.sent == []


async def test_a_duplicate_changes_nothing_and_is_204(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="PR_OPEN")
    assert (await receiver.send(fix, "done", 1)).status_code == 204
    assert (await receiver.send(fix, "done", 1)).status_code == 204
    assert len(await receiver.stored()) == 1
    assert len(await receiver.timeline(fix, "CODE_FIX_READY")) == 1
    assert (await receiver.item(fix)).last_event_seq == 1


async def test_an_older_event_is_stored_stale_and_not_applied(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "pr_opened", 5)
    assert (await receiver.send(fix, "needs_info", 3)).status_code == 204
    item = await receiver.item(fix)
    assert item.status == "PR_OPEN" and item.last_event_id == ulid(5)
    assert [e.outcome for e in await receiver.stored()] == ["stale", "applied"]
    assert await receiver.timeline(fix, "CODE_FIX_QUESTION") == []


async def test_an_unknown_item_is_204_and_changes_nothing(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    body = event_body(fix, "pr_opened", 1)
    body["client_reference"]["approval_id"] = "00000000-0000-4000-8000-000000000000"
    assert (await receiver.post(body)).status_code == 204
    assert (await receiver.item(fix)).status == "CODING"


async def test_bad_tokens_are_401_and_store_nothing(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    sdlc: SdlcClient,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="PR_OPEN")
    body = event_body(fix, "done", 1)
    other = event_body(fix, "done", 2)
    claims = {"jti": body["event_id"]}
    mismatch = await receiver.post(body, token=sdlc.signing.token(b"", claims=claims))
    assert mismatch.status_code == 401 and mismatch.json()["error"]["code"] == "body_mismatch"
    issuer = sdlc.signing.token(b"", claims={"iss": "someone-else"})
    assert (await receiver.post(other, token=issuer)).status_code == 401
    assert (await receiver.post(body, sign=False)).status_code == 401
    assert (await receiver.item(fix)).status == "PR_OPEN"
    assert await receiver.stored() == []


async def test_merged_tells_the_workflow_to_verify(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="DONE")
    await receiver.send(fix, "merged", 1)
    ((workflow_id, outcome),) = signals.sent
    assert workflow_id == fix.workflow_id and outcome.kind == OUTCOME_MERGED
    assert outcome.by == "octocat"
    assert [e.signal_state for e in await receiver.stored()] == ["sent"]


@pytest.mark.parametrize(
    ("type_", "before", "reason"),
    [("closed", "PR_OPEN", "closed"), ("failed", "CODING", "rounds_exhausted")],
)
async def test_closed_and_failed_send_planning_back_with_the_reason(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
    type_: str,
    before: str,
    reason: str,
) -> None:
    fix = await approved_fix(session_factory, status=before)
    await receiver.send(fix, type_, 1)
    ((_, outcome),) = signals.sent
    assert outcome.kind == OUTCOME_ENDED and outcome.reason == reason


async def test_a_workflow_that_cannot_be_told_is_503_and_the_retry_sends_it(
    receiver: Receiver,  # noqa: F811
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="DONE")
    signals.fail = True
    assert (await receiver.send(fix, "merged", 1)).status_code == 503
    assert [e.signal_state for e in await receiver.stored()] == ["pending"]
    signals.fail = False
    assert (await receiver.send(fix, "merged", 1)).status_code == 204
    assert len(signals.sent) == 1
    assert [e.signal_state for e in await receiver.stored()] == ["sent"]
