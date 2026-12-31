"""Editing and deleting applications and environments (Admins, Applications & Environments).

An application or environment no incident ever named is removed for real; one with incidents is
kept as history: hidden from every query, its incidents still in the database. A key changes only
while nothing runs for it, and every row that names it follows.

PostgreSQL tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.models.incident import Incident
from app.models.product import Environment, Product
from app.schemas.audit import AuditActor
from app.services import registry_admin
from app.services.environments import add_environment
from app.services.product_registry import RegistryError, register_in
from app.services.registry_admin import RegistryChangeError
from tests.helpers import auth_headers
from tests.incident_helpers import execute_sql, raise_incident

Factory = async_sessionmaker[AsyncSession]
ADMIN = AuditActor.user("admin@rite.digital")
KEYS = ("PROBE_APP", "RENAMED_APP")


async def setup_app(factory: Factory, *environments: str) -> None:
    async with factory() as session:
        await register_in(session, "PROBE_APP", "Probe app", actor=ADMIN, reason="tests")
        for env in environments:
            await add_environment(session, "PROBE_APP", env, actor=ADMIN, reason="tests")
        await session.commit()


async def incident(factory: Factory, env: str = "DEV", *, closed: bool = False) -> str:
    incident_id, _ = await raise_incident(
        factory, product="PROBE_APP", environment=env, rule="U01", entity="probe-entity"
    )
    # the workflow's id is derived from the grouping key, as the real workflow starts under it
    await execute_sql(
        factory,
        "UPDATE incidents SET workflow_id = 'incident:' || grouping_key "
        "WHERE id = CAST(:i AS uuid)",
        i=incident_id,
    )
    if closed:
        await execute_sql(
            factory,
            "UPDATE incidents SET status = 'CLOSED', closed_at = now() WHERE id = CAST(:i AS uuid)",
            i=incident_id,
        )
    return incident_id


async def raw(factory: Factory, sql: str, **params: Any) -> Any:
    """Read past the soft-delete filter: raw SQL is never filtered."""
    async with factory() as session:
        return (await session.execute(text(sql).bindparams(**params))).all()


async def audit(factory: Factory, event_type: str) -> AuditBlock:
    async with factory() as session:
        return (
            await session.execute(select(AuditBlock).where(AuditBlock.event_type == event_type))
        ).scalar_one()


@pytest.fixture
async def factory(session_factory: Factory) -> AsyncGenerator[Factory, None]:
    yield session_factory
    # Products and environments survive the per-test reset: remove the probe's, foreign keys
    # set aside for this transaction (the test database's owner is a superuser).
    async with session_factory() as session:
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        ids = "(SELECT id FROM products WHERE key IN :keys)"
        envs = f"(SELECT id FROM environments WHERE product_id IN {ids})"
        for statement in (
            "DELETE FROM incidents WHERE product IN :keys",
            *(
                f"DELETE FROM {t} WHERE environment_id IN {envs}"
                for t in (
                    "map_versions",
                    "map_drafts",
                    "map_secrets",
                    "map_draft_secrets",
                    "component_probes",
                )
            ),
            *(
                f"DELETE FROM {t} WHERE product_id IN {ids}"
                for t in (
                    "feature_flags",
                    "agent_controls",
                    "app_settings",
                    "log_mappings",
                    "freshness_schedules",
                    "rules",
                    "actions",
                    "environments",
                )
            ),
            "DELETE FROM products WHERE key IN :keys",
        ):
            await session.execute(
                text(statement).bindparams(bindparam("keys", value=list(KEYS), expanding=True))
            )
        await session.commit()


# ---- delete -------------------------------------------------------------------------------------


async def test_an_application_no_incident_named_is_removed_and_its_key_is_free(
    factory: Factory,
) -> None:
    await setup_app(factory, "DEV")
    async with factory() as session:
        done = await registry_admin.delete_product(
            session, "PROBE_APP", confirm="probe_app", actor=ADMIN, reason="registered by mistake"
        )
        await session.commit()

    assert (done.kind, done.incidents, done.workflows) == ("removed", 0, [])
    assert done.rows["environments"] == 1 and done.rows["rules"] >= 1
    assert await raw(factory, "SELECT 1 FROM products WHERE key = 'PROBE_APP'") == []
    block = await audit(factory, "PRODUCT_DELETED")
    assert block.payload["kept_as_history"] is False and block.reason == "registered by mistake"
    # the key can be registered again
    await setup_app(factory)


async def test_the_key_must_be_typed_back(factory: Factory) -> None:
    await setup_app(factory)
    async with factory() as session:
        with pytest.raises(RegistryChangeError) as refused:
            await registry_admin.delete_product(
                session, "PROBE_APP", confirm="PROBE", actor=ADMIN, reason="oops"
            )
    assert (refused.value.status, refused.value.code) == (422, "CONFIRMATION_MISMATCH")
    assert len(await raw(factory, "SELECT 1 FROM products WHERE key = 'PROBE_APP'")) == 1


async def test_an_application_with_incidents_is_kept_as_history_and_hidden(
    factory: Factory,
) -> None:
    await setup_app(factory, "DEV")
    incident_id = await incident(factory)

    async with factory() as session:
        done = await registry_admin.delete_product(
            session, "PROBE_APP", confirm="PROBE_APP", actor=ADMIN, reason="retired"
        )
        await session.commit()

    assert (done.kind, done.incidents) == ("kept_as_history", 1)
    assert done.workflows == ["incident:PROBE_APP:DEV:U01:probe-entity"]
    # still in the database, marked deleted, with its incident
    [(deleted_by,)] = await raw(factory, "SELECT deleted_by FROM products WHERE key = 'PROBE_APP'")
    assert deleted_by == ADMIN.name
    [(env_deleted,)] = await raw(
        factory,
        "SELECT e.deleted_at IS NOT NULL FROM environments e JOIN products p "
        "ON p.id = e.product_id WHERE p.key = 'PROBE_APP'",
    )
    assert env_deleted is True
    assert len(await raw(factory, "SELECT 1 FROM incidents WHERE product = 'PROBE_APP'")) == 1
    # but every ORM read hides it, the incident with it
    async with factory() as session:
        assert await session.scalar(select(Product).where(Product.key == "PROBE_APP")) is None
        assert await session.scalar(select(Incident).where(Incident.product == "PROBE_APP")) is None
        assert await session.get(Incident, uuid.UUID(incident_id)) is None
        # unless a query asks for history
        kept = await session.scalar(
            select(Product)
            .where(Product.key == "PROBE_APP")
            .execution_options(include_deleted=True)
        )
        assert kept is not None and kept.delete_reason == "retired"
    assert (await audit(factory, "PRODUCT_DELETED")).payload["kept_as_history"] is True
    # its key cannot be registered again: the history still names it
    async with factory() as session:
        with pytest.raises(RegistryError, match="kept as history"):
            await register_in(session, "PROBE_APP", "Again", actor=ADMIN)


async def test_environments_are_removed_or_kept_on_their_own(factory: Factory) -> None:
    await setup_app(factory, "DEV", "SIT")
    await incident(factory, "DEV")

    async with factory() as session:
        sit = await registry_admin.delete_environment(
            session, "PROBE_APP", "SIT", confirm="sit", actor=ADMIN, reason="not used"
        )
        dev = await registry_admin.delete_environment(
            session, "PROBE_APP", "DEV", confirm="DEV", actor=ADMIN, reason="decommissioned"
        )
        await session.commit()

    assert (sit.kind, dev.kind) == ("removed", "kept_as_history")
    rows = await raw(
        factory,
        "SELECT e.key, e.deleted_at IS NOT NULL FROM environments e JOIN products p "
        "ON p.id = e.product_id WHERE p.key = 'PROBE_APP'",
    )
    assert rows == [("DEV", True)]
    async with factory() as session:
        product = await session.scalar(select(Product).where(Product.key == "PROBE_APP"))
        assert product is not None
        envs = await session.scalars(
            select(Environment).where(Environment.product_id == product.id)
        )
        assert list(envs) == []
        assert await session.scalar(select(Incident).where(Incident.product == "PROBE_APP")) is None
    async with factory() as session:
        with pytest.raises(RegistryError, match="kept as history"):
            await add_environment(session, "PROBE_APP", "dev", actor=ADMIN, reason="again")


# ---- rename -------------------------------------------------------------------------------------


async def test_a_key_change_moves_every_row_that_names_it(factory: Factory) -> None:
    await setup_app(factory, "DEV")
    await incident(factory, closed=True)

    async with factory() as session:
        done = await registry_admin.update_product(
            session,
            "PROBE_APP",
            new_key="renamed_app",
            new_name=None,
            actor=ADMIN,
            reason="rebrand",
        )
        await session.commit()

    assert done.key == "RENAMED_APP"
    [(product, grouping, workflow)] = await raw(
        factory, "SELECT product, grouping_key, workflow_id FROM incidents"
    )
    assert product == "RENAMED_APP"
    assert grouping.startswith("RENAMED_APP:DEV:")
    assert workflow.startswith("incident:RENAMED_APP:DEV:")
    assert await raw(factory, "SELECT 1 FROM products WHERE key = 'PROBE_APP'") == []
    block = await audit(factory, "PRODUCT_RENAMED")
    assert (
        block.payload["from"]["key"] == "PROBE_APP" and block.payload["to"]["key"] == "RENAMED_APP"
    )
    assert any("Kafka" in note for note in done.notes)


async def test_a_key_does_not_change_while_an_incident_is_open(factory: Factory) -> None:
    await setup_app(factory, "DEV")
    await incident(factory)

    async with factory() as session:
        with pytest.raises(RegistryChangeError) as refused:
            await registry_admin.update_product(
                session, "PROBE_APP", new_key="RENAMED_APP", new_name=None, actor=ADMIN, reason="x"
            )
        with pytest.raises(RegistryChangeError) as env_refused:
            await registry_admin.rename_environment(
                session, "PROBE_APP", "DEV", new_key="QA", actor=ADMIN, reason="x"
            )
    assert (refused.value.status, refused.value.code) == (409, "RENAME_BLOCKED")
    assert "1 open incidents" in refused.value.message
    assert env_refused.value.code == "RENAME_BLOCKED"


async def test_an_environment_key_change_moves_its_rows(factory: Factory) -> None:
    await setup_app(factory, "DEV")
    await incident(factory, closed=True)

    async with factory() as session:
        await registry_admin.rename_environment(
            session, "PROBE_APP", "DEV", new_key="qa", actor=ADMIN, reason="renamed by ops"
        )
        await session.commit()

    [(env, grouping, workflow)] = await raw(
        factory, "SELECT environment, grouping_key, workflow_id FROM incidents"
    )
    assert env == "QA" and grouping.startswith("PROBE_APP:QA:")
    assert workflow.startswith("incident:PROBE_APP:QA:")
    assert (await audit(factory, "ENVIRONMENT_RENAMED")).target_id == "PROBE_APP/QA"


async def test_a_name_changes_any_time_and_nothing_else_moves(factory: Factory) -> None:
    await setup_app(factory, "DEV")
    await incident(factory)  # open: a name change is still fine

    async with factory() as session:
        done = await registry_admin.update_product(
            session, "PROBE_APP", new_key=None, new_name="Probe App 2", actor=ADMIN, reason="typo"
        )
        await session.commit()

    assert (done.key, done.name, done.notes) == ("PROBE_APP", "Probe App 2", [])
    assert (await audit(factory, "PRODUCT_UPDATED")).payload["to"]["name"] == "Probe App 2"
    async with factory() as session:
        with pytest.raises(RegistryChangeError, match="as they are"):
            await registry_admin.update_product(
                session, "PROBE_APP", new_key="PROBE_APP", new_name=None, actor=ADMIN, reason="x"
            )


# ---- the API ------------------------------------------------------------------------------------


async def test_only_an_admin_edits_or_deletes_from_the_console(
    db_client: AsyncClient, factory: Factory
) -> None:
    await setup_app(factory, "DEV", "SIT")
    body = {"confirm": "PROBE_APP", "reason": "cleanup"}
    operator = await auth_headers(db_client, "Operator")
    refused = await db_client.request(
        "DELETE", "/api/v1/products/PROBE_APP", json=body, headers=operator
    )
    assert refused.status_code == 403

    admin = await auth_headers(db_client, "Admin")
    renamed = await db_client.patch(
        "/api/v1/products/PROBE_APP",
        json={"name": "Probe", "reason": "shorter"},
        headers=admin,
    )
    assert (renamed.status_code, renamed.json()["data"]["product"]["name"]) == (200, "Probe")
    env = await db_client.patch(
        "/api/v1/products/PROBE_APP/environments/SIT",
        json={"key": "qa", "reason": "renamed"},
        headers=admin,
    )
    assert env.status_code == 200
    assert [e["key"] for e in env.json()["data"]["environments"]] == ["DEV", "QA"]
    wrong = await db_client.request(
        "DELETE", "/api/v1/products/PROBE_APP", json={**body, "confirm": "x"}, headers=admin
    )
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (422, "CONFIRMATION_MISMATCH")

    deleted = await db_client.request(
        "DELETE", "/api/v1/products/PROBE_APP", json=body, headers=admin
    )
    assert deleted.status_code == 200
    assert deleted.json()["data"]["kind"] == "removed"
    listed = await db_client.get("/api/v1/products", headers=admin)
    assert "PROBE_APP" not in {p["key"] for p in listed.json()["data"]}
    gone = await db_client.request("DELETE", "/api/v1/products/PROBE_APP", json=body, headers=admin)
    assert (gone.status_code, gone.json()["error"]["code"]) == (404, "PRODUCT_NOT_FOUND")
