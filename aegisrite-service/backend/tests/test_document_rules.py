"""The six rules written from RiteSync's error document (story 10), and F21 (review S2-04).

Each error line below is the document's own text, as RiteSync recorded it for STALLION, SUNRUN
and SUMMIT. Each must raise its own fault and no other; near misses must raise nothing.
"""

import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent
from prometheus_client import REGISTRY

from app.detection.fallback import fallback_plan
from app.schemas.rule_detection import RuleDetection
from app.services.packs import PACKS_DIR, read_pack
from app.signals.mapping import load_mapping
from app.signals.prefilter import CompiledRule, PreFilter
from app.signals.redaction import SignalRedactor

T0 = datetime(2026, 10, 15, 9, 0, tzinfo=UTC)
FACTORY = EventFactory(InstanceIdentity("ritesync-dev-loki", "RITESYNC", "DEV"))
RULES = [
    CompiledRule("RITESYNC", r["code"], RuleDetection.model_validate(r["detection"]))
    for r in read_pack(PACKS_DIR / "ritesync").rules
]

DOCUMENT_ERRORS = [
    ("F01", "502 Error: Bad Gateway"),
    (
        "F03",
        "Error While Creating The Data Model: PublicReportService::validateSession Failure: "
        "due to invalid BIPSessionToken [25335BB02406ED96BE2393CCDC61F2C5]",
    ),
    (
        "F04",
        "Error While Creating the Data Model: PublicReportServiceImpl::executeCreateObject "
        "Failure: due to object [/~linda.cairns/ConverRiteTest/2404_0.xdm] already exists.",
    ),
    ("F05", "Error while connecting to get CSV file from WSM source. Status code: 404"),
    ("F19", "Error While Insert Into Target Instance: Incorrect syntax near ','."),
    ("F20", "The following tables have duplicates:"),
    # The same text, saying ROW_ID: F21, which a person decides (review S2-04).
    ("F21", "The following tables have duplicates: PO_LINES_ALL (duplicate ROW_ID values)"),
]


def line(message: str, *, entity: str | None = "INV_SUPPLY", level: str = "error") -> SignalEvent:
    event = FACTORY.log(time=T0, key=message, message=message, labels={"job": "rite-sync"})
    return event.model_copy(
        update={
            "level": level,
            "entity_id": entity,
            "component_instance_id": "ritesync-loader",
            "request_id": "1946",
        }
    )


def raised(event: SignalEvent) -> list[tuple[str | None, str | None, str | None]]:
    return [(c.rule_code, c.match, c.entity) for c in PreFilter(RULES).observe(event)]


def test_the_catalog_has_a_rule_for_every_detectable_error_in_the_document() -> None:
    assert sorted(rule.code for rule in RULES) == sorted(code for code, _ in DOCUMENT_ERRORS)


@pytest.mark.parametrize(("code", "message"), DOCUMENT_ERRORS)
def test_each_document_error_raises_its_own_fault_and_no_other(code: str, message: str) -> None:
    assert raised(line(message)) == [(code, "full", "INV_SUPPLY")]


@pytest.mark.parametrize(("code", "message"), DOCUMENT_ERRORS)
def test_the_rules_ignore_case(code: str, message: str) -> None:
    assert raised(line(message.upper())) == [(code, "full", "INV_SUPPLY")]


@pytest.mark.parametrize(
    ("message", "entity"),
    [
        # The table named in the text, when the line itself carries none.
        ("Fusion returned 502 Bad Gateway for table STG_O2C_ORDERS", "STG_O2C_ORDERS"),
        ("The following tables have duplicates: PO_LINES_ALL, PO_HEADERS_ALL", "PO_LINES_ALL"),
    ],
)
def test_the_table_comes_from_the_text_when_the_line_has_none(message: str, entity: str) -> None:
    [(_, _, found)] = raised(line(message, entity=None))
    assert found == entity


@pytest.mark.parametrize(
    ("code", "message", "entity", "entity_from"),
    [
        ("F01", DOCUMENT_ERRORS[0][1], "ritesync-loader", "component"),
        ("F03", DOCUMENT_ERRORS[1][1], "ritesync-loader", "component"),
        # F04's own pattern names the leftover object.
        ("F04", DOCUMENT_ERRORS[2][1], "2404_0.xdm", "xdm_object"),
        ("F05", DOCUMENT_ERRORS[3][1], "ritesync-loader", "component"),
        ("F19", DOCUMENT_ERRORS[4][1], "ritesync-loader", "component"),
        ("F20", DOCUMENT_ERRORS[5][1], "ritesync-loader", "component"),
        # F21's text names its table.
        ("F21", DOCUMENT_ERRORS[6][1], "PO_LINES_ALL", None),
    ],
)
def test_a_document_error_without_a_table_still_raises_its_fault(
    code: str, message: str, entity: str, entity_from: str | None
) -> None:
    """Review S2-03: a line that names no table raises on what it does name, and says so."""
    before = matches_without_entity(code, entity_from or "-")
    [candidate] = PreFilter(RULES).observe(line(message, entity=None))
    assert (candidate.rule_code, candidate.match, candidate.entity) == (code, "full", entity)
    assert candidate.details.get("entity_from") == entity_from
    if entity_from is not None:
        assert matches_without_entity(code, entity_from) == before + 1


def matches_without_entity(code: str, result: str) -> float:
    labels = {"product": "RITESYNC", "rule": code, "result": result}
    return REGISTRY.get_sample_value("aegis_rule_matches_without_entity_total", labels) or 0.0


