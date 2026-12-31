"""An application's log mapping and freshness schedule (story A-04): set by an Admin in the
Catalog or by a pack import, kept in the database, read by the signals service.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.audit import AuditBlock
from app.services.log_settings import (
    LogSettingsError,
    freshness_from,
    mapping_from,
    read_freshness,
    read_mappings,
    revisions,
)
from app.services.packs import PACKS_DIR, read_pack
from tests.helpers import auth_headers

RITESYNC_MAPPING = read_pack(PACKS_DIR / "ritesync").log_mapping or {}


# --- No database ---


def test_ritesyncs_pack_brings_its_log_mapping() -> None:
    mapping = mapping_from("RITESYNC", RITESYNC_MAPPING)
    assert mapping.fields.entity.json_keys == ("table", "entityId", "entity_id")
    assert "product" not in RITESYNC_MAPPING  # the application it's saved for says that


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"fields": {"level": {"regex": "no group"}}}, "named group 'value'"),
        ({"levels": {"warning": "loud"}}, "unknown levels"),
        ({"colour": "blue"}, "colour"),
    ],
)
def test_a_broken_mapping_says_where(body: dict[str, Any], message: str) -> None:
    with pytest.raises(LogSettingsError, match=message):
        mapping_from("RITESYNC", body)


def test_a_freshness_table_needs_an_interval() -> None:
    with pytest.raises(LogSettingsError, match="every_minutes"):
        freshness_from({"tables": [{"entity": "STG_X", "every_minutes": 0, "grace_minutes": 0}]})


# --- Against PostgreSQL ---


async def test_an_admin_sets_the_log_mapping_and_the_pipeline_sees_a_new_revision(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    url = "/api/v1/products/RITESYNC/log-mapping"
    admin = await auth_headers(db_client, "Admin")
    assert (await db_client.get(url, headers=admin)).json()["data"]["body"] is None
    async with session_factory() as session:
        mappings, unmapped = await read_mappings(session, ["RITESYNC"])
        before = await revisions(session)
    assert mappings == {} and "has no log mapping yet" in unmapped["RITESYNC"]

    operator = await auth_headers(db_client, "Operator")
    body = {"body": RITESYNC_MAPPING, "reason": "How RiteSync logs"}
    assert (await db_client.put(url, json=body, headers=operator)).status_code == 403
    saved = await db_client.put(url, json=body, headers=admin)
    assert saved.status_code == 200, saved.text
    assert saved.json()["data"]["revision"] == 1

    async with session_factory() as session:
        mappings, unmapped = await read_mappings(session, ["RITESYNC"])
        after = await revisions(session)
        blocks = (
            (
                await session.execute(
                    select(AuditBlock).where(AuditBlock.event_type == "LOG_MAPPING_SAVED")
                )
            )
            .scalars()
            .all()
        )
    assert set(mappings) == {"RITESYNC"} and unmapped == {}
    assert after != before and len(blocks) == 1

    broken = await db_client.put(
        url, json={"body": {"levels": {"x": "loud"}}, "reason": "Typo"}, headers=admin
    )
    assert (broken.status_code, broken.json()["error"]["code"]) == (422, "SETTING_INVALID")


async def test_an_admin_sets_the_freshness_schedule(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    tables = [{"entity": "INV_SUPPLY", "every_minutes": 60, "grace_minutes": 15}]
    saved = await db_client.put(
        "/api/v1/products/RITESYNC/freshness",
        json={"body": {"tables": tables}, "reason": "Hourly loads"},
        headers=admin,
    )
    assert saved.status_code == 200, saved.text
    # The event that marks a finished load is filled in.
    assert saved.json()["data"]["body"]["tables"][0]["event"] == "load.finished"
    async with session_factory() as session:
        [table] = (await read_freshness(session, ["RITESYNC"]))["RITESYNC"].tables
    assert (table.entity, table.every_minutes) == ("INV_SUPPLY", 60)
