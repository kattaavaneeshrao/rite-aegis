"""Detection intake through the API: validation, redaction and the hand-off to the incident
workflow. Core is replaced by a recording starter."""

import pytest
from httpx import AsyncClient

from app.services import incident_service
from tests.events import generate_f01_event
from tests.fakes import RecordingStarter
from tests.helpers import auth_headers


@pytest.fixture
def starter(monkeypatch: pytest.MonkeyPatch) -> RecordingStarter:
    recording = RecordingStarter()
    monkeypatch.setattr(incident_service, "start_incident_workflow", recording)
    return recording


async def test_f01_event_is_handed_to_its_incident_workflow(
    db_client: AsyncClient, seeded_catalog: None, starter: RecordingStarter
) -> None:
    headers = await auth_headers(db_client)
    event = generate_f01_event()

    resp = await db_client.post(
        "/api/v1/incidents/events", json=event.model_dump(mode="json"), headers=headers
    )

    assert resp.status_code == 202
    data = resp.json()["data"]
    assert data["workflow_id"] == "incident:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    assert data["grouping_key"] == "RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    [(workflow_id, task_queue, detection)] = starter.calls
    assert workflow_id == data["workflow_id"]
    assert task_queue == "ritesync.incidents"
    assert detection.event_id == event.event_id
    assert detection.actor == "operator@aegis.test"
    assert detection.actor_type == "user"


async def test_repeat_on_the_same_table_goes_to_the_same_workflow(
    db_client: AsyncClient, seeded_catalog: None, starter: RecordingStarter
) -> None:
    headers = await auth_headers(db_client)
    for _ in range(2):
        await db_client.post(
            "/api/v1/incidents/events",
            json=generate_f01_event().model_dump(mode="json"),
            headers=headers,
        )
    await db_client.post(
        "/api/v1/incidents/events",
        json=generate_f01_event("STG_AR_INVOICES").model_dump(mode="json"),
        headers=headers,
    )
    workflow_ids = [call[0] for call in starter.calls]
    assert workflow_ids[0] == workflow_ids[1]
    assert workflow_ids[2].endswith(":STG_AR_INVOICES")


async def test_secrets_in_the_diagnostic_pack_are_redacted_before_hand_off(
    db_client: AsyncClient, seeded_catalog: None, starter: RecordingStarter
) -> None:
    headers = await auth_headers(db_client)
    event = generate_f01_event().model_dump(mode="json")
    event["diagnostic_pack"]["db_password"] = "hunter2"

    await db_client.post("/api/v1/incidents/events", json=event, headers=headers)

    [(_, _, detection)] = starter.calls
    assert detection.diagnostic_pack["db_password"] == "[REDACTED]"


async def test_product_name_is_matched_to_its_registry_key(
    db_client: AsyncClient, seeded_catalog: None, starter: RecordingStarter
) -> None:
    headers = await auth_headers(db_client)
    payload = generate_f01_event().model_dump(mode="json") | {"product": "RiteSync"}

    resp = await db_client.post("/api/v1/incidents/events", json=payload, headers=headers)

    assert resp.status_code == 202
    assert starter.calls[0][2].product == "RITESYNC"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"environment": "NOWHERE"}, "UNKNOWN_ENVIRONMENT"),
        ({"rule_id": "F99"}, "UNKNOWN_RULE"),
    ],
)
async def test_rejected_events_never_reach_a_workflow(
    db_client: AsyncClient,
    seeded_catalog: None,
    starter: RecordingStarter,
    change: dict[str, str],
    code: str,
) -> None:
    headers = await auth_headers(db_client)
    payload = generate_f01_event().model_dump(mode="json") | change

    resp = await db_client.post("/api/v1/incidents/events", json=payload, headers=headers)

    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == code
    assert starter.calls == []


async def test_a_detection_in_any_registered_environment_is_accepted(
    db_client: AsyncClient, seeded_catalog: None, starter: RecordingStarter
) -> None:
    headers = await auth_headers(db_client)
    payload = generate_f01_event(environment="STALLION_PROD").model_dump(mode="json")

    resp = await db_client.post("/api/v1/incidents/events", json=payload, headers=headers)

    assert resp.status_code == 202
    assert starter.calls[0][2].environment == "STALLION_PROD"


async def test_core_down_answers_503(
    db_client: AsyncClient, seeded_catalog: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(incident_service, "start_incident_workflow", RecordingStarter(fail=True))
    headers = await auth_headers(db_client)

    resp = await db_client.post(
        "/api/v1/incidents/events",
        json=generate_f01_event().model_dump(mode="json"),
        headers=headers,
    )

    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "CORE_UNAVAILABLE"


async def test_product_registry_lists_ritesync(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client)

    resp = await db_client.get("/api/v1/products", headers=headers)
    assert resp.status_code == 200
    products = resp.json()["data"]
    assert [p["key"] for p in products] == ["RITESYNC"]
    environments = products[0]["environments"]
    assert [e["key"] for e in environments] == ["STALLION_PROD", "SUMMIT_PROD", "LOCAL_STACK"]
    assert all(e["mode"] == "shadow" for e in environments)
    assert set(environments[0]) == {"key", "display_order", "mode"}
