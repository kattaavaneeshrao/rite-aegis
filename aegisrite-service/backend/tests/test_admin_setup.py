"""Nothing is set up in advance (migration 0039, the user's call, 18-Oct): an Admin registers
each application, imports its pack or writes its rules in the Catalog, creates its environments,
and allows its actions under Governance. The worker picks up a newly registered application by
restarting itself.

The worker test runs anywhere; the rest need PostgreSQL (CI)."""

import asyncio
from collections.abc import AsyncGenerator

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.agent import Agent, AgentControl
from app.models.audit import AuditBlock
from app.models.catalog import Rule
from app.models.product import Product
from app.worker import watch_products
from tests.helpers import auth_headers

KEY = "SETUPAPP"


# --- The worker follows the registered applications ---


async def test_the_worker_stops_to_restart_when_an_application_is_registered() -> None:
    answers = iter([["RITESYNC"], ["RITESYNC", KEY]])
    stop = asyncio.Event()

    async def read() -> list[str]:
        return next(answers)

    await asyncio.wait_for(watch_products(["RITESYNC"], stop, every=0.01, read=read), 2)
    assert stop.is_set()


async def test_the_worker_keeps_running_while_nothing_changes() -> None:
    stop = asyncio.Event()

    async def read() -> list[str]:
        return ["RITESYNC"]

    watching = asyncio.create_task(watch_products(["RITESYNC"], stop, every=0.01, read=read))
    await asyncio.sleep(0.1)
    assert not stop.is_set() and not watching.done()
    stop.set()
    await asyncio.wait_for(watching, 1)


# --- A new application (PostgreSQL, in CI) ---


@pytest.fixture
async def factory(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    yield session_factory
    async with session_factory() as session:
        product = "(SELECT id FROM products WHERE key = :key)"
        for statement in (
            f"DELETE FROM agent_controls WHERE product_id = {product}",
            f"DELETE FROM feature_flags WHERE product_id = {product}",
            f"DELETE FROM rules WHERE product_id = {product}",
            f"DELETE FROM actions WHERE product_id = {product}",
            f"DELETE FROM environments WHERE product_id = {product}",
            "DELETE FROM products WHERE key = :key",
        ):
            await session.execute(text(statement), {"key": KEY})
        await session.commit()


async def test_a_registered_application_starts_with_only_the_platforms_rules(
    db_client: AsyncClient, factory: async_sessionmaker[AsyncSession]
) -> None:
    """Nothing loads by itself (story A-03): its rules and actions come from a pack file an
    Admin imports, or the Catalog."""
    admin = await auth_headers(db_client, "Admin")
    body = {"key": KEY, "name": "Setup App", "reason": "Monitor the setup app"}
    added = await db_client.post("/api/v1/products", json=body, headers=admin)
    assert added.status_code == 201, added.text
    async with factory() as session:
        rules = (
            await session.execute(
                select(Rule.code)
                .join(Product, Product.id == Rule.product_id)
                .where(Product.key == KEY)
                .order_by(Rule.code)
            )
        ).scalars()
        # U01 and U02, which the rule-free checks raise, come with every application (G9).
        assert list(rules) == ["U01", "U02"]


# --- An Admin allows the application's actions (PostgreSQL, in CI) ---


async def test_an_admin_allows_an_applications_actions(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    url = "/api/v1/products/RITESYNC/allow-list"
    body = {"actions": ["A02", "A01", "A01"], "reason": "Only the safe ones for now"}
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.put(url, json=body, headers=operator)).status_code == 403

    admin = await auth_headers(db_client, "Admin")
    done = await db_client.put(url, json=body, headers=admin)
    assert done.status_code == 200, done.text
    assert done.json()["data"] == {"product": "RITESYNC", "actions": ["A01", "A02"]}

    again = await db_client.put(url, json=body, headers=admin)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "ALLOW_LIST_UNCHANGED")
    unknown = await db_client.put(
        url, json={"actions": ["A99"], "reason": "No such action"}, headers=admin
    )
    assert (unknown.status_code, unknown.json()["error"]["code"]) == (422, "UNKNOWN_ACTIONS")

    async with session_factory() as session:
        control = (
            await session.execute(
                select(AgentControl)
                .join(Agent, Agent.id == AgentControl.agent_id)
                .join(Product, Product.id == AgentControl.product_id)
                .where(
                    Agent.key == "planning",
                    Product.key == "RITESYNC",
                    AgentControl.environment_id.is_(None),
                )
            )
        ).scalar_one()
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "ALLOW_LIST_CHANGED")
            )
        ).scalar_one()
    assert control.allow_list == ["A01", "A02"]
    assert block.payload["after"] == ["A01", "A02"]
    assert block.reason == "Only the safe ones for now"
