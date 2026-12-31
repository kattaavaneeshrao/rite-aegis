"""Statuses on a saved System Map (stories M-03, M-07): from incidents, log lines, probes, the
log source, heartbeats and saved tests; never "connected" without a live signal."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from app.integrations.status import OpenIncident, ProbeSeen, component_statuses, link_statuses
from app.repositories.agent_repo import agent_status
from app.services.system_health import Service


def component(cid: str, type_: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": type_, "name": cid.title(), "x": 1, "y": 1, "values": values}


BODY = {
    "components": [
        component("aegis", "aegis"),
        component("loki", "loki"),
        component("loader", "app", components=["ritesync-loader"], rules=["F19", "F20"]),
        component("fusion", "saas", rules=["F01", "F02"]),
        component("target", "database", rules=["F23"], host="db.example.com"),
        component("dashboards", "grafana"),
        component("web", "frontend", url="https://app.example.com"),
    ],
    "links": [
        {"id": "l1", "a": "loader", "b": "target", "label": "Batch insert"},
        {"id": "l2", "a": "target", "b": "fusion", "label": "x"},
        {"id": "l3", "a": "aegis", "b": "loki", "label": "Reads the logs"},
    ],
}
UP = Service("Log source (DEV)", "log_source", "up", "running", None)


def statuses(**overrides: Any) -> Any:
    given: dict[str, Any] = {
        "incidents": [],
        "logged": set(),
        "silent": set(),
        "agents": {"Planning agent": "running"},
        "source": UP,
        "tests": {},
    }
    given.update(overrides)
    return component_statuses(BODY, **given)


def test_nothing_is_called_connected_without_a_signal() -> None:
    found = statuses(source=None)
    assert {cid: s.status for cid, s in found.items()} == {
        "aegis": "connected",
        "loki": "not_monitored",
        "loader": "not_monitored",
        "fusion": "not_monitored",
        "target": "not_monitored",
        "dashboards": "not_monitored",
        "web": "not_monitored",
    }
    assert found["loader"].reasons == ["No lines in a day"]
    assert found["fusion"].reasons == ["Aegis has no signal for it"]
    assert found["web"].reasons == ["Waiting for its first probe"]


def test_a_test_passed_at_save_time_is_not_a_live_signal() -> None:
    found = statuses(tests={"target": {"ok": True, "detail": "reachable"}})
    assert found["target"].status == "not_monitored"


def test_incidents_lines_silence_and_tests_decide_the_status() -> None:
    critical = OpenIncident("i1", "F02", "CRITICAL", "Fusion outage")
    anomaly = OpenIncident(
        "i2", "U01", "MEDIUM", "New error in the loader", frozenset({"ritesync-loader"})
    )
    found = statuses(
        incidents=[critical, anomaly],
        logged={"ritesync-loader"},
        tests={"dashboards": {"ok": True, "detail": "Healthy · Grafana 11.2"}},
        probes={"target": ProbeSeen(True, "db.example.com:1521 is reachable")},
    )
    assert found["fusion"].status == "down" and found["fusion"].incident_ids == ["i1"]
    assert found["loader"].status == "degraded" and found["loader"].incident_ids == ["i2"]
    assert found["target"].status == "connected"  # it answers its probe
    assert found["dashboards"].status == "connected"
    assert found["loki"].status == "connected"

    assert statuses(logged={"ritesync-loader"}, silent={"ritesync-loader"})["loader"].reasons == [
        "ritesync-loader has gone silent"
    ]


def test_aegis_and_loki_follow_heartbeats_and_the_connector() -> None:
    behind = statuses(
        agents={"Planning agent": "degraded"},
        source=Service("Log source (DEV)", "log_source", "down", "token rejected", None),
    )
    assert behind["aegis"].status == "degraded"
    assert (behind["loki"].status, behind["loki"].reasons) == ("down", ["token rejected"])


def test_a_loki_waiting_for_its_log_mapping_is_not_monitored_with_the_reason() -> None:
    reason = "PWP has no log mapping yet; an Admin sets one under Catalog, Log mapping"
    waiting = statuses(source=Service("Log source (DEV)", "log_source", "unknown", reason, None))
    assert (waiting["loki"].status, waiting["loki"].reasons) == ("not_monitored", [reason])


def test_an_agent_with_no_ai_model_isnt_called_running() -> None:
    """An agent that calls a model but has none linked only has its fallback (story M-05)."""
    now = datetime(2026, 10, 19, 13, 0, tzinfo=UTC)
    detection = SimpleNamespace(
        key="detect", deployed=True, last_heartbeat_at=now, ai_model_id=None
    )
    assert agent_status(detection, now, needs_model=True) == "no_model"  # type: ignore[arg-type]
    assert agent_status(detection, now) == "running"  # type: ignore[arg-type]
    linked = SimpleNamespace(
        key="diagnose", deployed=True, last_heartbeat_at=now, ai_model_id=uuid.uuid4()
    )
    assert agent_status(linked, now, needs_model=True) == "running"  # type: ignore[arg-type]
    silent = SimpleNamespace(
        key="diagnose", deployed=True, last_heartbeat_at=None, ai_model_id=None
    )
    assert agent_status(silent, now, needs_model=True) == "degraded"  # type: ignore[arg-type]
    # With every environment's mode off the Detect agent doesn't run (migration 0047).
    assert agent_status(detection, now, off_everywhere=True) == "not_deployed"  # type: ignore[arg-type]

    aegis = statuses(agents={"Diagnose agent": "no_model", "Planning agent": "running"})["aegis"]
    assert (aegis.status, aegis.reasons) == (
        "degraded",
        ["Diagnose agent: no AI model; only its fallback decides"],
    )


def test_a_component_not_answering_its_probe_is_down_with_its_incident() -> None:
    since = datetime(2026, 10, 18, 9, 30, tzinfo=UTC)
    unreachable = OpenIncident(
        "i3", "U01", "HIGH", "Web app isn't answering", frozenset({"map/web"})
    )
    found = statuses(
        incidents=[unreachable],
        probes={"web": ProbeSeen(False, "The address answered HTTP 503", since)},
    )
    assert found["web"].status == "down"
    assert found["web"].incident_ids == ["i3"]
    assert "Not answering since 09:30 UTC: The address answered HTTP 503" in found["web"].reasons


def test_a_link_is_as_bad_as_the_worse_end_aegis_can_see() -> None:
    found = statuses(incidents=[OpenIncident("i1", "F02", "CRITICAL", "Fusion outage")])
    links = link_statuses(BODY, found)
    assert links == {"l1": "not_monitored", "l2": "down", "l3": "connected"}
