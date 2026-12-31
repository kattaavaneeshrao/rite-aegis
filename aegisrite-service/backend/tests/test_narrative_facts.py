"""Which services the health commentary is told are not healthy.

A component that is sending log lines has the state "logging". It is healthy, and the commentary
must never be told it is "not up": the model would write that it is down while the same sentence
says it logged 75 lines."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.narratives.facts import HEALTHY_STATES, down_boxes, split_services
from app.services.system_health import Service

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=UTC)


def service(name: str, state: str, kind: str = "component") -> Service:
    return Service(name, kind, state, f"{name} is {state}", NOW)  # type: ignore[arg-type]


def test_components_that_are_logging_and_a_source_that_is_up_are_healthy() -> None:
    services = [
        service("Log source (DEV)", "up", "log_source"),
        service("ritesync-backend", "logging"),
        service("ritesync-loader", "logging"),
    ]
    not_up, healthy = split_services(services)
    assert not_up == []
    assert healthy == 3


@pytest.mark.parametrize("state", ["errors", "silent", "quiet", "degraded", "down", "unknown"])
def test_every_other_state_is_reported(state: str) -> None:
    not_up, healthy = split_services([service("ritesync-loader", state)])
    assert not_up == [
        {
            "name": "ritesync-loader",
            "state": state,
            "detail": f"ritesync-loader is {state}",
        }
    ]
    assert healthy == 0


def test_a_mix_is_split_and_counted() -> None:
    services = [
        service("Log source (DEV)", "up", "log_source"),
        service("backend", "logging"),
        service("loader", "silent"),
    ]
    not_up, healthy = split_services(services)
    assert [s["name"] for s in not_up] == ["loader"]
    assert healthy == 2


def test_the_healthy_states_are_exactly_up_and_logging() -> None:
    assert sorted(HEALTHY_STATES) == ["logging", "up"]


def probe(component_id: str, ok: bool, *, age_seconds: int = 5, interval: int = 15) -> Any:
    return SimpleNamespace(
        component_id=component_id,
        ok=ok,
        detail="The address answered HTTP 502" if not ok else "The address answered HTTP 200",
        checked_at=NOW - timedelta(seconds=age_seconds),
        interval_seconds=interval,
    )


def test_a_box_whose_probe_is_failing_is_reported_as_down() -> None:
    down = down_boxes([probe("ritesync-ui", False), probe("ritesync-api", True)], NOW)
    assert down == [
        {"name": "ritesync-ui", "state": "down", "detail": "The address answered HTTP 502"}
    ]


def test_a_probe_nobody_is_running_any_more_says_nothing() -> None:
    # older than three intervals and a minute (3 * 15 + 60 = 105 s)
    assert down_boxes([probe("ritesync-ui", False, age_seconds=106)], NOW) == []
    assert len(down_boxes([probe("ritesync-ui", False, age_seconds=105)], NOW)) == 1
