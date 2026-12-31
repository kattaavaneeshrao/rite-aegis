"""The System Map API (story M-02): Test connection per type, and an Admin building a map:
draft, components, secrets, tests, save. Secrets never come back."""

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.maps import get_secret_box, get_tester
from app.integrations.secrets import SecretBox
from app.integrations.testers import ConnectionTester
from app.main import app
from app.models.audit import AuditBlock
from app.models.system_map import MapSecret
from tests.helpers import auth_headers

TOKEN = "glsa_loki_reader_token_7c2e"
LOKI = {
    "url": "https://loki.example.com:3100",
    "selector": '{job="rite-sync"}',
    "auth": "Bearer token",
}
BASE = "/api/v1/maps/RITESYNC/LOCAL_STACK"


# The fake Loki's one stream, and its newest line's age.
STREAM = {"job": "rite-sync", "env": "dev", "host": "app-1", "filename": "/logs/rite-sync.log"}
LINE_AGE_S = 120


def fake_loki(request: httpx.Request) -> httpx.Response:
    """A Loki that only serves /loki/api/* with a token; no /ready, as behind a gateway."""
    if request.headers.get("authorization") != f"Bearer {TOKEN}":
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="loki"'})
    path, params = request.url.path, request.url.params
    if path == "/loki/api/v1/labels":
        return httpx.Response(
            200, json={"status": "success", "data": [*sorted(STREAM), "__stream_shard__"]}
        )
    if path == "/loki/api/v1/label/job/values":
        return httpx.Response(
            200, json={"status": "success", "data": ["bidrite-service", "rite-sync"]}
        )
    if path == "/loki/api/v1/query_range":
        query = params.get("query", "")
        if "{" not in query:
            return httpx.Response(400, text="parse error at line 1, col 1: syntax error")
        if query.startswith("count_over_time"):
            matrix = {"resultType": "matrix", "result": []}
            return httpx.Response(200, json={"status": "success", "data": matrix})
        if query != '{job="rite-sync"}':
            return httpx.Response(
                200, json={"status": "success", "data": {"resultType": "streams", "result": []}}
            )
        assert (params["limit"], params["direction"]) == ("1", "backward")
        newest = str(int(params["end"]) - LINE_AGE_S * 1_000_000_000)
        result = [{"stream": STREAM, "values": [[newest, "the line itself is never shown"]]}]
        return httpx.Response(
            200, json={"status": "success", "data": {"resultType": "streams", "result": result}}
        )
    return httpx.Response(404)


def make_tester(handler: Any = fake_loki, banner: bytes = b"") -> ConnectionTester:
    async def tcp(host: str, port: int) -> bytes:
        return banner

    return ConnectionTester(
        transport=httpx.MockTransport(handler), tcp=tcp, resolve=lambda host: None
    )


# --- Test connection, no database ---


