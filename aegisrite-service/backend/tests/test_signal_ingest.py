"""Ingest (story 03): raw signals in; normalised signals or dead letters out.

The lines and labels are the shapes seen on RiteSync's DEV Loki on 14 Oct 2026.
"""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest
from aegis_connector.errors import ConfigError, SinkError
from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent

from app.schemas.signals import DeadLetter
from app.settings import LokiSource
from app.signals.connectors import build_instance, instance_id, resolver_for
from app.signals.ingest import Duplicate, Ingest, Normalised, Rejected, SeenIds
from app.signals.kafka import KafkaSink
from app.signals.mapping import SignalMapping, load_mapping
from app.signals.redaction import SignalRedactor

T0 = datetime(2026, 10, 14, 7, 39, 43, 562000, tzinfo=UTC)
FACTORY = EventFactory(InstanceIdentity("ritesync-dev-loki", "RITESYNC", "DEV"))
REDACTOR = SignalRedactor()
MAPPING = load_mapping("RITESYNC")

JSON_LINE = json.dumps(
    {
        "ts": "2026-10-14T07:39:43.562+00:00",
        "level": "ERROR",
        "service": "ritesync-loader",
        "logger": "com.rite.products.loadservice.main.OracleLoadServiceMain",
        "traceId": "89f68aca4c864479ae00fbfd478790da",
        "requestId": "5004",
        "entityId": "INV_SUPPLY",
        "event": "target.merge",
        "errorCode": "RS-TGT-040",
        "msg": "MERGE into target failed",
    }
)
LABELS = {
    "component": "ritesync-loader",
    "entity_id": "INV_SUPPLY",
    "env": "dev",
    "error_code": "RS-TGT-040",
    "event": "target.merge",
    "job": "rite-sync",
    "level": "error",
    "product": "ritesync",
    "request_id": "5004",
    "service_name": "ritesync-loader",
}


def raw(message: str, labels: dict[str, str] | None = None, *, redact: bool = True) -> SignalEvent:
    labels = labels or {"job": "rite-sync"}
    event = FACTORY.log(time=T0, key=message, message=message, labels=labels)
    if redact:
        event = REDACTOR.redact(event).model_copy(update={"redaction_version": REDACTOR.version})
    return event


def ingest(**kwargs: Any) -> Ingest:
    return Ingest({"RITESYNC": MAPPING}, {("RITESYNC", "DEV")}, SeenIds(600), **kwargs)


def process(i: Ingest, event: SignalEvent | bytes) -> Any:
    payload = event if isinstance(event, bytes) else event.to_json().encode()
    return i.process(payload, topic="signals.raw.ritesync", partition=0, offset=7)


# ---- the mapping --------------------------------------------------------------------------


def test_ritesync_mapping_reads_labels_first() -> None:
    event = MAPPING.apply(raw(JSON_LINE, LABELS))
    assert (event.level, event.component_instance_id, event.entity_id, event.request_id) == (
        "error",
        "ritesync-loader",
        "INV_SUPPLY",
        "5004",
    )
    # Labelled values win; trace_id isn't labelled here, so it comes from the JSON line.
    assert event.data["attributes"] == {
        "event": "target.merge",
        "error_code": "RS-TGT-040",
        "trace_id": "89f68aca4c864479ae00fbfd478790da",
    }


def test_json_fields_fill_in_where_labels_are_missing() -> None:
    event = MAPPING.apply(raw(JSON_LINE, {"job": "rite-sync"}))
    assert (event.level, event.component_instance_id, event.entity_id, event.request_id) == (
        "error",
        "ritesync-loader",
        "INV_SUPPLY",
        "5004",
    )
    attributes = event.data["attributes"]
    assert isinstance(attributes, dict)
    assert attributes["error_code"] == "RS-TGT-040"
    assert attributes["trace_id"] == "89f68aca4c864479ae00fbfd478790da"


