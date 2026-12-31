"""The client endpoints: answer, cancel, request changes, steps and questions."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.domain import Stage, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.main import create_app
from aegis_sdlc.pipeline.outcomes import CiResult, NeedsInfo, PrMerged, Reproduced
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import LocalKeySigner
from tests.fakes.harness import Harness
from tests.support import CLIENT_ID, auth_headers, to_bytes

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@pytest.fixture
async def http(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    app: FastAPI = create_app(harness.settings, harness.dispatcher)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await app.state.engine.dispose()


class Api:
    """Signed calls as the client `aegis`."""

    def __init__(self, http: httpx.AsyncClient, signer: LocalKeySigner) -> None:
        self.http = http
        self.signer = signer

    async def post(
        self, item_id: uuid.UUID | str, action: str, payload: dict[str, JsonValue]
    ) -> httpx.Response:
        body = to_bytes(payload)
        return await self.http.post(
            f"/v1/work-items/{item_id}/{action}", content=body, headers=auth_headers(self.signer, body)
        )

    async def get(self, path: str) -> httpx.Response:
        return await self.http.get(path, headers=auth_headers(self.signer, b""))


@pytest.fixture
def api(http: httpx.AsyncClient, aegis_signer: LocalKeySigner) -> Api:
    return Api(http, aegis_signer)


async def _ask_question(harness: Harness, api: Api) -> tuple[uuid.UUID, str]:
    harness.stages.script = {(Stage.PLANNER, 0): [NeedsInfo(question="which currency?")]}
    item_id = await harness.accept()
    await harness.drain()
    data = (await api.get(f"/v1/work-items/{item_id}")).json()["data"]
    assert data["status"] == "NEEDS_INFO"
    return item_id, data["open_question"]["id"]


async def test_the_item_shows_its_open_question_and_where_it_goes_next(harness: Harness, api: Api) -> None:
    item_id, question_id = await _ask_question(harness, api)

    data = (await api.get(f"/v1/work-items/{item_id}")).json()["data"]

    assert data["open_question"]["question"] == "which currency?"
    assert data["open_question"]["id"] == question_id
    assert (data["next_status"], data["pr_number"], data["findings"]) == (None, None, None)
    # Pre QA ran before the planner asked, so its record is the only summary so far
    assert data["summary"] == {
        "pre_qa": {
            "evidence": "the checkout total drops the last item",
            "steps": ["ran the checkout with two items"],
            "summary": "the last item goes missing",
            "error_signature": "",
            "acceptance_criteria": [],
        },
    }


async def test_an_answer_resumes_the_stage_that_asked(harness: Harness, api: Api) -> None:
    item_id, question_id = await _ask_question(harness, api)

    response = await api.post(
        item_id, "answers", {"question_id": question_id, "answer": "EUR", "answered_by": "alice"}
    )

    assert response.status_code == 202
    data = response.json()["data"]
    # the answer is recorded now and kept for the item's graph; the Supervisor sends it back to the stage that asked
    assert (data["status"], data["next_status"], data["open_question"]) == ("NEEDS_INFO", None, None)
    await harness.wake()
    assert (await harness.item(item_id)).next_status == WorkItemStatus.PLANNING
    await harness.drain()
    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 1)
    assert [ctx.round for ctx in harness.stages.runs_of(Stage.PLANNER)] == [0, 0]
    questions = (await api.get(f"/v1/work-items/{item_id}/questions")).json()["data"]
    assert len(questions) == 1
    assert (questions[0]["answer"], questions[0]["answered_by"], questions[0]["stage"]) == (
        "EUR",
        "alice",
        "planner",
    )
    assert questions[0]["answered_at"] is not None


async def test_a_second_answer_to_the_same_question_conflicts(harness: Harness, api: Api) -> None:
    item_id, question_id = await _ask_question(harness, api)
    payload: dict[str, JsonValue] = {"question_id": question_id, "answer": "EUR", "answered_by": "alice"}
    assert (await api.post(item_id, "answers", payload)).status_code == 202

    second = await api.post(item_id, "answers", payload)

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "no_open_question"
    await harness.drain()
    # still conflicts once the item has moved on
    assert (await api.post(item_id, "answers", payload)).json()["error"]["code"] == "no_open_question"


async def test_an_answer_to_another_question_conflicts(harness: Harness, api: Api) -> None:
    item_id, _ = await _ask_question(harness, api)

    response = await api.post(
        item_id, "answers", {"question_id": str(uuid.uuid4()), "answer": "EUR", "answered_by": "alice"}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "question_mismatch"
    assert (await harness.item(item_id)).status == WorkItemStatus.NEEDS_INFO


async def test_cancel_ends_the_item_and_cancelling_twice_is_a_200(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()

    first = await api.post(item_id, "cancel", {"by": "alice", "reason": "not needed"})
    second = await api.post(item_id, "cancel", {"by": "alice", "reason": "not needed"})

    assert (first.status_code, first.json()["data"]["status"]) == (202, "CANCELLED")
    assert (second.status_code, second.json()["data"]["status"]) == (200, "CANCELLED")
    events = await harness.events(item_id)
    assert [event_type for event_type, _ in events] == ["accepted", "failed"]
    assert events[1][1] == {"reason": "cancelled", "detail": "not needed"}


async def test_cancel_during_a_running_stage_makes_the_late_outcome_irrelevant(
    harness: Harness, api: Api
) -> None:
    holder: list[uuid.UUID] = []

    async def cancel_through_the_api(ctx: object) -> None:
        response = await api.post(holder[0], "cancel", {"by": "alice", "reason": "changed my mind"})
        assert response.status_code == 202

    item_id = await harness.accept()
    holder.append(item_id)
    harness.stages.before_run = cancel_through_the_api
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.next_status) == (WorkItemStatus.CANCELLED, None)
    assert len(harness.stages.contexts) == 1
    assert (await harness.decisions(item_id))[-1] == "ignored: stale reproduced outcome"


async def test_cancelling_an_item_that_ended_another_way_conflicts(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, PrMerged(by="alice"))

    response = await api.post(item_id, "cancel", {"by": "alice", "reason": "too late"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "already_finished"


async def _waiting_on_its_environment(harness: Harness) -> uuid.UUID:
    harness.stages.script = {
        (Stage.PRE_QA, 0): Reproduced(
            cause="environment", evidence="staging answers 503", summary="staging is down"
        )
    }
    item_id = await harness.accept()
    await harness.drain()
    assert (await harness.item(item_id)).status == WorkItemStatus.ENVIRONMENT_ISSUE
    return item_id


async def test_confirming_the_environment_closes_the_item(harness: Harness, api: Api) -> None:
    item_id = await _waiting_on_its_environment(harness)

    response = await api.post(item_id, "environment-resolved", {"by": "alice", "note": "database restarted"})

    assert (response.status_code, response.json()["data"]["status"]) == (202, "CLOSED")
    item = await harness.item(item_id)
    assert (item.reason, item.reason_detail) == ("environment_resolved", "database restarted")
    events = await harness.events(item_id)
    assert [event_type for event_type, _ in events] == ["accepted", "environment_issue", "closed"]
    assert events[-1][1] == {"reason": "environment_resolved", "by": "alice"}


async def test_the_note_of_a_confirmation_is_optional(harness: Harness, api: Api) -> None:
    item_id = await _waiting_on_its_environment(harness)

    response = await api.post(item_id, "environment-resolved", {"by": "alice"})

    assert (response.status_code, response.json()["data"]["status"]) == (202, "CLOSED")
    assert (await harness.item(item_id)).reason_detail == ""


async def test_confirming_twice_conflicts(harness: Harness, api: Api) -> None:
    item_id = await _waiting_on_its_environment(harness)
    assert (await api.post(item_id, "environment-resolved", {"by": "alice"})).status_code == 202

    second = await api.post(item_id, "environment-resolved", {"by": "alice"})

    assert second.status_code == 409
    assert second.json()["error"]["code"] == "not_environment_issue"
    assert (await harness.item(item_id)).status == WorkItemStatus.CLOSED


async def test_confirming_an_item_that_is_not_waiting_on_its_environment_conflicts(
    harness: Harness, api: Api
) -> None:
    item_id = await harness.accept()

    response = await api.post(item_id, "environment-resolved", {"by": "alice", "note": "not needed"})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "not_environment_issue"
    assert (await harness.item(item_id)).status == WorkItemStatus.ACCEPTED


async def test_changes_requested_sends_a_done_item_back_to_coding(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, CiResult(state="green"))

    response = await api.post(
        item_id, "changes-requested", {"by": "alice", "comments": ["rename x", "add a test"]}
    )

    assert response.status_code == 202
    # the request is kept for the item's graph; the Supervisor sends the item back to coding
    assert response.json()["data"]["next_status"] is None
    await harness.wake()
    assert (await harness.item(item_id)).next_status == WorkItemStatus.CODING
    await harness.drain()
    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 2)
    events = await harness.events(item_id)
    rework = next(data for event_type, data in events if event_type == "rework")
    assert rework == {
        "round": 2,
        "cause": "changes_requested",
        "details": {"comments": ["rename x", "add a test"], "by": "alice"},
    }


async def test_changes_requested_outside_done_conflicts(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()
    await harness.drain()  # PR_OPEN, waiting for CI

    early = await api.post(item_id, "changes-requested", {"by": "alice", "comments": ["x"]})
    await harness.signal(item_id, CiResult(state="green"))
    first = await api.post(item_id, "changes-requested", {"by": "alice", "comments": ["x"]})
    again = await api.post(item_id, "changes-requested", {"by": "alice", "comments": ["x"]})

    assert early.json()["error"]["code"] == "not_done"
    assert first.status_code == 202
    # already sent back to coding (or waiting for the Supervisor to), even though the item is still DONE
    assert (again.status_code, again.json()["error"]["code"]) == (409, "not_done")


async def test_the_third_round_of_changes_is_the_last(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()
    await harness.drain()
    for expected_round in (2, 3):
        await harness.signal(item_id, CiResult(state="green"))
        assert (
            await api.post(item_id, "changes-requested", {"by": "a", "comments": ["x"]})
        ).status_code == 202
        await harness.drain()
        assert (await harness.item(item_id)).round == expected_round
    await harness.signal(item_id, CiResult(state="green"))

    response = await api.post(item_id, "changes-requested", {"by": "a", "comments": ["x"]})

    assert response.status_code == 202
    await harness.wake()
    item = await harness.item(item_id)
    assert (item.status, item.reason) == (WorkItemStatus.FAILED, "rounds_exhausted")
    assert (await harness.events(item_id))[-1][0] == "failed"


async def test_steps_are_listed_in_order_with_paging(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()
    await harness.drain()

    everything = (await api.get(f"/v1/work-items/{item_id}/steps")).json()["data"]
    page = (await api.get(f"/v1/work-items/{item_id}/steps?limit=3")).json()["data"]
    rest = (await api.get(f"/v1/work-items/{item_id}/steps?after={page[-1]['id']}")).json()["data"]

    assert [step["decision"] for step in everything][:3] == ["received", "accepted", "admit PRE_QA"]
    assert page == everything[:3]
    assert page + rest == everything
    assert {"id", "stage", "round", "kind", "rationale", "decision", "output", "at", "input"} == set(
        everything[0]
    )


async def test_listings_and_actions_of_another_clients_item_are_404(
    harness: Harness, api: Api, db_session: AsyncSession, aegis_jwks_url: str, aegis_signer: LocalKeySigner
) -> None:
    item_id = await harness.accept()
    await clients_repo.add(
        db_session, client_id="other", name="Other", webhook_url="https://o.test/h", jwks_url=aegis_jwks_url
    )
    await db_session.commit()

    def other(body: bytes) -> dict[str, str]:
        token, _ = make_token(aegis_signer, iss="other", aud="aegis-sdlc", body=body)
        return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    attempts: list[tuple[str, dict[str, JsonValue]]] = [
        ("answers", {"question_id": str(uuid.uuid4()), "answer": "x", "answered_by": "a"}),
        ("cancel", {"by": "a", "reason": "r"}),
        ("changes-requested", {"by": "a", "comments": ["c"]}),
        ("environment-resolved", {"by": "a", "note": ""}),
    ]
    for action, payload in attempts:
        body = to_bytes(payload)
        response = await api.http.post(
            f"/v1/work-items/{item_id}/{action}", content=body, headers=other(body)
        )
        assert (response.status_code, response.json()["error"]["code"]) == (404, "not_found")
    for path in ("steps", "questions"):
        response = await api.http.get(f"/v1/work-items/{item_id}/{path}", headers=other(b""))
        assert response.status_code == 404
    assert (await harness.item(item_id)).status == WorkItemStatus.ACCEPTED


async def test_unknown_items_are_404_and_unsigned_calls_401(harness: Harness, api: Api) -> None:
    missing = uuid.uuid4()
    assert (await api.post(missing, "cancel", {"by": "a", "reason": "r"})).status_code == 404
    assert (await api.post(missing, "environment-resolved", {"by": "a"})).status_code == 404
    assert (await api.get(f"/v1/work-items/{missing}/steps")).status_code == 404
    assert (await api.get(f"/v1/work-items/{missing}/questions")).status_code == 404

    for method, path in (
        ("POST", "answers"),
        ("POST", "cancel"),
        ("POST", "changes-requested"),
        ("POST", "environment-resolved"),
        ("GET", "steps"),
        ("GET", "questions"),
    ):
        response = await api.http.request(method, f"/v1/work-items/{missing}/{path}", content=b"{}")
        assert response.status_code == 401, (method, path)


@pytest.mark.parametrize(
    ("action", "payload"),
    [
        ("answers", {"question_id": "not-a-uuid", "answer": "x", "answered_by": "a"}),
        ("answers", {"question_id": str(uuid.uuid4()), "answer": "", "answered_by": "a"}),
        ("answers", {"question_id": str(uuid.uuid4()), "answer": "x" * 8001, "answered_by": "a"}),
        ("answers", {"question_id": str(uuid.uuid4()), "answer": "x", "answered_by": "a", "extra": 1}),
        ("cancel", {"by": "", "reason": "r"}),
        ("cancel", {"by": "a", "reason": "r" * 2001}),
        ("changes-requested", {"by": "a", "comments": []}),
        ("changes-requested", {"by": "a", "comments": ["c"] * 21}),
        ("changes-requested", {"by": "a", "comments": ["c" * 4001]}),
        ("environment-resolved", {"by": "", "note": ""}),
        ("environment-resolved", {"by": "a", "note": "n" * 2001}),
        ("environment-resolved", {"by": "a", "note": "", "extra": 1}),
        ("environment-resolved", {"note": "n"}),
    ],
)
async def test_bad_bodies_are_422(
    harness: Harness, api: Api, action: str, payload: dict[str, JsonValue]
) -> None:
    item_id = await harness.accept()

    response = await api.post(item_id, action, payload)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


@pytest.mark.parametrize("query", ["after=-1", "limit=0", "limit=501"])
async def test_step_paging_is_validated(harness: Harness, api: Api, query: str) -> None:
    item_id = await harness.accept()

    assert (await api.get(f"/v1/work-items/{item_id}/steps?{query}")).status_code == 422


async def _disallow(harness: Harness) -> None:
    async with harness.factory() as session, session.begin():
        assert await clients_repo.disallow_repository(session, client_id=CLIENT_ID, owner="acme", name="shop")


async def test_changes_on_a_repository_no_longer_allowed_conflict(harness: Harness, api: Api) -> None:
    item_id = await harness.accept()
    await harness.drain()
    await harness.signal(item_id, CiResult(state="green"))
    await _disallow(harness)

    response = await api.post(item_id, "changes-requested", {"by": "alice", "comments": ["x"]})

    assert (response.status_code, response.json()["error"]["code"]) == (409, "repository_not_allowed")
    assert (await harness.item(item_id)).next_status is None