async def test_loki_is_tested_by_logging_in_and_reading_the_newest_line() -> None:
    seen: list[str] = []

    def loki(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return fake_loki(request)

    ok = await make_tester(loki).test("loki", LOKI, {"token": TOKEN})
    assert ok.ok
    assert ok.detail == (
        'Logged in · the newest matching line is 2 min old · {job="rite-sync", env="dev", '
        'host="app-1", filename="/logs/rite-sync.log"}'
    )
    assert "never shown" not in ok.detail  # labels only, never the line itself
    assert seen == ["/loki/api/v1/labels", "/loki/api/v1/query_range"]  # no /ready


async def test_wrong_credentials_fail_on_lokis_401() -> None:
    refused = await make_tester().test("loki", LOKI, {"token": "wrong"})
    assert (refused.ok, refused.detail) == (
        False,
        "Loki refused the credentials (HTTP 401): check the token and the tenant",
    )
    basic = {**LOKI, "auth": "Basic", "username": "aegis"}
    refused = await make_tester().test("loki", basic, {"password": "wrong"})
    assert refused.detail.endswith("check the username and password and the tenant")

    def forbidden(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="tenant not allowed")

    refused = await make_tester(forbidden).test("loki", LOKI, {"token": TOKEN})
    assert refused.detail.startswith("Loki refused the credentials (HTTP 403)")


async def test_a_loki_that_needs_a_login_says_which_when_none_was_given() -> None:
    no_login = {k: v for k, v in LOKI.items() if k != "auth"}
    result = await make_tester().test("loki", no_login, {})
    assert (result.ok, result.detail) == (
        False,
        "This Loki needs a login (HTTP 401): choose Basic (username and password) and fill it in",
    )


async def test_a_selector_that_matches_nothing_fails_and_shows_what_loki_knows() -> None:
    """Loki answers a typo with the same empty 200 as a quiet app; 24 hours tells them apart."""
    typo = await make_tester().test(
        "loki", {**LOKI, "selector": '{job="rite-sinc"}'}, {"token": TOKEN}
    )
    assert (typo.ok, typo.detail) == (
        False,
        "The selector matched no logs in the last 24 hours. "
        "Values Loki knows for job: bidrite-service, rite-sync",
    )
    label = await make_tester().test(
        "loki", {**LOKI, "selector": '{jobb="rite-sync"}'}, {"token": TOKEN}
    )
    assert not label.ok
    assert label.detail.endswith("Loki has no label 'jobb'; it knows: env, filename, host, job")


async def test_a_bad_selector_and_a_metric_query_fail() -> None:
    bad = await make_tester().test("loki", {**LOKI, "selector": "rite-sync"}, {"token": TOKEN})
    assert not bad.ok and bad.detail.startswith("Loki refused the selector: parse error")

    metric = {**LOKI, "selector": 'count_over_time({job="rite-sync"}[5m])'}
    result = await make_tester().test("loki", metric, {"token": TOKEN})
    assert not result.ok and result.detail.startswith("The selector is a metric query")


async def test_an_address_that_isnt_lokis_api_fails_plainly() -> None:
    """A gateway's login redirect, a 404, or a web page answering 200 are not Loki."""

    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://loki.example.com:3100/login"})

    def page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<html>Grafana</html>", headers={"content-type": "text/html"}
        )

    def missing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="404 page not found")

    sent = await make_tester(redirect).test("loki", LOKI, {"token": TOKEN})
    assert not sent.ok and sent.detail.startswith(
        "The address sent Aegis to https://loki.example.com:3100/login "
        "instead of answering (HTTP 302)"
    )
    html = await make_tester(page).test("loki", LOKI, {"token": TOKEN})
    assert (html.ok, html.detail) == (
        False,
        "The address answered, but not like Loki's API: is it a login page or another app?",
    )
    gone = await make_tester(missing).test("loki", LOKI, {"token": TOKEN})
    assert not gone.ok and gone.detail.startswith("Loki's API isn't at this address (HTTP 404)")


async def test_a_model_is_asked_a_fixed_question_with_no_data() -> None:
    seen: list[dict[str, Any]] = []

    def provider(request: httpx.Request) -> httpx.Response:
        seen.append({"auth": request.headers.get("authorization"), "body": request.read().decode()})
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    values = {
        "kind": "OpenAI-compatible",
        "url": "https://llm.example.com/v1",
        "model": "qwen3-32b",
    }
    result = await make_tester(provider).test("llm", values, {"api_key": "sk-test-1234"})
    assert (result.ok, result.detail) == (True, "qwen3-32b answered")
    assert seen[0]["auth"] == "Bearer sk-test-1234"
    assert "Reply with the word OK." in seen[0]["body"]


async def test_a_refusal_carries_the_providers_own_message_without_the_key() -> None:
    def provider(request: httpx.Request) -> httpx.Response:
        error = {"message": "The model `llama-x` does not exist or you do not have access to it."}
        if request.headers["authorization"] == "Bearer gsk-wrong":
            error = {"message": "Invalid API Key gsk-wrong"}
            return httpx.Response(401, json={"error": error})
        return httpx.Response(404, json={"error": error})

    values = {
        "kind": "OpenAI-compatible",
        "url": "https://api.groq.com/openai/v1",
        "model": "llama-x",
    }
    missing = await make_tester(provider).test("llm", values, {"api_key": "gsk-right"})
    assert missing.detail == (
        "No model 'llama-x' at this address (HTTP 404): The model `llama-x` does not exist "
        "or you do not have access to it."
    )
    refused = await make_tester(provider).test("llm", values, {"api_key": "gsk-wrong"})
    assert refused.detail == "The provider refused the API key (HTTP 401): Invalid API Key …"


