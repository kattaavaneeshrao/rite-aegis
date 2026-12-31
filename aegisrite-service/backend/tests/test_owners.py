"""Owners come from the boxes on the environment's System Map (story M-08): an incident goes to
the owner of the box it belongs to, else to the environment's default owner on the Aegis box."""

from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.boxes import box_of
from app.integrations.document import DocumentError, MapDocument, check_document
from app.models.signal_state import SignalLine
from app.services.owners import Owner, owner_on_map
from tests.helpers import auth_headers
from tests.test_requested_plans import save_map


def box(cid: str, type_: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": type_, "name": cid.title(), "x": 1, "y": 1, "values": values}


LOADER = box(
    "loader",
    "backend",
    components=["ritesync-loader"],
    rules=["F19", "F20"],
    owner="Loader team",
    owner_contact="loader@rite.digital",
)
WEB = box("web", "frontend", url="https://app.example.com")  # no owner
AEGIS = box(
    "aegis", "aegis", default_owner="RiteSync support", default_owner_contact="support@rite.digital"
)
BODY = {"components": [AEGIS, LOADER, WEB], "links": []}
SUPPORT = Owner("RiteSync support", "support@rite.digital")


def test_an_incident_goes_to_its_boxs_owner_by_log_name_or_rule() -> None:
    by_log = owner_on_map(BODY, component="ritesync-loader", rule="U01")
    assert (by_log.owner, by_log.box) == (Owner("Loader team", "loader@rite.digital"), "Loader")
    assert owner_on_map(BODY, component=None, rule="F20").owner == by_log.owner


def test_a_box_without_an_owner_or_no_box_goes_to_the_default() -> None:
    probed = owner_on_map(BODY, component="map/web", rule="U01")  # its probe raised it
    assert (probed.owner, probed.box) == (SUPPORT, "Web")
    nowhere = owner_on_map(BODY, component="ritesync-ui", rule="U01")
    assert (nowhere.owner, nowhere.box) == (SUPPORT, None)


def test_with_no_owner_anywhere_nobody_is_routed_to() -> None:
    bare = {"components": [box("aegis", "aegis"), WEB], "links": []}
    found = owner_on_map(bare, component="map/web", rule="U01")
    assert (found.owner, found.box) == (None, "Web")
    assert box_of(bare, component=None, rule=None) is None


def test_an_owner_needs_a_contact() -> None:
    half = {**LOADER, "values": {**LOADER["values"], "owner_contact": ""}}
    with pytest.raises(DocumentError) as refused:
        check_document(MapDocument.model_validate({"components": [AEGIS, half], "links": []}))
    assert "Loader: give both the owner and their contact" in refused.value.problems


async def test_log_names_no_box_lists_are_flagged_on_the_map(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save_map(session_factory, [AEGIS, LOADER, WEB])
    async with session_factory() as session:
        for n, component in enumerate(["ritesync-loader", "ritesync-ui", "ritesync-ui"]):
            session.add(
                SignalLine(
                    id=f"01JAB{n:021d}",
                    product="RITESYNC",
                    environment="LOCAL_STACK",
                    component=component,
                    level="info",
                    time=datetime.now(UTC),
                    text="a line",
                )
            )
        await session.commit()
    headers = await auth_headers(db_client, "Operator")
    live = (await db_client.get("/api/v1/maps/RITESYNC/LOCAL_STACK", headers=headers)).json()
    assert live["data"]["unmapped_log_components"] == ["ritesync-ui"]
