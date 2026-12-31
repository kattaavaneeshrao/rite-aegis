from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.main import create_app
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.services import step_log
from aegis_sdlc.services.sub_ledger import consolidate
from tests.support import CLIENT_ID, RecordingDispatcher, auth_headers, to_bytes, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@pytest.fixture
async def app(settings: Settings, seeded: str) -> AsyncIterator[FastAPI]:
    application = create_app(settings, RecordingDispatcher())
    yield application
    await application.state.engine.dispose()


@pytest.fixture
async def http(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def _incident(http: httpx.AsyncClient, signer: LocalKeySigner) -> tuple[str, uuid.UUID]:
    body = to_bytes(valid_request())
    response = await http.post(
        "/v1/work-items", content=body, headers=auth_headers(signer, body, idempotency_key="k1")
    )
    created = response.json()["data"]
    return created["incident_id"], uuid.UUID(created["id"])


async def _step(db_session: AsyncSession, work_item_id: uuid.UUID, n: int) -> None:
    await step_log.append(
        db_session,
        work_item_id=work_item_id,
        stage="coder",
        round=0,
        kind=StepKind.DECISION,
        input={"n": n},
        rationale="r",
        decision=f"d{n}",
        output={},
    )


async def test_append_fills_the_incident_key(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    key, item_id = await _incident(http, aegis_signer)
    await _step(db_session, item_id, 1)
    await db_session.commit()

    query = sa.text("SELECT incident_key FROM step_log WHERE work_item_id = :i").bindparams(i=item_id)
    keys = (await db_session.scalars(query)).all()
    assert keys
    assert set(keys) == {key}


async def test_audit_ledger_is_paged_and_scoped(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    key, item_id = await _incident(http, aegis_signer)
    for n in range(3):
        await _step(db_session, item_id, n)
    await db_session.commit()

    first = (
        await http.get(f"/v1/incidents/{key}/audit-ledger?limit=2", headers=auth_headers(aegis_signer, b""))
    ).json()["data"]
    assert len(first["entries"]) == 2
    assert first["next_cursor"] is not None
    url = f"/v1/incidents/{key}/audit-ledger?cursor={first['next_cursor']}&limit=500"
    rest = (await http.get(url, headers=auth_headers(aegis_signer, b""))).json()["data"]
    assert rest["next_cursor"] is None
    ids = [e["id"] for e in first["entries"] + rest["entries"]]
    assert ids == sorted(ids)
    empty = (
        await http.get("/v1/incidents/nope/audit-ledger", headers=auth_headers(aegis_signer, b""))
    ).json()["data"]
    assert empty == {"entries": [], "next_cursor": None}


async def test_sub_ledger_and_closure(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession
) -> None:
    key, item_id = await _incident(http, aegis_signer)
    missing = await http.get(f"/v1/incidents/{key}/sub-ledger", headers=auth_headers(aegis_signer, b""))
    assert missing.json()["error"]["code"] == "incident_not_found"

    await _step(db_session, item_id, 1)
    await consolidate(db_session, CLIENT_ID, key)
    await db_session.commit()
    sub = (await http.get(f"/v1/incidents/{key}/sub-ledger", headers=auth_headers(aegis_signer, b""))).json()[
        "data"
    ]
    assert sub["status"] == "open"
    assert sub["data"]["attempts"][0]["work_item_id"] == str(item_id)

    payload: dict[str, JsonValue] = {"status": "closed", "by": "ops", "note": "verified"}
    body = to_bytes(payload)
    closed = await http.post(
        f"/v1/incidents/{key}/closure", content=body, headers=auth_headers(aegis_signer, body)
    )
    assert closed.status_code == 200
    assert closed.json()["data"]["status"] == "closed"
    assert closed.json()["data"]["data"]["closure"]["by"] == "ops"

    await consolidate(db_session, CLIENT_ID, key)
    await db_session.commit()
    again = (
        await http.get(f"/v1/incidents/{key}/sub-ledger", headers=auth_headers(aegis_signer, b""))
    ).json()["data"]
    assert again["status"] == "closed"
    audit_url = f"/v1/incidents/{key}/audit-ledger?limit=500"
    audit = (await http.get(audit_url, headers=auth_headers(aegis_signer, b""))).json()["data"]["entries"]
    assert audit[-1]["decision"] == "incident_closure"

    bad = to_bytes({"status": "bogus", "by": "ops"})
    refused = await http.post(
        f"/v1/incidents/{key}/closure", content=bad, headers=auth_headers(aegis_signer, bad)
    )
    assert refused.status_code == 422
    ok_body = to_bytes({"status": "closed", "by": "ops"})
    gone = await http.post(
        "/v1/incidents/zzz/closure", content=ok_body, headers=auth_headers(aegis_signer, ok_body)
    )
    assert gone.status_code == 404


async def test_two_clients_with_one_incident_key_keep_separate_sub_ledgers(
    http: httpx.AsyncClient, aegis_signer: LocalKeySigner, db_session: AsyncSession, aegis_jwks_url: str
) -> None:
    key, item_id = await _incident(http, aegis_signer)
    await clients_repo.add(
        db_session,
        client_id="other",
        name="Other",
        webhook_url="https://other.test/h",
        jwks_url=aegis_jwks_url,
    )
    await clients_repo.add_repository(
        db_session, client_id="other", owner="acme", name="shop", default_base_branch="main"
    )
    await db_session.commit()
    body = to_bytes(valid_request(approval_id="APPR-9", acceptance_check="the other client's own problem"))
    created = await http.post(
        "/v1/work-items",
        content=body,
        headers=auth_headers(aegis_signer, body, iss="other", idempotency_key="k1"),
    )
    assert created.json()["data"]["incident_id"] == key
    other_item = uuid.UUID(created.json()["data"]["id"])

    await _step(db_session, item_id, 1)
    await _step(db_session, other_item, 1)
    await consolidate(db_session, CLIENT_ID, key)
    await consolidate(db_session, "other", key)
    await db_session.commit()

    mine = (await http.get(f"/v1/incidents/{key}/sub-ledger", headers=auth_headers(aegis_signer, b""))).json()
    theirs = (
        await http.get(
            f"/v1/incidents/{key}/sub-ledger", headers=auth_headers(aegis_signer, b"", iss="other")
        )
    ).json()
    assert [a["work_item_id"] for a in mine["data"]["data"]["attempts"]] == [str(item_id)]
    assert [a["work_item_id"] for a in theirs["data"]["data"]["attempts"]] == [str(other_item)]
    assert theirs["data"]["data"]["problem"] == "the other client's own problem"

    # a closure by one client changes neither the other's record nor its audit ledger
    closure = to_bytes({"status": "closed", "by": "ops", "note": "done"})
    closed = await http.post(
        f"/v1/incidents/{key}/closure", content=closure, headers=auth_headers(aegis_signer, closure)
    )
    assert closed.status_code == 200
    after = (
        await http.get(
            f"/v1/incidents/{key}/sub-ledger", headers=auth_headers(aegis_signer, b"", iss="other")
        )
    ).json()
    assert after["data"]["status"] == "open"
    ledger = (
        await http.get(
            f"/v1/incidents/{key}/audit-ledger", headers=auth_headers(aegis_signer, b"", iss="other")
        )
    ).json()["data"]["entries"]
    assert "incident_closure" not in [e["decision"] for e in ledger]
    assert {e["work_item_id"] for e in ledger} == {str(other_item)}
