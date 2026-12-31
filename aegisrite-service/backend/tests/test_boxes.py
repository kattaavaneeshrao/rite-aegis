"""Which boxes on the System Map an action changes (story M-09): from the kinds it `affects`, in
any shape of product; the incident's own box first."""

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.boxes import affected_boxes, evidence_component, kinds_of
from app.services.packs import PACKS_DIR, read_pack
from tests.test_approve_and_run import approval_row, awaiting_approval, make_executor
from tests.test_requested_plans import save_map


def box(cid: str, type_: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": type_, "name": cid.title(), "x": 1, "y": 1, "values": values}


AEGIS = box("aegis", "aegis")
SPLIT = {
    "components": [
        AEGIS,
        box("web", "frontend", url="https://app.example.com"),
        box("extractor", "backend", components=["ritesync-extractor"], rules=["F01"]),
        box("loader", "backend", components=["ritesync-loader"]),
        box("control", "database", engine="Oracle"),
    ],
    "links": [],
}
COMBINED = {
    "components": [AEGIS, box("ritesync", "app", covers="Frontend, backend and database")],
    "links": [],
}


def test_an_application_service_counts_as_what_it_covers() -> None:
    assert kinds_of(box("a", "app", covers="Backend and database")) == {
        "app",
        "backend",
        "database",
    }
    assert kinds_of(box("a", "app")) == {"app", "frontend", "backend"}  # the default


def test_the_incidents_own_box_comes_first_when_it_is_of_the_right_kind() -> None:
    assert affected_boxes(SPLIT, ["backend"], component="ritesync-extractor") == ["Extractor"]
    assert affected_boxes(SPLIT, ["backend"], rule="F01") == ["Extractor"]
    # Not its own kind: every box of the kind the action changes.
    assert affected_boxes(SPLIT, ["database"], component="ritesync-extractor") == ["Control"]
    assert affected_boxes(SPLIT, ["backend"]) == ["Extractor", "Loader"]


def test_any_shape_of_product_works() -> None:
    assert affected_boxes(COMBINED, ["database"]) == ["Ritesync"]
    assert affected_boxes({"components": [AEGIS], "links": []}, ["backend"]) == []


def test_every_ritesync_action_says_what_it_affects() -> None:
    pack = read_pack(PACKS_DIR / "ritesync")
    assert {a["code"]: a["affects"] for a in pack.actions} == {
        "A01": ["backend"],
        "A02": ["saas"],
        "A03": ["backend", "database"],
        "A04": ["database", "backend"],
        "A05": ["database"],
        "A06": ["database"],
        "A08": ["frontend", "backend"],
    }


def test_the_evidence_names_the_component() -> None:
    pack = {"evidence": [{"line": "x"}, {"component": "ritesync-loader", "line": "y"}]}
    assert evidence_component(pack) == "ritesync-loader"
    assert evidence_component({}) is None


async def test_an_approval_names_the_boxes_its_steps_change(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await save_map(session_factory, SPLIT["components"])
    _, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    approval = await approval_row(session_factory, prepared)
    assert approval.plan is not None
    step = approval.plan[0]
    assert (step["code"], step["affects"]) == ("A01", ["backend"])
    assert step["boxes"] == ["Extractor"]  # F01 is the Extractor's rule
    assert approval.preview["boxes"] == ["Extractor"]