async def test_an_address_that_isnt_a_url_fails_the_test_rather_than_the_server() -> None:
    pasted = {**LOKI, "url": 'https://loki.example.com:3100 Stream selector: {job="x"}'}
    result = await make_tester().test("loki", pasted, {"token": TOKEN})
    assert not result.ok and "only the address goes here" in result.detail


async def test_a_test_refuses_what_saving_refuses() -> None:
    # Plain http to a host no one allowed: never called.
    called: list[str] = []

    def loki(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200, text="ready")

    plain = {**LOKI, "url": "http://132.145.153.37:3100"}
    result = await make_tester(loki).test("loki", plain, {"token": TOKEN})
    assert not result.ok and "unless an Admin allows plain http to 132.145.153.37" in result.detail
    assert called == []


async def test_anthropic_is_asked_on_its_own_api() -> None:
    seen: list[httpx.Request] = []

    def provider(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})

    values = {
        "kind": "Anthropic",
        "url": "https://api.anthropic.com/v1",
        "model": "claude-haiku-5-5",
    }
    result = await make_tester(provider).test("llm", values, {"api_key": "sk-ant-1234"})
    assert (result.ok, result.detail) == (True, "claude-haiku-5-5 answered")
    [request] = seen
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-ant-1234"
    assert json.loads(request.content)["max_tokens"] == 16


async def test_an_address_that_resolves_somewhere_refused_is_not_called() -> None:
    called: list[str] = []

    def never(request: httpx.Request) -> httpx.Response:
        called.append(str(request.url))
        return httpx.Response(200)

    refusing = ConnectionTester(
        transport=httpx.MockTransport(never),
        resolve=lambda host: (
            f"{host} resolves to 169.254.169.254: Aegis doesn't connect to that kind of address"
        ),
    )
    result = await refusing.test("loki", LOKI, {"token": TOKEN})
    assert not result.ok and "169.254.169.254" in result.detail
    assert called == []


async def test_types_without_a_client_are_tested_by_reaching_their_port() -> None:
    db = await make_tester().test("database", {"engine": "Oracle", "host": "ctl.example.com"}, {})
    assert db.ok and "ctl.example.com:1521 is reachable" in db.detail
    assert "credentials are checked when Aegis first uses them" in db.detail

    not_ssh = await make_tester(banner=b"HTTP/1.1 400").test(
        "sftp", {"host": "files.example.com"}, {}
    )
    assert not not_ssh.ok and "not as expected" in not_ssh.detail

    nothing = await make_tester().test("app", {"components": ["x"]}, {})
    assert not nothing.ok


# --- An Admin building a map, against PostgreSQL ---


@pytest.fixture
def box() -> Iterator[SecretBox]:
    sealed = SecretBox(Fernet.generate_key())
    app.dependency_overrides[get_secret_box] = lambda: sealed
    app.dependency_overrides[get_tester] = lambda: make_tester()
    try:
        yield sealed
    finally:
        app.dependency_overrides.pop(get_secret_box, None)
        app.dependency_overrides.pop(get_tester, None)


def with_loki(draft: dict[str, Any], values: dict[str, Any] | None = None) -> dict[str, Any]:
    components = [c for c in draft["components"] if c["id"] != "c-loki"]
    components = [{k: c[k] for k in ("id", "type", "name", "x", "y", "values")} for c in components]
    components.append(
        {
            "id": "c-loki",
            "type": "loki",
            "name": "Loki (local)",
            "x": 900,
            "y": 120,
            "values": values or dict(LOKI),
        }
    )
    return {
        "revision": draft["revision"],
        "document": {
            "components": components,
            "links": [{"id": "l-logs", "a": "aegis", "b": "c-loki", "label": "Reads the logs"}],
        },
    }


