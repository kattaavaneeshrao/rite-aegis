"""Where approved actions are sent: each environment's Action endpoint on its saved System Map
(story M-06), with its own authentication on top of Aegis's signed token; and Aegis's own
knowledge base shown on the map by its health."""

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.executor.endpoints import MapEndpoints, endpoint_from_component
from app.executor.product_client import ProductClient
from app.integrations.document import DocumentError, MapDocument, check_document
from app.integrations.secrets import SecretBox
from app.integrations.status import ProbeSeen, component_statuses
from app.integrations.testers import ConnectionTester
from app.models.product import Environment, Product
from app.models.system_map import MapSecret, MapVersion
from app.services.kb_health import KbHealthCheck

API_KEY = {"url": "https://ritesync.example.com/", "auth": "Signed token + API key"}


def actions(**values: Any) -> dict[str, Any]:
    return {"id": "c-act", "type": "actions", "name": "Actions", "x": 1, "y": 1, "values": values}


def test_the_endpoints_own_authentication_comes_from_the_map() -> None:
    plain = endpoint_from_component(
        {"url": "https://x.example.com/", "auth": "Signed token only"}, {}
    )
    assert (plain.url, plain.timeout_seconds, dict(plain.headers)) == (
        "https://x.example.com",
        20.0,
        {},
    )

    keyed = endpoint_from_component(
        {**API_KEY, "api_key_header": "X-Gateway-Key", "timeout_seconds": 5}, {"api_key": "k-123"}
    )
    assert (dict(keyed.headers), keyed.timeout_seconds) == ({"X-Gateway-Key": "k-123"}, 5.0)
    assert "k-123" not in repr(keyed)

    mtls = endpoint_from_component(
        {"url": "https://x.example.com", "auth": "Mutual TLS"}, {"client_cert": "-----BEGIN..."}
    )
    assert mtls.client_cert_pem == "-----BEGIN..." and "BEGIN" not in repr(mtls)


async def test_the_api_key_rides_along_and_never_replaces_the_signed_token() -> None:
    seen: list[httpx.Request] = []

    def product(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client = ProductClient(
        "https://ritesync.example.com",
        timeout_seconds=2,
        transport=httpx.MockTransport(product),
        headers={"X-API-Key": "k-123", "Authorization": "Bearer not-the-token"},
    )
    assert await client.check_precondition("A01", {"table": "T"}, "signed.jwt") == (True, None)
    assert seen[0].headers["x-api-key"] == "k-123"
    assert seen[0].headers["authorization"] == "Bearer signed.jwt"


def test_the_api_key_header_cant_be_authorization() -> None:
    aegis = {"id": "aegis", "type": "aegis", "name": "Aegis", "x": 1, "y": 1, "values": {}}
    body = {"components": [aegis, actions(**API_KEY, api_key_header="Authorization")], "links": []}
    with pytest.raises(DocumentError) as refused:
        check_document(MapDocument.model_validate(body))
    assert "Actions: the API key can't go in Authorization" in refused.value.problems


async def test_test_connection_sends_the_endpoints_api_key() -> None:
    def endpoint(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200 if request.headers.get("x-api-key") == "k-123" else 401)

    tester = ConnectionTester(transport=httpx.MockTransport(endpoint), resolve=lambda host: None)
    ok = await tester.test(
        "actions", {**API_KEY, "api_key_header": "X-API-Key"}, {"api_key": "k-123"}
    )
    assert ok.ok
    refused = await tester.test(
        "actions", {**API_KEY, "api_key_header": "X-API-Key"}, {"api_key": "x"}
    )
    assert (refused.ok, refused.detail) == (
        False,
        "The endpoint refused Aegis's credentials (HTTP 401)",
    )


# --- The knowledge base on the map ---


def test_the_knowledge_base_box_shows_its_health() -> None:
    kb = {"id": "c-kb", "type": "kb", "name": "Knowledge base", "x": 1, "y": 1, "values": {}}
    common: dict[str, Any] = {
        "incidents": [],
        "logged": set(),
        "silent": set(),
        "agents": {},
        "source": None,
        "tests": {},
    }
    body = {"components": [kb], "links": []}
    down = component_statuses(body, **common, kb=ProbeSeen(False, "Not reachable (ConnectError)"))
    assert (down["c-kb"].status, down["c-kb"].reasons) == ("down", ["Not reachable (ConnectError)"])
    assert (
        component_statuses(body, **common, kb=ProbeSeen(True, "ok"))["c-kb"].status == "connected"
    )


async def test_the_health_check_is_asked_at_most_every_30_seconds() -> None:
    asked: list[str] = []
    now = [0.0]

    def kb(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    check = KbHealthCheck(transport=httpx.MockTransport(kb), clock=lambda: now[0])
    assert (await check()).ok
    now[0] = 10.0
    await check()
    now[0] = 31.0
    await check()
    assert asked == ["/healthz", "/healthz"]


# --- From the saved map (PostgreSQL, in CI) ---


async def test_the_executor_reads_the_endpoint_from_the_saved_map(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = SecretBox(Fernet.generate_key())
    lookup = MapEndpoints(session_factory, lambda: box)
    assert await lookup("RITESYNC", "LOCAL_STACK") is None  # no map yet: no actions run

    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        values = {**API_KEY, "api_key_header": "X-API-Key", "timeout_seconds": 7}
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body=json.loads(json.dumps({"components": [actions(**values)], "links": []})),
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Send fixes to RiteSync",
            )
        )
        session.add(
            MapSecret(
                environment_id=env.id,
                component_id="c-act",
                field="api_key",
                sealed=box.seal("k-123"),
                hint="",
                set_by="admin@rite.digital",
                set_at=datetime.now(UTC),
            )
        )
        await session.commit()

    endpoint = await lookup("RITESYNC", "LOCAL_STACK")
    assert endpoint is not None
    assert (endpoint.url, endpoint.timeout_seconds, dict(endpoint.headers)) == (
        "https://ritesync.example.com",
        7.0,
        {"X-API-Key": "k-123"},
    )