def test_a_real_dev_line_names_its_table_from_the_json() -> None:
    """DEV's streams carry no entity, event or error-code labels; RiteSync's JSON lines name the
    table in `table` (15 Oct 2026)."""
    line = json.dumps(
        {
            "ts": "2026-10-14T10:31:50.439+00:00",
            "level": "ERROR",
            "service": "ritesync-loader",
            "requestId": "5004",
            "stage": "target",
            "event": "target.connect",
            "outcome": "failed",
            "errorCode": "RS-TGT-001",
            "errorCategory": "CONNECTIVITY",
            "table": "INV_SUPPLY",
            "rootCause": "SQLException: ORA-01017: invalid credential or not authorized",
            "msg": "target.connect failed: ORA-01017: invalid credential or not authorized",
        }
    )
    labels = {
        "component": "ritesync-loader",
        "env": "dev",
        "job": "rite-sync",
        "level": "error",
        "product": "ritesync",
        "service_name": "ritesync-loader",
        "source": "docker",
    }
    event = MAPPING.apply(raw(line, labels))
    assert (event.level, event.component_instance_id, event.entity_id, event.request_id) == (
        "error",
        "ritesync-loader",
        "INV_SUPPLY",
        "5004",
    )
    attributes = event.data["attributes"]
    assert isinstance(attributes, dict)
    assert (attributes["event"], attributes["error_code"]) == ("target.connect", "RS-TGT-001")


@pytest.mark.parametrize(
    ("line", "level"),
    [
        ("2026-10-14 08:26:25,740 INFO werkzeug: 172.19.0.6 - - GET /health 200", "info"),
        (
            "2026-10-14 07:37:16.450 ERROR 1 --- [nio-9098-exec-2] c.r.p.r.configuration."
            "SecurityConfig : Authentication error",
            "error",
        ),
        ("ERROR:ritesync.db:Oracle load failed for local|STACK", "error"),
        ("2026-10-14 06:01:01,625 WARNING sentinel.main: slow loop", "warn"),
        ("no level anywhere in this line", None),
    ],
)
def test_plain_text_levels_come_from_the_regex(line: str, level: str | None) -> None:
    assert MAPPING.apply(raw(line)).level == level


def test_values_the_connector_set_are_kept() -> None:
    event = raw(JSON_LINE, LABELS).model_copy(update={"entity_id": "SET_BY_CONNECTOR"})
    assert MAPPING.apply(event).entity_id == "SET_BY_CONNECTOR"


def test_a_mapping_must_name_known_levels_and_a_value_group() -> None:
    with pytest.raises(ValueError, match="unknown levels"):
        SignalMapping.model_validate({"product": "RITESYNC", "levels": {"warning": "warnish"}})
    with pytest.raises(ValueError, match="named group 'value'"):
        SignalMapping.model_validate(
            {"product": "RITESYNC", "fields": {"level": {"regex": "(INFO|ERROR)"}}}
        )


def test_a_missing_mapping_is_refused() -> None:
    with pytest.raises(ValueError, match="no signal mapping"):
        load_mapping("NOPRODUCT")


# ---- ingest outcomes ----------------------------------------------------------------------


def test_a_redacted_signal_from_a_listed_source_is_normalised() -> None:
    outcome = process(ingest(), raw(JSON_LINE, LABELS))
    assert isinstance(outcome, Normalised)
    assert outcome.event.entity_id == "INV_SUPPLY"


@pytest.mark.parametrize(
    ("payload", "code", "reason"),
    [
        (b"not json at all", "not_json", "not JSON"),
        (b'{"id": "x"}', "not_envelope", "not a signal envelope"),
        (raw("hello", redact=False), "not_redacted", "not redacted at the connector"),
    ],
)
def test_bad_messages_become_dead_letters_with_the_reason(
    payload: bytes | SignalEvent, code: str, reason: str
) -> None:
    outcome = process(ingest(), payload)
    assert isinstance(outcome, Rejected)
    assert outcome.code == code
    assert outcome.dead_letter.reason.startswith(reason)
    assert (outcome.dead_letter.source_topic, outcome.dead_letter.offset) == (
        "signals.raw.ritesync",
        7,
    )
    # The record itself is valid against its contract.
    DeadLetter.model_validate_json(outcome.dead_letter.model_dump_json())