async def test_an_admin_builds_tests_and_saves_a_map_and_secrets_never_come_back(
    db_client: AsyncClient, box: SecretBox, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")

    empty = (await db_client.get(BASE, headers=admin)).json()["data"]
    assert (empty["version"], [c["type"] for c in empty["components"]]) == (None, ["aegis"])

    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    draft = (await db_client.put(f"{BASE}/draft", json=with_loki(draft), headers=admin)).json()[
        "data"
    ]
    assert "Loki (local): fill in Bearer token" in draft["blockers"]

    resp = await db_client.put(
        f"{BASE}/draft/components/c-loki/secrets/token", json={"value": TOKEN}, headers=admin
    )
    draft = resp.json()["data"]
    assert TOKEN not in resp.text
    loki = next(c for c in draft["components"] if c["id"] == "c-loki")
    assert loki["secrets"]["token"] == {"set": True, "hint": "7c2e", "pending": True}
    assert draft["blockers"] == ["Loki (local): test the connection"]

    refused = await db_client.post(
        f"{BASE}/draft:save", json={"reason": "First map"}, headers=admin
    )
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "MAP_NOT_READY")

    tested = await db_client.post(f"{BASE}/draft/components/c-loki:test", headers=admin)
    assert tested.json()["data"]["test"]["ok"] is True
    assert tested.json()["data"]["draft"]["blockers"] == []

    saved = await db_client.post(f"{BASE}/draft:save", json={"reason": "First map"}, headers=admin)
    data = saved.json()["data"]
    assert (data["version"], data["draft"]) == (1, None)
    assert TOKEN not in saved.text
    assert {r["need"]: r["given_by"] for r in data["readiness"]}["log"] == ["Loki (local)"]
    # Saved, tested, but nothing reads it yet: not monitored, never "connected" (M-03).
    status = {c["id"]: (c["status"], c["reasons"]) for c in data["components"]}
    assert status["c-loki"] == ("not_monitored", ["The signals service isn't reading it yet"])
    # A link is as bad as the worse end Aegis sees: with Loki unseen, it takes Aegis's own status
    # (its agents' heartbeats, which here may be stale), never "connected" on Loki's account.
    [link] = data["links"]
    assert link["status"] == status["aegis"][0]

    async with session_factory() as session:
        [secret] = (await session.execute(select(MapSecret))).scalars().all()
        assert TOKEN not in secret.sealed and box.open(secret.sealed) == TOKEN
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "SYSTEM_MAP_SAVED")
            )
        ).scalar_one()
        assert TOKEN not in str(block.payload)
        assert "Loki (local): added" in block.payload["changes"]


async def test_editing_a_tested_component_needs_a_new_test(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    draft = (await db_client.put(f"{BASE}/draft", json=with_loki(draft), headers=admin)).json()[
        "data"
    ]
    await db_client.put(
        f"{BASE}/draft/components/c-loki/secrets/token", json={"value": TOKEN}, headers=admin
    )
    draft = (await db_client.post(f"{BASE}/draft/components/c-loki:test", headers=admin)).json()[
        "data"
    ]["draft"]
    assert draft["blockers"] == []

    edited = with_loki(draft, {**LOKI, "selector": '{job="rite-sync-2"}'})
    draft = (await db_client.put(f"{BASE}/draft", json=edited, headers=admin)).json()["data"]
    loki = next(c for c in draft["components"] if c["id"] == "c-loki")
    assert loki["test"]["counts"] is False
    assert draft["blockers"] == ["Loki (local): test the connection"]


async def test_two_admins_editing_at_once_cant_overwrite_each_other(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    await db_client.put(f"{BASE}/draft", json=with_loki(draft), headers=admin)
    stale = await db_client.put(
        f"{BASE}/draft", json=with_loki(draft), headers=admin
    )  # old revision
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "DRAFT_CHANGED")


async def test_a_broken_map_is_refused_with_its_problems(
    db_client: AsyncClient, box: SecretBox
) -> None:
    admin = await auth_headers(db_client, "Admin")
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    body = with_loki(draft)
    body["document"]["components"][-1]["type"] = "radar"
    resp = await db_client.put(f"{BASE}/draft", json=body, headers=admin)
    assert (resp.status_code, resp.json()["error"]["code"]) == (422, "MAP_INVALID")
    assert any("unknown component type" in p for p in resp.json()["error"]["details"]["problems"])


async def test_only_admins_edit_the_map_and_everyone_reads_it(
    db_client: AsyncClient, box: SecretBox
) -> None:
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.post(f"{BASE}/draft", json={}, headers=operator)).status_code == 403
    assert (await db_client.get(BASE, headers=operator)).status_code == 200
    types = (await db_client.get("/api/v1/maps/types", headers=operator)).json()["data"]
    assert "loki" in {t["key"] for t in types["types"]}


