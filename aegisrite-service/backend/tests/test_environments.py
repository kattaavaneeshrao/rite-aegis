"""Adding an environment for Aegis to watch (story M-04, G15): an Admin adds it, empty and
Supervised; adding it again changes nothing people set.

PostgreSQL tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from collections.abc import AsyncGenerator

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.models.audit import AuditBlock
from app.models.feature_flag import FeatureFlag
from app.models.product import Environment
from app.schemas.audit import AuditActor
from app.services.environments import add_environment, environment_key
from app.services.governance_service import set_environment_mode
from app.services.product_registry import RegistryError
from tests.helpers import auth_headers

KEY = "PROBE_DEV"
ADMIN = AuditActor.user("admin@rite.digital")


def test_environment_keys_are_registry_keys() -> None:
    assert environment_key(" sit ") == "SIT"
    with pytest.raises(RegistryError, match="isn't an environment key"):
        environment_key("dev-1")


async def probe(session: AsyncSession) -> Environment:
    return (await session.execute(select(Environment).where(Environment.key == KEY))).scalar_one()


async def add(factory: async_sessionmaker[AsyncSession], product: str = "RITESYNC") -> bool:
    async with factory() as session:
        added = await add_environment(session, product, KEY, actor=ADMIN, reason="Watch it")
        await session.commit()
    return added.created


@pytest.fixture
async def factory(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    yield session_factory
    # Environments survive the per-test reset, so remove the probe's.
    async with session_factory() as session:
        await session.execute(
            text(
                "DELETE FROM feature_flags WHERE environment_id IN "
                "(SELECT id FROM environments WHERE key = :key)"
            ),
            {"key": KEY},
        )
        await session.execute(text("DELETE FROM environments WHERE key = :key"), {"key": KEY})
        await session.commit()


async def test_a_new_environment_is_added_supervised(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    assert await add(factory)
    async with factory() as session:
        env = await probe(session)
        assert env.mode == "supervised"
        flags = {
            f.flag: f.enabled
            for f in (
                await session.execute(
                    select(FeatureFlag).where(FeatureFlag.environment_id == env.id)
                )
            ).scalars()
        }
        assert flags == {"planning.propose": True, "planning.execute": True}
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "ENVIRONMENT_REGISTERED")
            )
        ).scalar_one()
        assert (block.target_id, block.reason) == (f"RITESYNC/{KEY}", "Watch it")


async def test_adding_again_changes_nothing_people_set(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await add(factory)
    async with factory() as session:
        await set_environment_mode(
            session,
            product="RITESYNC",
            environment=KEY,
            mode="shadow",
            actor=AuditActor.user("ops@rite.digital"),
            reason="Pause actions while RiteSync deploys",
        )
    assert not await add(factory)
    async with factory() as session:
        assert (await probe(session)).mode == "shadow"


async def test_a_new_environment_can_be_moved_between_modes(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await add(factory)
    async with factory() as session:
        previous = await set_environment_mode(
            session,
            product="RITESYNC",
            environment=KEY,
            mode="shadow",
            actor=AuditActor.user("ops@rite.digital"),
            reason="Pause actions",
        )
    assert previous == "supervised"


async def test_a_new_environment_cannot_go_autonomous_without_an_action_endpoint(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    await add(factory)
    async with factory() as session:
        with pytest.raises(AppError) as error:
            await set_environment_mode(
                session,
                product="RITESYNC",
                environment=KEY,
                mode="autonomous",
                actor=AuditActor.user("ops@rite.digital"),
                reason="Try",
            )
    assert error.value.code == "NO_ACTION_ENDPOINT"


async def test_an_unknown_product_is_refused(factory: async_sessionmaker[AsyncSession]) -> None:
    with pytest.raises(RegistryError, match="not in the product registry"):
        await add(factory, product="NOPE")


async def test_only_an_admin_adds_one_from_the_console(
    db_client: AsyncClient, factory: async_sessionmaker[AsyncSession]
) -> None:
    body = {"key": KEY.lower(), "reason": "Watch the probe environment"}
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.post(
        "/api/v1/products/RITESYNC/environments", json=body, headers=operator
    )
    assert refused.status_code == 403

    admin = await auth_headers(db_client, "Admin")
    added = await db_client.post("/api/v1/products/RITESYNC/environments", json=body, headers=admin)
    assert added.status_code == 201
    assert KEY in {e["key"] for e in added.json()["data"]["environments"]}
    # Its map starts empty: Aegis alone, nothing read until a Loki is saved on it.
    blank = (await db_client.get(f"/api/v1/maps/RITESYNC/{KEY}", headers=admin)).json()["data"]
    assert (blank["version"], [c["type"] for c in blank["components"]]) == (None, ["aegis"])

    unknown = await db_client.post("/api/v1/products/NOPE/environments", json=body, headers=admin)
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (404, "ENVIRONMENT_NOT_ADDED")
