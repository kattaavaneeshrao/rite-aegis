"""Every event the orchestrator emits has the shape the contract documents (`schemas.event_data`)."""

from __future__ import annotations

import uuid

import pytest

from aegis_sdlc.core.domain import EventType, Stage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.outcomes import (
    Answer,
    Cancel,
    ChangesRequested,
    CiResult,
    EnvironmentResolved,
    Failed,
    NeedsInfo,
    NotReproduced,
    NotVerified,
    PrClosed,
    PrMerged,
    Reproduced,
)
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.schemas.event_data import EVENT_DATA
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services.intake import run_checks, submit
from tests.fakes.harness import Harness
from tests.support import CLIENT_ID, FakeAdapter, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


async def _check_all(harness: Harness, item_id: uuid.UUID, seen: set[EventType]) -> None:
    for event_type, data in await harness.events(item_id):
        kind = EventType(event_type)
        EVENT_DATA[kind].model_validate(data)
        seen.add(kind)


async def test_every_event_type_matches_its_documented_payload(harness: Harness) -> None:
    seen: set[EventType] = set()

    # accepted, needs_info (answered), pr_opened, done, rework (changes requested), merged, deployed,
    # post_qa_failed (planned again), closed (the pull request is closed after that)
    harness.stages.script = {(Stage.PRE_QA, 0): [NeedsInfo(question="which?")]}
    first = await harness.accept()
    await harness.drain()
    async with harness.factory() as session:
        question = await questions_repo.open_for_item(session, first)
    assert question is not None
    await harness.signal(first, Answer(question_id=str(question.id), text="EUR", answered_by="alice"))
    await harness.signal(first, CiResult(state="green"))
    await harness.signal(first, ChangesRequested(by="alice", comments=["x"]))
    await harness.signal(first, CiResult(state="green"))
    # the deployed app fails Post QA in round 2, so the item is planned again (round 3)
    harness.stages.script = {(Stage.POST_QA, 2): NotVerified(details="the total is still wrong")}
    await harness.signal(first, PrMerged(by="alice"))
    await harness.signal(first, PrClosed(by="alice"))
    await _check_all(harness, first, seen)

    # resolved: Post QA verifies the deployed app (the fakes' default)
    harness.stages.script = {}
    second = await harness.accept()
    await harness.drain()
    await harness.signal(second, CiResult(state="green"))
    await harness.signal(second, PrMerged(by="alice"))
    await _check_all(harness, second, seen)

    # environment issue: Pre QA finds the environment at fault, and the item waits for a person
    harness.stages.script = {
        (Stage.PRE_QA, 0): Reproduced(
            cause="environment",
            evidence="staging returns 503",
            summary="staging is down",
            suggested_fix="restart the staging database",
        )
    }
    third = await harness.accept()
    await harness.drain()
    await _check_all(harness, third, seen)
    # a person confirms the environment is fixed: the item closes with the environment shape of `closed`
    await harness.signal(third, EnvironmentResolved(by="alice"))
    await _check_all(harness, third, seen)

    # not reproducible: the item ends
    harness.stages.script = {(Stage.PRE_QA, 0): NotReproduced(reason="passes on main")}
    fourth = await harness.accept()
    await harness.drain()
    await _check_all(harness, fourth, seen)

    # failed, two ways
    harness.stages.script = {(Stage.CODER, 1): Failed(reason="stage_not_built")}
    fifth = await harness.accept()
    await harness.drain()
    await _check_all(harness, fifth, seen)
    harness.stages.script = {}
    sixth = await harness.accept()
    await harness.signal(sixth, Cancel(by="alice", reason="no"))
    await _check_all(harness, sixth, seen)

    # rejected
    async with harness.factory() as session:
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key="same-person",
            request=WorkItemRequest.model_validate(
                valid_request(
                    approval_id="APPR-same-person", approver="bob@example.com", requester="bob@example.com"
                )
            ),
        )
        await session.commit()
    await run_checks(
        harness.factory, work_item_id=result.item.id, adapter=FakeAdapter(), settings=harness.settings
    )
    await _check_all(harness, result.item.id, seen)

    # `step` events come from the agent loop, which these fake stages do not run; `revert_opened` comes from the
    # revert client action, whose payload `test_revert_endpoint` checks against its schema
    assert seen == set(EventType) - {EventType.STEP, EventType.REVERT_OPENED}


def test_the_reasons_of_failed_events_are_all_documented() -> None:
    reasons: JsonValue = EVENT_DATA[EventType.FAILED].model_json_schema()["properties"]["reason"]["enum"]
    assert reasons == [
        "rounds_exhausted",
        "stage_failed",
        "stage_error",
        "cancelled",
        "no_answer",
        "ci_timeout",
        "deploy_not_confirmed",
        "post_qa_retry_exhausted",
    ]
