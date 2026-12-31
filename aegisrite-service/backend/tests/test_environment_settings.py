"""An environment's mode (story M-11), which Admins change from the console's environment setup.
Approved fixes go to the Action endpoint on its saved map; Autonomous needs one there.

PostgreSQL tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.executor.endpoints import MapEndpoints
from app.integrations.secrets import SecretBox
from app.models.audit import AuditBlock
from app.models.product import Environment, Product
from app.models.system_map import MapVersion
from tests.helpers import auth_headers

URL = "/api/v1/products/RITESYNC/environments"


async def save_actions(
    factory: async_sessionmaker[AsyncSession], environment: str, number: int = 1
) -> None:
    """A saved map holding just an Action endpoint, as the map editor would leave it."""
    component: dict[str, Any] = {
        "id": "c-act",
        "type": "actions",
        "name": "RiteSync actions",
        "x": 1,
        "y": 1,
        "values": {"url": "https://ritesync.example.com", "auth": "Signed token only"},
    }
    async with factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == environment)
            )
        ).scalar_one()
        session.add(
            MapVersion(
                environment_id=env.id,
                number=number,
                body=json.loads(json.dumps({"components": [component], "links": []})),
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Where fixes go",
            )
        )
        await session.commit()


async def events(factory: async_sessionmaker[AsyncSession]) -> list[tuple[str, dict[str, Any]]]:
    async with factory() as session:
        blocks = (
            await session.execute(
                select(AuditBlock)
                .where(AuditBlock.event_type.like("ENVIRONMENT_%_CHANGED"))
                .order_by(AuditBlock.sequence_number)
            )
        ).scalars()
        return [(b.event_type, {k: b.payload[k] for k in ("from", "to")}) for b in blocks]


def env_of(body: dict[str, Any], key: str) -> dict[str, Any]:
    return next(e for e in body["data"]["environments"] if e["key"] == key)


async def test_only_an_admin_changes_an_environment(db_client: AsyncClient) -> None:
    body = {"mode": "supervised", "reason": "Approve and run"}
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.patch(f"{URL}/STALLION_PROD", json=body, headers=operator)
    assert refused.status_code == 403

    admin = await auth_headers(db_client, "Admin")
    no_mode = await db_client.patch(
        f"{URL}/STALLION_PROD", json={"reason": "Nothing to change"}, headers=admin
    )
    assert no_mode.status_code == 422
    changed = await db_client.patch(f"{URL}/STALLION_PROD", json=body, headers=admin)
    assert changed.status_code == 200
    assert env_of(changed.json(), "STALLION_PROD")["mode"] == "supervised"
    same = await db_client.patch(f"{URL}/STALLION_PROD", json=body, headers=admin)
    assert (same.status_code, same.json()["error"]["code"]) == (409, "ENVIRONMENT_UNCHANGED")


async def test_autonomous_needs_an_action_endpoint_on_the_map(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    body = {"mode": "autonomous", "reason": "Earned it"}
    no_map = await db_client.patch(f"{URL}/STALLION_PROD", json=body, headers=admin)
    assert (no_map.status_code, no_map.json()["error"]["code"]) == (409, "NO_ACTION_ENDPOINT")

    await save_actions(session_factory, "STALLION_PROD")
    up = await db_client.patch(f"{URL}/STALLION_PROD", json=body, headers=admin)
    assert env_of(up.json(), "STALLION_PROD")["mode"] == "autonomous"
    back = await db_client.patch(
        f"{URL}/STALLION_PROD", json={"mode": "supervised", "reason": "Watch it"}, headers=admin
    )
    assert env_of(back.json(), "STALLION_PROD")["mode"] == "supervised"
    assert await events(session_factory) == [
        ("ENVIRONMENT_MODE_CHANGED", {"from": "shadow", "to": "autonomous"}),
        ("ENVIRONMENT_MODE_CHANGED", {"from": "autonomous", "to": "supervised"}),
    ]


async def test_the_executor_calls_the_endpoint_on_the_saved_map(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = SecretBox(Fernet.generate_key())
    lookup = MapEndpoints(session_factory, lambda: box)
    assert await lookup("RITESYNC", "STALLION_PROD") is None
    await save_actions(session_factory, "STALLION_PROD")
    endpoint = await lookup("RITESYNC", "STALLION_PROD")
    assert endpoint is not None and endpoint.url == "https://ritesync.example.com"