def test_an_unlisted_environment_is_refused() -> None:
    other = EventFactory(InstanceIdentity("ritesync-sit-loki", "RITESYNC", "SIT"))
    event = other.log(time=T0, key="k", message="hello").model_copy(
        update={"redaction_version": REDACTOR.version}
    )
    outcome = process(ingest(), event)
    assert isinstance(outcome, Rejected) and outcome.code == "unknown_source"


def test_a_repeat_within_the_window_is_dropped_and_after_it_passes() -> None:
    now = [0.0]
    i = Ingest({"RITESYNC": MAPPING}, {("RITESYNC", "DEV")}, SeenIds(600, clock=lambda: now[0]))
    event = raw(JSON_LINE, LABELS)
    assert isinstance(process(i, event), Normalised)
    assert isinstance(process(i, event), Duplicate)
    now[0] = 601.0
    assert isinstance(process(i, event), Normalised)


def test_seen_ids_forget_old_entries() -> None:
    now = [0.0]
    seen = SeenIds(10, clock=lambda: now[0])
    for n in range(5):
        seen.check_and_add(f"id-{n}")
    now[0] = 11.0
    seen.check_and_add("fresh")
    assert len(seen) == 1


# ---- connector instances and the Kafka sink -----------------------------------------------

DEV = LokiSource(
    product="RITESYNC",
    environment="DEV",
    component_id="c-loki",
    url="http://dev-host:3100",
    selector='{job="rite-sync"}',
    auth="none",
    tenant=None,
    username=None,
    grafana_url="http://dev-host:3001",
    poll_seconds=2,
)


def test_an_instance_is_built_from_the_saved_map() -> None:
    instance = build_instance(DEV)
    assert instance.metadata.id == instance_id(DEV) == "ritesync-dev-loki"
    assert (instance.metadata.product, instance.metadata.environment) == ("RITESYNC", "DEV")
    assert instance.spec.type == "loki-tail"
    assert instance.spec.schedule.interval == 2
    assert instance.spec.config == {
        "url": "http://dev-host:3100",
        "selector": '{job="rite-sync"}',
        "auth": "none",
    }
    assert instance.spec.secrets == {}


def test_credentials_stay_references_resolved_from_the_map_in_memory() -> None:
    bearer = replace(DEV, auth="bearer", secrets={"token": "glsa_reader_7c2e"})
    assert build_instance(bearer).spec.secrets == {"token": "map://token"}
    assert resolver_for(bearer).resolve("map://token") == "glsa_reader_7c2e"
    assert "glsa_reader_7c2e" not in repr(bearer)

    basic = replace(DEV, auth="basic", username="u", secrets={"username": "u", "password": "p4ss"})
    assert build_instance(basic).spec.secrets == {
        "username": "map://username",
        "password": "map://password",
    }
    assert resolver_for(basic).resolve("map://password") == "p4ss"
    with pytest.raises(ConfigError, match="no token"):
        resolver_for(DEV).resolve("map://token")


class FakeProducer:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[str, bytes, bytes]] = []
        self.fail = fail

    async def send(self, topic: str, *, value: bytes, key: bytes) -> "asyncio.Future[None]":
        if self.fail:
            raise ConnectionError("broker down")
        self.sent.append((topic, key, value))
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.set_result(None)
        return future


async def test_the_sink_publishes_keyed_by_environment_and_component() -> None:
    producer = FakeProducer()
    sink = KafkaSink(producer, "signals.raw.ritesync")
    event = raw(JSON_LINE, LABELS)
    await sink.publish([event])
    ((topic, key, value),) = producer.sent
    assert topic == "signals.raw.ritesync"
    assert key == event.partition_key.encode()
    assert SignalEvent.model_validate_json(value) == event


async def test_a_failed_send_is_a_sink_error_so_the_cursor_is_not_saved() -> None:
    sink = KafkaSink(FakeProducer(fail=True), "signals.raw.ritesync")
    with pytest.raises(SinkError, match="could not publish"):
        await sink.publish([raw("hello")])
