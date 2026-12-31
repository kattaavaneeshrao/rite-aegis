"""The local-only console API: reads, operator actions through the normal state machine, the demo proxies."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import respx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from aegis_sdlc.cli import app as cli_app
from aegis_sdlc.console.app import create_console_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, WorkItemStatus
from aegis_sdlc.models.tables import Question, WorkItem
from aegis_sdlc.pipeline.outcomes import NeedsInfo
from tests.fakes.harness import Harness
from tests.fakes.stages import ScriptedStages

pytestmark = [pytest.mark.integration]

AEGIS = "http://fake-aegis.test"
GITHUB = "http://mock-github.test"


async def _serve(settings: Settings, harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    app = create_console_app(settings, harness.dispatcher)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        await app.state.engine.dispose()


@pytest.fixture
async def http(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    async for client in _serve(harness.settings, harness):
        yield client


@pytest.fixture
async def demo_http(harness: Harness) -> AsyncIterator[httpx.AsyncClient]:
    settings = harness.settings.model_copy(
        update={"console_demo_aegis_url": AEGIS, "console_demo_github_url": GITHUB}
    )
    async for client in _serve(settings, harness):
        yield client


def test_the_console_command_exits_unless_enabled(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    monkeypatch.setenv("SDLC_CONSOLE_ENABLED", "false")
    monkeypatch.setenv("SDLC_DATABASE_URL", settings.database_url.get_secret_value())
    monkeypatch.setenv("SDLC_REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setenv("SDLC_SIGNING_KEY_FILE", str(settings.signing_key_file))
    monkeypatch.setenv("SDLC_APP_ENV", "test")
    monkeypatch.setenv("SDLC_AEGIS_BASE_URL", "http://aegis.test")
    result = CliRunner().invoke(cli_app, ["console"])
    assert result.exit_code != 0
    assert "SDLC_CONSOLE_ENABLED" in result.output


async def test_health_list_and_detail(http: httpx.AsyncClient, harness: Harness) -> None:
    item_id = await harness.accept()

    assert (await http.get("/api/health")).json() == {"ok": True, "demo": False, "stopped": False}
    items = (await http.get("/api/items")).json()
    assert [i["id"] for i in items] == [str(item_id)]
    assert items[0]["status"] == "ACCEPTED"
    assert items[0]["current_stage"] is None

    detail = (await http.get(f"/api/items/{item_id}")).json()
    assert detail["item"]["id"] == str(item_id)
    assert "request_hash" not in detail["item"]
    assert "idempotency_key" not in detail["item"]
    assert detail["questions"] == []
    assert all(e["type"] != "step" for e in detail["events"])

    missing = await http.get(f"/api/items/{uuid.uuid4()}")
    assert missing.status_code == 404
    assert missing.json() == {"error": "Work item not found"}


async def test_steps_honour_the_after_cursor(http: httpx.AsyncClient, harness: Harness) -> None:
    item_id = await harness.accept()

    steps = (await http.get(f"/api/items/{item_id}/steps")).json()
    assert len(steps) >= 2
    assert set(steps[0]) == {"id", "stage", "round", "kind", "input", "rationale", "decision", "output", "at"}
    ids = [s["id"] for s in steps]
    assert ids == sorted(ids)
    later = (await http.get(f"/api/items/{item_id}/steps", params={"after": ids[0]})).json()
    assert [s["id"] for s in later] == ids[1:]


async def test_cancel_goes_through_the_state_machine(http: httpx.AsyncClient, harness: Harness) -> None:
    item_id = await harness.accept()

    response = await http.post(f"/api/items/{item_id}/cancel", json={"reason": "not needed"})

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert response.json()["item"]["status"] == "CANCELLED"
    assert (await harness.item(item_id)).status == WorkItemStatus.CANCELLED
    again = await http.post(f"/api/items/{item_id}/cancel", json={})
    assert again.json()["item"]["status"] == "CANCELLED"


async def test_a_wrong_action_is_a_plain_error(http: httpx.AsyncClient, harness: Harness) -> None:
    item_id = await harness.accept()

    response = await http.post(f"/api/items/{item_id}/environment-resolved", json={"note": "fixed"})

    assert response.status_code == 409
    assert "error" in response.json()


async def test_answer_resumes_the_item(
    http: httpx.AsyncClient,
    harness: Harness,
    stages: ScriptedStages,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stages.script = {(Stage.PLANNER, 0): [NeedsInfo(question="which currency?")]}
    item_id = await harness.accept()
    await harness.drain()
    assert (await harness.item(item_id)).status == WorkItemStatus.NEEDS_INFO
    async with session_factory() as session:
        question = await session.scalar(sa.select(Question).where(Question.work_item_id == item_id))
    assert question is not None

    detail = (await http.get(f"/api/items/{item_id}")).json()
    assert detail["questions"][0]["question"] == "which currency?"

    response = await http.post(
        f"/api/items/{item_id}/answer", json={"question_id": str(question.id), "answer": "EUR"}
    )

    assert response.status_code == 200, response.text
    await harness.drain()
    async with session_factory() as session:
        row = await session.get(Question, question.id)
        item = await session.get(WorkItem, item_id)
    assert row is not None
    assert (row.answer, row.answered_by) == ("EUR", "console")
    assert item is not None
    assert item.status != WorkItemStatus.NEEDS_INFO.value


async def test_control_stop_and_resume(http: httpx.AsyncClient) -> None:
    stopped = await http.post("/api/control/stop", json={"stopped": True, "reason": "testing"})
    assert stopped.json() == {"stopped": True, "reason": "testing"}
    assert (await http.get("/api/control")).json() == {"stopped": True, "reason": "testing"}
    assert (await http.get("/api/health")).json()["stopped"] is True

    resumed = await http.post("/api/control/stop", json={"stopped": False, "reason": ""})
    assert resumed.json() == {"stopped": False, "reason": None}


async def test_demo_is_404_when_not_configured(http: httpx.AsyncClient) -> None:
    for path, body in (("/api/demo/submit", {}), ("/api/demo/merge", {"item_id": str(uuid.uuid4())})):
        response = await http.post(path, json=body)
        assert response.status_code == 404
        assert response.json() == {"error": "demo not configured"}


@respx.mock
async def test_demo_submit_and_merge(demo_http: httpx.AsyncClient, harness: Harness) -> None:
    submit = respx.post(f"{AEGIS}/_aegis/submit").mock(
        return_value=httpx.Response(202, json={"data": {"id": "abc-123"}})
    )
    merge = respx.post(f"{GITHUB}/_admin/merge").mock(return_value=httpx.Response(200, json={"merged": True}))
    assert (await demo_http.get("/api/health")).json()["demo"] is True

    submitted = await demo_http.post("/api/demo/submit", json={})
    assert submitted.json() == {"ok": True, "id": "abc-123"}
    assert submit.called

    item_id = await harness.accept()
    async with harness.factory() as session, session.begin():
        await session.execute(sa.update(WorkItem).where(WorkItem.id == item_id).values(pr_number=7))
    merged = await demo_http.post("/api/demo/merge", json={"item_id": str(item_id)})
    assert merged.json()["ok"] is True
    assert json.loads(merge.calls.last.request.content) == {
        "owner": "acme",
        "repo": "shop-totals",
        "number": 7,
        "by": "console",
    }


@respx.mock
async def test_a_failing_demo_service_is_a_plain_error(demo_http: httpx.AsyncClient) -> None:
    respx.post(f"{AEGIS}/_aegis/submit").mock(return_value=httpx.Response(500, text="boom"))

    response = await demo_http.post("/api/demo/submit", json={})

    assert response.status_code == 502
    assert "boom" in response.json()["error"]
