"""GET /api/v1/incidents/{id}/code/diff when the SDLC Service has no diff to give.

Seen live on 4 Nov 2026: the service has no diff route (its contract names none), so every Code
tab read "Couldn't load the diff" although the reviewed diff had already arrived in the change
summary of `done` and `merged`. The proxy now serves that stored copy when the service answers
404 or is down; the service's own answer still comes first.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.sdlc import SdlcWorkItem
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.sdlc_s8_helpers import (  # noqa: F401  (the fixtures)
    WORK_ITEM_ID,
    FakeService,
    add_work_item,
    fake_service,
    service_client,
)

pytestmark = [pytest.mark.usefixtures("seeded_catalog", "service_client")]

Rows = async_sessionmaker[AsyncSession]
DIFF_PATH = f"/v1/work-items/{WORK_ITEM_ID}/diff"
STORED = (
    "--- a/tiny.py\n+++ b/tiny.py\n@@ -6,7 +6,7 @@\n \n \n def sub(a: int, b: int) -> int:\n"
    "-    return a + b\n+    return a - b\n"
)


def code_of(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


async def merged_fix(rows: Rows, summary: dict[str, Any] | None) -> str:
    """An incident whose code fix is merged, with `summary` as Aegis stored it from events."""
    incident_id, _ = await raise_incident(rows, entity=f"TBL_{uuid.uuid4().hex[:8].upper()}")
    row_id = await add_work_item(rows, incident_id, status="MERGED")
    async with rows() as session:
        await session.execute(
            update(SdlcWorkItem).where(SdlcWorkItem.id == row_id).values(summary=summary)
        )
        await session.commit()
    return incident_id


async def test_a_service_without_the_diff_gives_way_to_the_stored_one(
    db_client: httpx.AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await merged_fix(
        session_factory, {"result": {"diff": STORED}, "test_files": ["test_sub.py"]}
    )
    fake_service.reply("GET", DIFF_PATH, status=404, code="not_found")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/diff",
        headers=await auth_headers(db_client, "Operator"),
    )
    assert response.status_code == 200
    assert response.json()["data"] == {"diff": STORED, "source": "stored"}


async def test_a_service_that_is_down_gives_way_to_the_stored_one(
    db_client: httpx.AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await merged_fix(session_factory, {"result": {"diff": STORED}})
    fake_service.reply("GET", DIFF_PATH, status=503, code="unavailable")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/diff",
        headers=await auth_headers(db_client, "Operator"),
    )
    assert response.status_code == 200 and response.json()["data"]["source"] == "stored"


async def test_the_services_own_diff_comes_first(
    db_client: httpx.AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await merged_fix(session_factory, {"result": {"diff": STORED}})
    fake_service.reply(
        "GET", DIFF_PATH, {"files": [{"path": "tiny.py", "patch": "@@ -1 +1 @@\n-a\n+b"}]}
    )
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/diff",
        headers=await auth_headers(db_client, "Operator"),
    )
    assert response.status_code == 200
    assert response.json()["data"] == {
        "files": [{"path": "tiny.py", "patch": "@@ -1 +1 @@\n-a\n+b"}]
    }


@pytest.mark.parametrize(
    "summary", [None, {}, {"result": {}}, {"result": {"diff": "   "}}, {"result": "x"}]
)
async def test_without_a_stored_diff_the_404_stands(
    db_client: httpx.AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    summary: dict[str, Any] | None,
) -> None:
    incident_id = await merged_fix(session_factory, summary)
    fake_service.reply("GET", DIFF_PATH, status=404, code="not_found")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/diff",
        headers=await auth_headers(db_client, "Operator"),
    )
    assert (response.status_code, code_of(response)) == (404, "CODE_FIX_NOT_FOUND")


async def test_a_refusal_other_than_not_found_or_down_is_not_hidden(
    db_client: httpx.AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await merged_fix(session_factory, {"result": {"diff": STORED}})
    fake_service.reply("GET", DIFF_PATH, status=409, code="conflict")
    response = await db_client.get(
        f"/api/v1/incidents/{incident_id}/code/diff",
        headers=await auth_headers(db_client, "Operator"),
    )
    assert response.status_code == 409