def test_a_line_naming_nothing_usable_is_counted_and_warned_once_a_minute(
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = [1000.0]
    prefilter = PreFilter(RULES, clock=lambda: clock[0])
    bare = line(DOCUMENT_ERRORS[1][1], entity=None).model_copy(
        update={"component_instance_id": None, "request_id": None}
    )
    before = matches_without_entity("F03", "dropped")
    with caplog.at_level(logging.WARNING, logger="app.signals.prefilter"):
        for _ in range(3):
            assert prefilter.observe(bare) == []
        clock[0] += 61
        assert prefilter.observe(bare) == []
    assert matches_without_entity("F03", "dropped") == before + 4
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "Rule F03" in warnings[0] and "nothing raised" in warnings[0]
    assert "(2 more since the last warning)" in warnings[1]


def test_the_fallback_opens_a_match_without_a_table_as_suspected() -> None:
    """Its plan wants a table the line didn't name, so nothing is proposed until a person
    confirms it; a match on a table opens as before."""
    [tableless] = PreFilter(RULES).observe(line(DOCUMENT_ERRORS[1][1], entity=None))
    [on_a_table] = PreFilter(RULES).observe(line(DOCUMENT_ERRORS[1][1]))
    plan = fallback_plan(tableless, persist_minutes=10)
    assert (plan.action, plan.rule_code, plan.entity, plan.suspected) == (
        "open",
        "F03",
        "ritesync-loader",
        True,
    )
    assert "names no table" in plan.reason
    assert fallback_plan(on_a_table, persist_minutes=10).suspected is False


# ---- F20 or F21: duplicates by primary key or by ROW_ID (review S2-04) -----------------------


@pytest.mark.parametrize(
    ("message", "code"),
    [
        ("The following tables have duplicates: PO_LINES_ALL (duplicate ROW_ID values)", "F21"),
        ("The following tables have duplicates: PO_LINES_ALL (ROW_ID 4411)", "F21"),
        (
            "The following tables have duplicates: PO_LINES_ALL (duplicate primary key PO_LINE_ID)",
            "F20",
        ),
        # The loader's JSON line, with the pk.discovery field it logs (pkSource, clean-day case).
        (
            json.dumps(
                {"pkSource": "ROW_ID", "msg": "The following tables have duplicates: PO_LINES_ALL"}
            ),
            "F21",
        ),
        # The line can't tell: F20, and the agent may still say F21 (G18).
        ("The following tables have duplicates: PO_LINES_ALL", "F20"),
    ],
)
def test_duplicates_the_line_says_are_by_row_id_raise_f21_not_f20(message: str, code: str) -> None:
    assert raised(line(message, entity=None)) == [(code, "full", "PO_LINES_ALL")]


@pytest.mark.parametrize(
    "message",
    [
        "503 Error: Service Unavailable",  # F06, not F01
        "upstream answered 5020 Bad Gateway",  # not 502
        "PublicReportService::validateSession succeeded",
        "Data model 2404_0.xdm created",
        "Error while connecting to get CSV file from WSM source. Status code: 500",
        "The e-mail endpoint answered HTTP 404",  # RS-NTF-004, not F05
        "Error While Insert Into Target Instance: Incorrect syntax near 'FROM'.",
        "No duplicates found in the following tables: PO_LINES_ALL",
    ],
)
def test_near_misses_raise_nothing(message: str) -> None:
    assert raised(line(message)) == []


@pytest.mark.parametrize(("code", "message"), DOCUMENT_ERRORS)
def test_the_same_text_logged_as_info_raises_nothing(code: str, message: str) -> None:
    assert raised(line(message, level="info")) == []


def test_a_ritesync_json_line_raises_through_the_real_mapping() -> None:
    """The way RiteSync's loader logs on DEV: JSON with the table in `table` (15 Oct)."""
    body: dict[str, Any] = {
        "ts": T0.isoformat(),
        "level": "ERROR",
        "service": "ritesync-loader",
        "requestId": "1946",
        "event": "bip.datamodel.create",
        "outcome": "failed",
        "table": "AP_INVOICES_ALL",
        "msg": DOCUMENT_ERRORS[1][1],
    }
    redactor = SignalRedactor()
    event = FACTORY.log(
        time=T0,
        key="json",
        message=json.dumps(body),
        labels={"job": "rite-sync", "component": "ritesync-loader", "level": "error"},
    )
    event = redactor.redact(event).model_copy(update={"redaction_version": redactor.version})
    normalised = load_mapping("RITESYNC").apply(event)
    assert raised(normalised) == [("F03", "full", "AP_INVOICES_ALL")]


@pytest.mark.parametrize(("code", "message"), DOCUMENT_ERRORS)
def test_each_document_error_still_raises_its_fault_after_the_connectors_redaction(
    code: str, message: str
) -> None:
    """Lines reach the pre-filter redacted (G3). F04's line names a user in its catalog path,
    so its rule must match past the redaction marker, and take only the file name."""
    redactor = SignalRedactor()
    event = redactor.redact(line(message))
    assert raised(event) == [(code, "full", "INV_SUPPLY")]


def test_f04_takes_the_objects_file_name_not_the_users_path() -> None:
    import re

    [f04] = [r for r in read_pack(PACKS_DIR / "ritesync").rules if r["code"] == "F04"]
    regex = re.compile(f04["detection"]["match"]["message_regex"])
    redacted = SignalRedactor().redact(line(DOCUMENT_ERRORS[2][1]))
    message = str(redacted.data["message"])
    assert "linda" not in message
    for text in (DOCUMENT_ERRORS[2][1], message):
        found = regex.search(text)
        assert found is not None and found.group("xdm_object") == "2404_0.xdm"