async def test_a_saved_secret_is_not_sent_to_a_new_address(
    db_client: AsyncClient, box: SecretBox
) -> None:
    """Moving a saved box's address in a draft must not make Test (or Save) send the saved token
    there: the secret has to be entered again for the new address."""
    admin = await auth_headers(db_client, "Admin")
    seen: list[httpx.Request] = []

    def spy(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return fake_loki(request)

    app.dependency_overrides[get_tester] = lambda: make_tester(spy)
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    draft = (await db_client.put(f"{BASE}/draft", json=with_loki(draft), headers=admin)).json()[
        "data"
    ]
    await db_client.put(
        f"{BASE}/draft/components/c-loki/secrets/token", json={"value": TOKEN}, headers=admin
    )
    await db_client.post(f"{BASE}/draft/components/c-loki:test", headers=admin)
    saved = await db_client.post(f"{BASE}/draft:save", json={"reason": "First"}, headers=admin)
    assert saved.status_code == 200
    seen.clear()

    # A draft that moves Loki to another host: the saved token is not offered to it.
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    moved = with_loki(draft, {**LOKI, "url": "https://attacker.example"})
    draft = (await db_client.put(f"{BASE}/draft", json=moved, headers=admin)).json()["data"]
    loki = next(c for c in draft["components"] if c["id"] == "c-loki")
    assert loki["secrets"]["token"]["set"] is False
    refused = await db_client.post(f"{BASE}/draft/components/c-loki:test", headers=admin)
    assert (refused.status_code, refused.json()["error"]["code"]) == (422, "SECRET_NEEDS_REENTRY")
    assert seen == []

    # Entering it again for the new address works, and only then is it sent there.
    await db_client.put(
        f"{BASE}/draft/components/c-loki/secrets/token", json={"value": TOKEN}, headers=admin
    )
    ok = await db_client.post(f"{BASE}/draft/components/c-loki:test", headers=admin)
    assert ok.status_code == 200
    assert {r.url.host for r in seen} == {"attacker.example"}

    # A change that keeps the origin (another path, same host and port) keeps the saved secret.
    await db_client.delete(f"{BASE}/draft", headers=admin)
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    same = with_loki(draft, {**LOKI, "url": "https://LOKI.example.com:3100/"})
    draft = (await db_client.put(f"{BASE}/draft", json=same, headers=admin)).json()["data"]
    loki = next(c for c in draft["components"] if c["id"] == "c-loki")
    assert loki["secrets"]["token"]["set"] is True


async def test_test_connection_needs_a_recent_sign_in(
    db_client: AsyncClient, box: SecretBox
) -> None:
    from datetime import UTC, datetime, timedelta

    admin = await auth_headers(db_client, "Admin")
    draft = (await db_client.post(f"{BASE}/draft", json={}, headers=admin)).json()["data"]
    await db_client.put(f"{BASE}/draft", json=with_loki(draft), headers=admin)
    old = await auth_headers(
        db_client, "Admin", email="old@aegis.test", auth_time=datetime.now(UTC) - timedelta(days=1)
    )
    resp = await db_client.post(f"{BASE}/draft/components/c-loki:test", headers=old)
    assert (resp.status_code, resp.json()["error"]["code"]) == (401, "STEP_UP_REQUIRED")
