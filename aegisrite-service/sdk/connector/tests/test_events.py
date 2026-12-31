from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from aegis_connector import (
    EventFactory,
    EventType,
    InstanceIdentity,
    SignalEvent,
    deterministic_ulid,
    raw_topic,
)

from .support import IDENTITY

ULID = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
MOMENT = datetime(2026, 10, 12, 12, 0, 0, 123_456, tzinfo=UTC)


def decode_time_ms(ulid: str) -> int:
    value = 0
    for char in ulid[:10]:
        value = value * 32 + CROCKFORD.index(char)
    return value


class TestDeterministicUlid:
    def test_is_a_valid_ulid(self) -> None:
        assert ULID.match(deterministic_ulid(MOMENT, "key"))

    def test_same_input_gives_the_same_id(self) -> None:
        assert deterministic_ulid(MOMENT, "key") == deterministic_ulid(MOMENT, "key")

    def test_a_different_key_gives_a_different_id(self) -> None:
        assert deterministic_ulid(MOMENT, "a") != deterministic_ulid(MOMENT, "b")

    def test_a_different_time_gives_a_different_id(self) -> None:
        assert deterministic_ulid(MOMENT, "a") != deterministic_ulid(MOMENT + timedelta(seconds=1), "a")

    def test_ids_sort_by_time(self) -> None:
        earlier = deterministic_ulid(MOMENT, "zzz")
        later = deterministic_ulid(MOMENT + timedelta(milliseconds=1), "aaa")
        assert earlier < later

    def test_the_time_part_decodes_to_the_milliseconds(self) -> None:
        expected = int(MOMENT.timestamp() * 1000)
        assert decode_time_ms(deterministic_ulid(MOMENT, "k")) == expected

    def test_the_epoch_has_an_all_zero_time_part(self) -> None:
        assert deterministic_ulid(datetime(1970, 1, 1, tzinfo=UTC), "k").startswith("0000000000")

    def test_the_same_instant_in_another_zone_gives_the_same_id(self) -> None:
        local = MOMENT.astimezone(timezone(timedelta(hours=5, minutes=30)))
        assert deterministic_ulid(local, "k") == deterministic_ulid(MOMENT, "k")

    def test_a_naive_datetime_is_refused(self) -> None:
        with pytest.raises(ValueError, match="timezone-aware"):
            deterministic_ulid(datetime(2026, 1, 1), "k")

    def test_a_time_before_the_epoch_is_refused(self) -> None:
        with pytest.raises(ValueError, match="range"):
            deterministic_ulid(datetime(1969, 12, 31, tzinfo=UTC), "k")


def valid_event_kwargs() -> dict[str, object]:
    return {
        "id": deterministic_ulid(MOMENT, "k"),
        "type": EventType.LOG,
        "source": "connector/demo-local",
        "time": MOMENT,
        "product": "demo",
        "environment": "LOCAL_STACK",
        "data": {"message": "hello"},
    }


class TestSignalEvent:
    def test_a_valid_event_builds_with_defaults(self) -> None:
        event = SignalEvent.model_validate(valid_event_kwargs())
        assert event.specversion == "1.0"
        assert event.schema_version == "1"
        assert event.redaction_version is None

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("id", "not-a-ulid"),
            ("source", "somewhere-else"),
            ("source", "connector/"),
            ("time", datetime(2026, 1, 1)),
            ("traceparent", "00-short-00"),
            ("product", ""),
            ("environment", ""),
            ("specversion", "2.0"),
        ],
    )
    def test_invalid_fields_are_rejected(self, field: str, value: object) -> None:
        with pytest.raises(ValidationError):
            SignalEvent.model_validate({**valid_event_kwargs(), field: value})

    def test_unknown_fields_are_rejected(self) -> None:
        with pytest.raises(ValidationError):
            SignalEvent.model_validate({**valid_event_kwargs(), "surprise": 1})

    def test_a_valid_traceparent_is_accepted(self) -> None:
        traceparent = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
        assert (
            SignalEvent.model_validate({**valid_event_kwargs(), "traceparent": traceparent}).traceparent
            == traceparent
        )

    def test_events_are_immutable(self) -> None:
        event = SignalEvent.model_validate(valid_event_kwargs())
        with pytest.raises(ValidationError):
            event.product = "other"  # type: ignore[misc]

    def test_json_omits_unset_optionals_and_round_trips(self) -> None:
        event = SignalEvent.model_validate(valid_event_kwargs())
        document = json.loads(event.to_json())
        assert "entity_id" not in document
        assert "traceparent" not in document
        assert document["type"] == "aegis.signal.log"
        assert SignalEvent.model_validate_json(event.to_json()) == event

    def test_the_partition_key_is_environment_and_component(self) -> None:
        event = SignalEvent.model_validate({**valid_event_kwargs(), "component_instance_id": "cmp_7f3"})
        assert event.partition_key == "LOCAL_STACK:cmp_7f3"

    def test_the_partition_key_has_a_placeholder_without_a_component(self) -> None:
        assert SignalEvent.model_validate(valid_event_kwargs()).partition_key == "LOCAL_STACK:-"


class TestRawTopic:
    def test_is_lower_cased(self) -> None:
        assert raw_topic("RITESYNC") == "signals.raw.ritesync"

    @pytest.mark.parametrize("product", ["", "bad name", "dots.are.out", "-leading", "ünï"])
    def test_unusable_names_are_refused(self, product: str) -> None:
        with pytest.raises(ValueError, match="topic"):
            raw_topic(product)


class TestEventFactory:
    def test_events_carry_the_instances_identity(self) -> None:
        event = EventFactory(IDENTITY).log(time=MOMENT, key="k", message="hi")
        assert (event.source, event.product, event.environment) == (
            "connector/demo-local",
            "demo",
            "LOCAL_STACK",
        )

    def test_the_component_instance_id_is_carried(self) -> None:
        identity = InstanceIdentity(id="x", product="p", environment="E", component_instance_id="cmp_1")
        assert EventFactory(identity).log(time=MOMENT, key="k", message="m").component_instance_id == "cmp_1"

    def test_the_same_record_gives_the_same_id(self) -> None:
        factory = EventFactory(IDENTITY)
        assert (
            factory.log(time=MOMENT, key="k", message="a").id
            == factory.log(time=MOMENT, key="k", message="b").id
        )

    def test_two_instances_never_share_an_id_for_the_same_record(self) -> None:
        other = InstanceIdentity(id="other", product="demo", environment="LOCAL_STACK")
        assert (
            EventFactory(IDENTITY).log(time=MOMENT, key="k", message="m").id
            != EventFactory(other).log(time=MOMENT, key="k", message="m").id
        )

    def test_a_log_carries_the_message_and_labels(self) -> None:
        event = EventFactory(IDENTITY).log(
            time=MOMENT,
            key="k",
            message="boom",
            level="error",
            labels={"app": "extractor"},
            request_id="2404",
        )
        assert event.type is EventType.LOG
        assert event.data == {"message": "boom", "labels": {"app": "extractor"}}
        assert (event.level, event.request_id) == ("error", "2404")

    def test_a_log_without_labels_has_none(self) -> None:
        assert EventFactory(IDENTITY).log(time=MOMENT, key="k", message="m").data == {"message": "m"}

    def test_the_event_type_is_part_of_the_id(self) -> None:
        factory = EventFactory(IDENTITY)
        log = factory.make(event_type=EventType.LOG, time=MOMENT, key="k", data={})
        probe = factory.make(event_type=EventType.PROBE, time=MOMENT, key="k", data={})
        assert log.id != probe.id
