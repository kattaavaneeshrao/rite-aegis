"""The Detect agent's mode in each environment, set by an Admin on its card (19 Oct); it was
.env's DETECTION_AGENT_MODE.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.services.detection_modes import mode_of
from tests.helpers import auth_headers

URL = "/api/v1/agents/detect/modes/RITESYNC/LOCAL_STACK"


async def test_an_admin_sets_an_environments_mode_and_it_is_audited(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    done = await db_client.put(
        URL, json={"mode": "live", "reason": "Shadow week over"}, headers=admin
    )
    assert done.status_code == 200, done.text
    assert {"product": "RITESYNC", "environment": "LOCAL_STACK", "mode": "live"} in done.json()[
        "data"
    ]
    async with session_factory() as session:
        assert await mode_of(session, "RITESYNC", "LOCAL_STACK") == "live"
        [block] = (
            (
                await session.execute(
                    select(AuditBlock).where(AuditBlock.event_type == "DETECTION_MODE_CHANGED")
                )
            )
            .scalars()
            .all()
        )
    assert (block.payload["from"], block.payload["to"], block.reason) == (
        "shadow",
        "live",
        "Shadow week over",
    )

    agents = (await db_client.get("/api/v1/agents", headers=admin)).json()["data"]
    [detection] = [a for a in agents if a["key"] == "detect"]
    assert {"product": "RITESYNC", "environment": "LOCAL_STACK", "mode": "live"} in detection[
        "modes"
    ]


async def test_only_an_admin_sets_it_and_only_for_a_known_environment(
    db_client: AsyncClient,
) -> None:
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.put(URL, json={"mode": "off", "reason": "Not mine"}, headers=operator)
    assert refused.status_code == 403

    admin = await auth_headers(db_client, "Admin")
    unknown = await db_client.put(
        "/api/v1/agents/detect/modes/RITESYNC/NOWHERE",
        json={"mode": "off", "reason": "Typo"},
        headers=admin,
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "ENVIRONMENT_NOT_FOUND")
    wrong = await db_client.put(URL, json={"mode": "loud", "reason": "Typo"}, headers=admin)
    assert wrong.status_code == 422
