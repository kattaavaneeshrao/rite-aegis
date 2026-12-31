"""The app tool: what it may reach, what it sends and what comes back, over httpx.MockTransport (no network)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import httpx
import pytest

from aegis_sdlc.ai.tools import ToolResult
from aegis_sdlc.integrations import app_http
from aegis_sdlc.integrations.app_http import (
    BODY_LIMIT_BYTES,
    AppProfile,
    AppRequestRefused,
    AppResponse,
    app_request,
    app_request_tool,
)

APP_URL = "https://app.example.test"
FAKE_TOKEN = "ghp_" + "abcdefghijklmnopqrstuvwxyzABCDEFGHIJ"

Responder = Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"ok")


class FakeApp:
    """The app under test: it records every request that reaches it and answers with `respond`."""

    def __init__(self, respond: Responder) -> None:
        self.requests: list[httpx.Request] = []
        self._respond = respond
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self._respond(request)
        if isinstance(answer, httpx.Response):
            return answer
        return await answer


@asynccontextmanager
async def mock_app(respond: Responder = _ok) -> AsyncIterator[FakeApp]:
    app = FakeApp(respond)
    try:
        yield app
    finally:
        await app.client.aclose()


def profile(*, url: str = APP_URL, write_allowed: bool = False, auth_env: str | None = None) -> AppProfile:
    return AppProfile(url=url, version_url=None, write_allowed=write_allowed, auth_env=auth_env)


class _Chunks(httpx.AsyncByteStream):
    """A body that arrives in the given pieces, so the cap is tested across chunk boundaries."""

    def __init__(self, pieces: list[bytes]) -> None:
        self._pieces = pieces

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self._pieces:
            yield piece


async def test_a_get_reaches_the_profile_host_below_its_base_path() -> None:
    async with mock_app() as app:
        result = await app_request(profile(url=f"{APP_URL}/shop/"), app.client, "get", "/cart?item=1")
    [sent] = app.requests
    assert sent.method == "GET"
    assert str(sent.url) == f"{APP_URL}/shop/cart?item=1"
    assert result == AppResponse(
        status=200, content_type="text/plain", location=None, body="ok", truncated=False
    )


async def test_head_is_allowed_on_a_read_only_app() -> None:
    async with mock_app() as app:
        result = await app_request(profile(), app.client, "head", "/status")
    assert [sent.method for sent in app.requests] == ["HEAD"]
    assert result.status == 200


@pytest.mark.parametrize(
    "path",
    [
        "",
        "cart",
        "https://evil.example.test/x",
        "//evil.example.test/x",
        "/x://evil.example.test",
        "/a/../secret",
        "/a/..",
        "/a\\b",
        "/users/@evil.example.test",
        "/x%2e%2e/secret",
        "/x%5cy",
        "/x%40evil",
        "/x\r\nHost: evil.example.test",
        "/x\x00",
    ],
)
async def test_a_path_that_could_leave_the_app_is_refused_before_any_request(path: str) -> None:
    async with mock_app() as app:
        with pytest.raises(AppRequestRefused):
            await app_request(profile(), app.client, "GET", path)
    assert app.requests == []


async def test_an_app_url_that_is_not_http_is_refused() -> None:
    async with mock_app() as app:
        with pytest.raises(AppRequestRefused):
            await app_request(profile(url="ftp://app.example.test"), app.client, "GET", "/")
    assert app.requests == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_writes_are_refused_unless_the_app_allows_them(method: str) -> None:
    async with mock_app() as app:
        with pytest.raises(AppRequestRefused, match="read-only"):
            await app_request(profile(), app.client, method, "/items", body="{}")
        await app_request(profile(write_allowed=True), app.client, method.lower(), "/items", body="{}")
    assert [sent.method for sent in app.requests] == [method]


@pytest.mark.parametrize("method", ["OPTIONS", "TRACE", "CONNECT", "PROPFIND"])
async def test_other_methods_are_refused_even_when_writes_are_allowed(method: str) -> None:
    async with mock_app() as app:
        with pytest.raises(AppRequestRefused):
            await app_request(profile(write_allowed=True), app.client, method, "/x")
    assert app.requests == []


async def test_redirects_are_returned_and_not_followed() -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.example.test/steal"})

    async with mock_app(redirect) as app:
        result = await app_request(profile(), app.client, "GET", "/old")
    assert len(app.requests) == 1
    assert result.status == 302
    assert result.location == "https://evil.example.test/steal"


@pytest.mark.parametrize(
    ("pieces", "length", "truncated"),
    [
        ([b"a" * 70_000], BODY_LIMIT_BYTES, True),
        ([b"a" * 40_000, b"a" * 40_000], BODY_LIMIT_BYTES, True),
        ([b"a" * 30_000, b"a" * 35_536], BODY_LIMIT_BYTES, False),
        ([b"a" * 30_000, b"a" * 35_537], BODY_LIMIT_BYTES, True),
        ([b"tiny"], 4, False),
    ],
)
async def test_the_body_is_read_up_to_the_cap_and_flagged_when_cut(
    pieces: list[bytes], length: int, truncated: bool
) -> None:
    def streamed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_Chunks(pieces))

    async with mock_app(streamed) as app:
        result = await app_request(profile(), app.client, "GET", "/big")
    assert len(result.body.encode()) == length
    assert result.truncated is truncated


async def test_the_callers_authorization_cookie_and_host_are_dropped() -> None:
    async with mock_app() as app:
        await app_request(
            profile(),
            app.client,
            "GET",
            "/x",
            headers={
                "Authorization": "Bearer caller",
                "Cookie": "session=abc",
                "Host": "evil.example.test",
                "Proxy-Authorization": "Basic eA==",
                "X-Trace": "kept",
                "X-Bad": "value\r\nInjected: yes",
            },
        )
    [sent] = app.requests
    assert sent.headers["x-trace"] == "kept"
    assert sent.headers["host"] == "app.example.test"
    assert "authorization" not in sent.headers
    assert "cookie" not in sent.headers
    assert "proxy-authorization" not in sent.headers
    assert "x-bad" not in sent.headers
    assert "injected" not in sent.headers


async def test_the_app_authorization_comes_from_the_environment_and_is_never_echoed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "Bearer s3cr3t-app-credential"

    def echo(request: httpx.Request) -> httpx.Response:
        # a page that repeats the header it was sent must not leak the credential
        return httpx.Response(200, content=f"you sent {request.headers.get('authorization', '')}".encode())

    monkeypatch.setenv("SDLC_TEST_APP_AUTH", secret)
    async with mock_app(echo) as app:
        result = await app_request(profile(auth_env="SDLC_TEST_APP_AUTH"), app.client, "GET", "/whoami")
    [sent] = app.requests
    assert sent.headers["authorization"] == secret
    assert "s3cr3t-app-credential" not in result.body


async def test_no_authorization_is_sent_when_the_variable_is_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SDLC_TEST_APP_AUTH", raising=False)
    async with mock_app() as app:
        await app_request(profile(auth_env="SDLC_TEST_APP_AUTH"), app.client, "GET", "/x")
    assert "authorization" not in app.requests[0].headers


async def test_an_authorization_value_with_a_line_break_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SDLC_TEST_APP_AUTH", "Bearer x\r\nX-Injected: 1")
    async with mock_app() as app:
        with pytest.raises(AppRequestRefused):
            await app_request(profile(auth_env="SDLC_TEST_APP_AUTH"), app.client, "GET", "/x")
    assert app.requests == []


async def test_credentials_in_the_answer_are_redacted() -> None:
    def leaky(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=f"config: {FAKE_TOKEN} end".encode())

    async with mock_app(leaky) as app:
        result = await app_request(profile(), app.client, "GET", "/config")
    assert FAKE_TOKEN not in result.body
    assert "[redacted]" in result.body


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused at https://app.example.test/x?token=t0k3n"),
        httpx.ReadTimeout("took too long"),
    ],
)
async def test_a_network_failure_is_a_refusal_that_names_only_the_error_type(error: httpx.HTTPError) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    async with mock_app(fail) as app:
        with pytest.raises(AppRequestRefused) as caught:
            await app_request(profile(), app.client, "GET", "/x")
    assert str(caught.value) == f"the app could not be reached: {type(error).__name__}"
    assert "t0k3n" not in str(caught.value)


async def test_the_request_is_cut_off_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_http, "TIMEOUT_SECONDS", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    async with mock_app(slow) as app:
        with pytest.raises(AppRequestRefused, match="TimeoutError"):
            await app_request(profile(), app.client, "GET", "/slow")


async def test_the_app_is_given_ten_seconds() -> None:
    async with mock_app() as app:
        await app_request(profile(), app.client, "GET", "/x")
    assert app.requests[0].extensions["timeout"] == {
        "connect": 10.0,
        "read": 10.0,
        "write": 10.0,
        "pool": 10.0,
    }


async def test_the_tool_states_its_limits_and_takes_the_documented_arguments() -> None:
    async with mock_app() as app:
        read_only = app_request_tool(profile(), app.client)
        writable = app_request_tool(profile(write_allowed=True), app.client)
    assert read_only.name == "app_request"
    assert set(read_only.args.model_fields) == {"method", "path", "headers", "body"}
    assert "read-only" in read_only.description
    assert "10 s" in read_only.description
    assert "64 KB" in read_only.description
    assert "Writes" in writable.description


async def test_the_tool_answers_with_status_type_location_and_body() -> None:
    def moved(request: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"location": "/new"}, content=b"moved")

    async with mock_app(moved) as app:
        spec = app_request_tool(profile(), app.client)
        result = await spec.handler(spec.args.model_validate({"method": "GET", "path": "/old"}))
    assert result == ToolResult("status: 301\ncontent-type: (none)\nlocation: /new\nbody:\nmoved")


async def test_the_tool_sends_the_headers_and_body_it_is_given() -> None:
    async with mock_app() as app:
        spec = app_request_tool(profile(write_allowed=True), app.client)
        result = await spec.handler(
            spec.args.model_validate(
                {
                    "method": "POST",
                    "path": "/items",
                    "headers": {"Content-Type": "application/json"},
                    "body": '{"name": "a"}',
                }
            )
        )
    [sent] = app.requests
    assert sent.content == b'{"name": "a"}'
    assert sent.headers["content-type"] == "application/json"
    assert result.error is False


async def test_the_tool_returns_a_refusal_as_an_error_observation() -> None:
    async with mock_app() as app:
        spec = app_request_tool(profile(), app.client)
        result = await spec.handler(spec.args.model_validate({"method": "DELETE", "path": "/items/1"}))
    assert result.error is True
    assert "read-only" in result.text
    assert app.requests == []
