"""RiteSync's seeded knowledge (story 20, solution plan section 6): the runbook's workarounds
from the error document, action pages that match the action catalog, and past fixes seeded
from the document's examples, plainly marked as such."""

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.knowledge.fallback import CatalogSearch
from app.services.packs import KNOWLEDGE_PACKS_DIR, PACKS_DIR

KNOWLEDGE = KNOWLEDGE_PACKS_DIR / "ritesync" / "knowledge"
# The faults the POC's solution plan covers (section 5).
POC_FAULTS = ("F01", "F03", "F04", "F05", "F10", "F19", "F20", "F21")
SEEDED = "Seeded from the error document"


def fixes() -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((KNOWLEDGE / "fixes").glob("*.json"))
    ]


def catalog(kind: str, code: str) -> dict[str, Any]:
    item: dict[str, Any] = json.loads(
        (KNOWLEDGE / "catalog" / kind / f"{code}.json").read_text(encoding="utf-8")
    )
    return item


@pytest.mark.parametrize("code", POC_FAULTS)
def test_every_poc_fault_has_at_least_two_passages_about_it_without_kb(code: str) -> None:
    fault = catalog("faults", code)
    passages = CatalogSearch().search("RITESYNC", fault["title"], rule_code=code)
    about_it = [
        p
        for p in passages
        if p.ref == code or p.ref.endswith(f"#{code}") or f"{code} " in (p.title or "")
    ]
    assert len(about_it) >= 2, [p.ref for p in passages]
    assert passages[0].ref == code
    assert [p.citation_id for p in passages] == [f"c{n}" for n in range(1, len(passages) + 1)]


def test_the_runbook_section_and_past_fixes_follow_the_matched_rule() -> None:
    passages = CatalogSearch().search(
        "RITESYNC", "executeCreateObject Failure: already exists", rule_code="F04"
    )
    kinds = [(p.kind, p.ref) for p in passages[:4]]
    assert kinds[:2] == [("catalog", "F04"), ("runbook", "fault-runbook.md#F04")]
    assert {kind for kind, _ in kinds[2:]} == {"fix"}
    assert "ConverRite folder" in passages[1].content


def test_without_a_rule_the_search_is_by_words_only() -> None:
    passages = CatalogSearch().search("RITESYNC", "The following tables have duplicates:")
    assert {p.kind for p in passages} == {"catalog"}


def test_there_are_ten_to_twenty_seeded_fixes_each_marked_and_redacted() -> None:
    seeded = fixes()
    assert 10 <= len(seeded) <= 20
    codes = {fix["rule_id"] for fix in seeded}
    assert codes == set(POC_FAULTS)
    for fix in seeded:
        assert fix["seeded"] is True and fix["fix_id"].startswith("seed-")
        # Marked where people and the model read it: kb keeps the title and resolution.
        assert fix["title"].startswith(SEEDED) and SEEDED in fix["resolution"]
        assert fix["verification_outcome"] == "unverified"
        text = json.dumps(fix)
        assert "linda" not in text.lower(), fix["fix_id"]  # the document's user name
        assert not re.search(r"[0-9A-F]{32}", text), fix["fix_id"]  # its session token


def test_seeded_fixes_name_their_aegis_action_or_say_there_is_none() -> None:
    plans = {
        "F01": "A01",
        "F03": "A01",
        "F04": "A02",
        "F05": "A01",
        "F19": "A03",
        "F20": "A04",
    }
    for fix in fixes():
        expected = plans.get(fix["rule_id"])
        if fix["resolution_type"] == "action":
            assert expected and expected in fix["resolution"], fix["fix_id"]
        else:
            assert "no action" in fix["resolution"].lower() or "a person" in fix["resolution"]


def test_the_runbook_has_the_documents_workaround_for_every_poc_fault() -> None:
    text = (KNOWLEDGE / "runbooks" / "fault-runbook.md").read_text(encoding="utf-8")
    sections = re.split(r"^## ", text, flags=re.MULTILINE)
    by_code = {section.split()[0]: section for section in sections[1:]}
    for code in POC_FAULTS:
        assert "From the error document." in by_code[code], code
    assert "Attribute2 to T" in by_code["F20"]
    assert "ORDER_BY column" in by_code["F19"]


def test_each_action_page_says_what_the_action_catalog_says() -> None:
    actions = yaml.safe_load((PACKS_DIR / "ritesync" / "actions.yaml").read_text(encoding="utf-8"))[
        "actions"
    ]
    for action in actions:
        page = catalog("actions", action["code"])
        assert page["title"] == action["name"], action["code"]
        assert page["description"] == " ".join(action["description"].split())
        assert page["attributes"]["preview"] == action["preview"]
        for field in ("precondition", "verification", "rollback"):
            assert action[field] in page["notes"], (action["code"], field)


def test_the_pack_loads_the_fixes_into_kb() -> None:
    manifest = yaml.safe_load((KNOWLEDGE.parent / "pack.yaml").read_text(encoding="utf-8"))
    [source] = [s for s in manifest["sources"] if s["kind"] == "fix_history"]
    assert source["records"] == {"kind": "fix", "glob": "knowledge/fixes/*.json"}
    assert len(list(Path(KNOWLEDGE.parent).glob(source["records"]["glob"]))) == len(fixes())
