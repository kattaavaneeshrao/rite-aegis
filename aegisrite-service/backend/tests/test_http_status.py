"""An HTTP status sets a line's level: 5xx (by default) is an error, other 4xx a warning, and an
Admin can list more statuses as errors per application. The mapping suggester finds the status."""

import json
from datetime import UTC, datetime

import pytest
from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent
from pydantic import ValidationError

from app.signals.mapping import SignalMapping
from app.signals.mapping_suggest import SampleLine, draft, judge

FACTORY = EventFactory(InstanceIdentity("web-dev-loki", "WEBAPP", "DEV"))
T0 = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)


def access(status: int, *, level: str | None = "info", **extra: object) -> SignalEvent:
    body: dict[str, object] = {"msg": "GET /api/orders/42", "statusCode": status, **extra}
    if level is not None:
        body["level"] = level
    return FACTORY.log(time=T0, key=f"{status}|{level}|{extra}", message=json.dumps(body))


def mapping(**changes: object) -> SignalMapping:
    return SignalMapping.model_validate(
        {
            "product": "WEBAPP",
            "fields": {"level": {"json": ["level"]}, "status": {"json": ["statusCode"]}},
            **changes,
        }
    )


@pytest.mark.parametrize(
    ("status", "level", "expected"),
    [
        (500, "info", "error"),
        (503, None, "error"),
        (404, "info", "warn"),
        (401, None, "warn"),
        (200, "info", "info"),
        (302, None, None),
        (404, "error", "error"),  # never lower than the line's own level
        (500, "fatal", "fatal"),
    ],
)
def test_the_status_sets_the_level(status: int, level: str | None, expected: str | None) -> None:
    applied = mapping().apply(access(status, level=level))
    assert applied.level == expected
    assert applied.data["attributes"] == {"http_status": status}


def test_an_application_can_count_4xx_or_single_codes_as_errors() -> None:
    every_4xx = mapping(error_statuses=["5xx", "4xx"])
    assert every_4xx.apply(access(404)).level == "error"
    some = mapping(error_statuses=["5xx", "401", "429"])
    assert some.apply(access(401)).level == "error"
    assert some.apply(access(429)).level == "error"
    assert some.apply(access(404)).level == "warn"
    only_named = mapping(error_statuses=["503"])
    assert only_named.apply(access(500)).level == "info"
    assert only_named.apply(access(503)).level == "error"


@pytest.mark.parametrize("wrong", [["5XX0"], ["600"], ["4x"], ["abc"]])
def test_error_statuses_are_classes_or_codes(wrong: list[str]) -> None:
    with pytest.raises(ValidationError, match="error statuses"):
        mapping(error_statuses=wrong)


def test_a_status_that_is_not_a_number_changes_nothing() -> None:
    line = FACTORY.log(time=T0, key="x", message=json.dumps({"level": "info", "statusCode": "ok"}))
    applied = mapping().apply(line)
    assert applied.level == "info" and "attributes" not in applied.data


def test_a_mapping_without_a_status_source_is_unchanged() -> None:
    plain = SignalMapping.model_validate(
        {"product": "WEBAPP", "fields": {"level": {"json": ["level"]}}}
    )
    assert plain.apply(access(500)).level == "info"


def web_lines(count: int = 100) -> list[SampleLine]:
    statuses = [200, 200, 201, 404, 500]
    return [
        SampleLine(
            labels={"service_name": "web"},
            text=json.dumps(
                {
                    "level": "info",
                    "msg": f"request {i}",
                    "statusCode": statuses[i % len(statuses)],
                    "status": ["DONE", "FAILED"][i % 2],
                }
            ),
        )
        for i in range(count)
    ]


def test_the_suggester_finds_the_http_status_and_keeps_a_business_status_as_an_attribute() -> None:
    made = draft(web_lines(), "WEBAPP", "DEV")
    assert made.body["fields"]["status"] == {"json": ["statusCode"]}
    # "status" holds DONE/FAILED: not an HTTP status, so rules can still match on it.
    assert made.body["attributes"]["status"] == {"json": ["status"]}
    applied = made.mapping().apply(
        FACTORY.log(time=T0, key="s", message=web_lines()[4].text, labels={"service_name": "web"})
    )
    assert applied.level == "error"


def test_an_access_log_line_gives_its_status() -> None:
    lines = [
        SampleLine(
            labels={"job": "nginx"},
            text=f'10.0.0.1 - - [30/Nov/2026:09:00:{i % 60:02d} +0000] "GET /x/{i} HTTP/1.1" '
            f"{[200, 404, 502][i % 3]} 512",
        )
        for i in range(60)
    ]
    made = draft(lines, "WEBAPP", "DEV")
    assert "regex" in made.body["fields"]["status"]
    assert (
        made.mapping()
        .apply(FACTORY.log(time=T0, key="n", message=lines[2].text, labels={"job": "nginx"}))
        .level
        == "error"
    )


@pytest.mark.parametrize(
    ("values", "problem"),
    [(["200", "404", "500"], None), (["DONE", "FAILED"], "its values aren't HTTP statuses")],
)
def test_status_values_are_judged(values: list[str], problem: str | None) -> None:
    assert judge("status", values) == problem
