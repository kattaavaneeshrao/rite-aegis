"""Registering an application to monitor (story 34, decision G37).

PostgreSQL tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from collections.abc import AsyncGenerator

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.agent import Agent, AgentControl
from app.models.audit import AuditBlock
from app.models.product import Environment, Product
from app.schemas.audit import AuditActor
from app.services.product_registry import RegistryError, product_key, register_product
from tests.helpers import auth_headers

KEY = "PROBEAPP"
ACTOR = AuditActor.user("admin@rite.digital")


@pytest.mark.parametrize("value", ["RITESYNC", "ritesync", " OTHER_APP2 "])
def test_a_product_key_is_capitals_digits_and_underscores(value: str) -> None:
    assert product_key(value) == value.strip().upper()


@pytest.mark.parametrize("value", ["", "R", "1APP", "RITE-SYNC", "RITE SYNC", "A" * 33])
def test_anything_else_is_refused(value: str) -> None:
    with pytest.raises(RegistryError):
        product_key(value)


# --- against PostgreSQL -----------------------------------------------------------------------


@pytest.fixture
async def factory(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    yield session_factory
    # The product registry survives the per-test reset, so remove the probe's product.
    async with session_factory() as session:
        product = "(SELECT id FROM products WHERE key = :key)"
        for statement in (
            f"DELETE FROM agent_controls WHERE product_id = {product}",
            f"DELETE FROM feature_flags WHERE product_id = {product}",
            f"DELETE FROM environments WHERE product_id = {product}",
            # Registration adds the platform rules U01 and U02 (G9).
            f"DELETE FROM rules WHERE product_id = {product}",
            "DELETE FROM products WHERE key = :key",
        ):
            await session.execute(text(statement), {"key": KEY})
        await session.commit()


async def register(factory: async_sessionmaker[AsyncSession], name: str = "Probe App") -> bool:
    done = await register_product(factory, KEY.lower(), name, actor=ACTOR)
    assert done.product == KEY
    return done.created


async def test_a_new_application_has_no_environments_and_no_actions(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    assert await register(factory)
    async with factory() as session:
        product = (await session.execute(select(Product).where(Product.key == KEY))).scalar_one()
        assert product.name == "Probe App"
        # An Admin creates its environments next.
        environments = (
            (await session.execute(select(Environment).where(Environment.product_id == product.id)))
            .scalars()
            .all()
        )
        assert environments == []

        control = (
            await session.execute(
                select(AgentControl)
                .join(Agent, Agent.id == AgentControl.agent_id)
                .where(Agent.key == "planning", AgentControl.product_id == product.id)
            )
        ).scalar_one()
        # Nothing may be proposed for a new application until an Admin allows it.
        assert (control.allow_list, control.paused, control.updated_by) == (
            [],
            False,
            "admin@rite.digital",
        )
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "PRODUCT_REGISTERED")
            )
        ).scalar_one()
        assert block.target_id == KEY


async def test_registering_again_changes_nothing(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    assert await register(factory)
    assert not await register(factory, name="Renamed")
    async with factory() as session:
        product = (await session.execute(select(Product).where(Product.key == KEY))).scalar_one()
        blocks = (
            (
                await session.execute(
                    select(AuditBlock).where(AuditBlock.event_type == "PRODUCT_REGISTERED")
                )
            )
            .scalars()
            .all()
        )
    assert product.name == "Probe App"
    assert len(blocks) == 1


async def test_an_admin_registers_an_application_from_the_console(
    db_client: AsyncClient, factory: async_sessionmaker[AsyncSession]
) -> None:
    body = {"key": KEY.lower(), "name": "Probe App", "reason": "Monitor the probe app"}
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.post("/api/v1/products", json=body, headers=operator)
    assert refused.status_code == 403

    admin = await auth_headers(db_client, "Admin")
    added = await db_client.post("/api/v1/products", json=body, headers=admin)
    assert added.status_code == 201, added.text
    data = added.json()["data"]
    assert (data["key"], data["name"]) == (KEY, "Probe App")
    assert data["environments"] == []
    async with factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "PRODUCT_REGISTERED")
            )
        ).scalar_one()
    assert (block.actor, block.reason) == ("admin@aegis.test", "Monitor the probe app")

    again = await db_client.post("/api/v1/products", json=body, headers=admin)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "PRODUCT_EXISTS")
    bad = await db_client.post("/api/v1/products", json={**body, "key": "RITE-SYNC"}, headers=admin)
    assert bad.status_code == 422


async def test_ritesync_is_already_registered(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    done = await register_product(session_factory, "RITESYNC", "RiteSync", actor=ACTOR)
    # Its control is the seeded one (A01 allowed), left as it is.
    assert (done.created, done.control_created) == (False, False)
