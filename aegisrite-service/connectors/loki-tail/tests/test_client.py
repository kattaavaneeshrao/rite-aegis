from __future__ import annotations

import ssl
from typing import Any

import httpx
import pytest
from aegis_connector import (
    AuthError,
    ConfigError,
    RateLimitedError,
    SourceUnavailableError,
    with_defaults,
)

from aegis_connector_loki import LokiTailConnector
from aegis_connector_loki.client import LokiClient
from aegis_connector_loki.config import parse_config

from .fake_loki import NOW, NS, FakeLoki

MANIFEST = LokiTailConnector.describe()


def client_for(fake: FakeLoki, secrets: dict[str, str] | None = None, **overrides: Any) -> LokiClient:
    document: dict[str, Any] = {"url": "http://loki.test", "selector": '{app="demo"}'}
    document.update(overrides)
    config = parse_config(with_defaults(MANIFEST, document), secrets or {})
    return LokiClient(config, secrets or {}, transport=fake.transport())


async def query(client: LokiClient, **kwargs: Any) -> Any:
    params: dict[str, Any] = {"start_ns": 0, "end_ns": NOW, "limit": 10, "direction": "forward"}
    params.update(kwargs)
    return await client.query_range(**params)


class TestRequests:
    async def test_a_query_sends_the_selector_range_limit_and_direction(self) -> None:
        fake = FakeLoki()
        await query(client_for(fake), start_ns=5, end_ns=9, limit=7, direction="backward")
        request = fake.query_requests()[0]
        assert request.method == "GET"
        assert dict(request.url.params) == {
            "query": '{app="demo"}',
            "start": "5",
            "end": "9",
            "limit": "7",
            "direction": "backward",
        }

    async def test_only_get_requests_are_made(self) -> None:
        fake = FakeLoki()
        client = client_for(fake)
        await client.label_names(0, NOW)
        await query(client)
        assert {r.method for r in fake.requests} == {"GET"}

    async def test_the_tenant_header_is_sent_when_configured(self) -> None:
        fake = FakeLoki(tenant="ritesync")
        await query(client_for(fake, tenant="ritesync"))
        assert fake.requests[0].headers["X-Scope-OrgID"] == "ritesync"

    async def test_no_tenant_header_is_sent_by_default(self) -> None:
        fake = FakeLoki()
        await query(client_for(fake))
        assert "X-Scope-OrgID" not in fake.requests[0].headers

    async def test_a_bearer_token_is_sent(self) -> None:
        fake = FakeLoki(token="tok-123")
        await query(client_for(fake, {"token": "tok-123"}, auth="bearer"))
        assert fake.requests[0].headers["Authorization"] == "Bearer tok-123"

    async def test_basic_credentials_are_sent(self) -> None:
        fake = FakeLoki(basic=("user", "pass"))
        await query(client_for(fake, {"username": "user", "password": "pass"}, auth="basic"))
        assert fake.requests[0].headers["Authorization"].startswith("Basic ")

    async def test_the_user_agent_names_the_connector(self) -> None:
        fake = FakeLoki()
        await client_for(fake).label_names(0, NOW)
        assert fake.requests[0].headers["User-Agent"].startswith("aegis-connector-loki/")

    async def test_a_base_path_prefix_is_kept(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(200, json={"status": "success", "data": []}))
        await client_for(fake, url="http://gateway.test/loki-prefix").label_names(0, 1)
        assert fake.requests[0].url.path == "/loki-prefix/loki/api/v1/labels"

    async def test_redirects_are_not_followed_so_credentials_cannot_be_forwarded(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(302, headers={"Location": "http://evil.test/steal"}))
        with pytest.raises(SourceUnavailableError, match="not JSON"):
            await query(client_for(fake, {"token": "tok"}, auth="bearer"))
        assert len(fake.requests) == 1


class TestParsing:
    async def test_streams_become_entries_with_their_labels(self) -> None:
        fake = FakeLoki()
        fake.add(2 * NS, "second", app="demo", env="a")
        fake.add(1 * NS, "first", app="demo", env="b")
        entries = await query(client_for(fake))
        assert [(e.ts_ns, e.line, dict(e.labels)) for e in entries] == [
            (1 * NS, "first", {"app": "demo", "env": "b"}),
            (2 * NS, "second", {"app": "demo", "env": "a"}),
        ]

    async def test_a_third_element_with_structured_metadata_is_tolerated(self) -> None:
        fake = FakeLoki()
        body = {
            "status": "success",
            "data": {
                "resultType": "streams",
                "result": [
                    {
                        "stream": {"app": "demo"},
                        "values": [["5", "hello", {"structuredMetadata": {"a": "b"}}]],
                    }
                ],
            },
        }
        fake.script.append(httpx.Response(200, json=body))
        entries = await query(client_for(fake))
        assert [(e.ts_ns, e.line) for e in entries] == [(5, "hello")]

    async def test_label_names_are_sorted(self) -> None:
        fake = FakeLoki()
        fake.add(1, "x", zeta="1", alpha="2")
        assert await client_for(fake).label_names(0, NOW) == ["alpha", "zeta"]

    async def test_an_empty_result_is_an_empty_list(self) -> None:
        assert await query(client_for(FakeLoki())) == []

    @pytest.mark.parametrize(
        "body",
        [
            {"status": "success", "data": {"resultType": "streams", "result": "nope"}},
            {
                "status": "success",
                "data": {"resultType": "streams", "result": [{"stream": {}, "values": [["x", "y"]]}]},
            },
            {
                "status": "success",
                "data": {"resultType": "streams", "result": [{"stream": {}, "values": [["1"]]}]},
            },
            {"status": "success", "data": {"resultType": "streams", "result": [{"stream": {}}]}},
            {"status": "success", "data": {"resultType": "streams", "result": ["not a stream"]}},
            {"status": "success", "data": []},
            {"status": "error", "error": "boom"},
            [],
        ],
    )
    async def test_a_malformed_answer_is_a_retryable_error(self, body: object) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(200, json=body))
        with pytest.raises(SourceUnavailableError):
            await query(client_for(fake))

    async def test_a_non_json_answer_hints_that_the_url_may_not_be_loki(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(200, text="<html>Please log in</html>"))
        with pytest.raises(SourceUnavailableError) as caught:
            await query(client_for(fake))
        assert caught.value.hint is not None
        assert "not Loki" in caught.value.hint

    async def test_a_metric_query_is_refused_as_a_config_problem(self) -> None:
        fake = FakeLoki()
        with pytest.raises(ConfigError) as caught:
            await query(client_for(fake, selector='{app="demo"}'.replace("{", "rate(")))
        assert "not log lines" in caught.value.message


class TestStatusCodes:
    @pytest.mark.parametrize("status", [401, 403])
    async def test_credentials_problems_are_permanent_auth_errors(self, status: int) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(status, text="no org id"))
        with pytest.raises(AuthError) as caught:
            await query(client_for(fake))
        assert str(status) in caught.value.message
        assert caught.value.hint is not None
        assert "tenant" in caught.value.hint

    async def test_a_missing_tenant_on_a_multi_tenant_loki_is_an_auth_error(self) -> None:
        with pytest.raises(AuthError):
            await query(client_for(FakeLoki(tenant="ritesync")))

    async def test_404_means_the_url_is_wrong(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(404, text="404 page not found"))
        with pytest.raises(ConfigError) as caught:
            await query(client_for(fake))
        assert caught.value.hint is not None
        assert "/loki/api/v1" in caught.value.hint

    @pytest.mark.parametrize("status", [400, 413, 422])
    async def test_a_refused_query_shows_lokis_own_message(self, status: int) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(status, text="parse error at line 1, col 6: syntax error"))
        with pytest.raises(ConfigError) as caught:
            await query(client_for(fake))
        assert "parse error at line 1" in caught.value.message

    async def test_a_long_error_body_is_truncated(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(400, text="x" * 5000))
        with pytest.raises(ConfigError) as caught:
            await query(client_for(fake))
        assert len(caught.value.message) < 450
        assert caught.value.message.endswith("...")

    @pytest.mark.parametrize(
        ("header", "expected"),
        [("7", 7.0), ("2.5", 2.5), (None, None), ("Wed, 21 Oct 2026 07:28:00 GMT", None)],
    )
    async def test_a_rate_limit_carries_retry_after_when_it_is_a_number(
        self, header: str | None, expected: float | None
    ) -> None:
        fake = FakeLoki()
        headers = {"Retry-After": header} if header else {}
        fake.script.append(httpx.Response(429, headers=headers))
        with pytest.raises(RateLimitedError) as caught:
            await query(client_for(fake))
        assert caught.value.retry_after == expected

    @pytest.mark.parametrize("status", [500, 502, 503, 504, 418])
    async def test_server_trouble_is_retryable(self, status: int) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.Response(status, text="upstream error"))
        with pytest.raises(SourceUnavailableError) as caught:
            await query(client_for(fake))
        assert str(status) in caught.value.message


class TestTransportErrors:
    async def test_a_refused_connection_is_retryable_with_a_hint(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.ConnectError("connection refused"))
        with pytest.raises(SourceUnavailableError) as caught:
            await query(client_for(fake))
        assert "could not connect to Loki at loki.test" in caught.value.message
        assert caught.value.hint is not None

    @pytest.mark.parametrize(
        "error", [httpx.ConnectTimeout("t"), httpx.ReadTimeout("t"), httpx.PoolTimeout("t")]
    )
    async def test_timeouts_are_retryable_and_name_the_limit(self, error: Exception) -> None:
        fake = FakeLoki()
        fake.script.append(error)
        with pytest.raises(SourceUnavailableError, match="did not answer within 15 s"):
            await query(client_for(fake))

    async def test_a_certificate_problem_is_a_config_error_naming_the_fix(self) -> None:
        error = httpx.ConnectError("certificate verify failed")
        error.__cause__ = ssl.SSLCertVerificationError(1, "self-signed certificate")
        fake = FakeLoki()
        fake.script.append(error)
        with pytest.raises(ConfigError) as caught:
            await query(client_for(fake, url="https://loki.test"))
        assert "TLS certificate" in caught.value.message
        assert caught.value.hint is not None
        assert "caBundle" in caught.value.hint

    async def test_a_certificate_problem_wrapped_deeper_is_still_found(self) -> None:
        inner = ssl.SSLCertVerificationError(1, "bad")
        middle = OSError("tls")
        middle.__context__ = inner
        error = httpx.ConnectError("x")
        error.__cause__ = middle
        fake = FakeLoki()
        fake.script.append(error)
        with pytest.raises(ConfigError, match="TLS certificate"):
            await query(client_for(fake))

    async def test_a_protocol_error_is_retryable(self) -> None:
        fake = FakeLoki()
        fake.script.append(httpx.RemoteProtocolError("server disconnected"))
        with pytest.raises(SourceUnavailableError):
            await query(client_for(fake))


class TestSecretsStayOutOfMessages:
    @pytest.mark.parametrize(
        "failure",
        [
            httpx.Response(401, text="bad"),
            httpx.Response(500, text="oops"),
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("t"),
        ],
    )
    async def test_no_error_text_contains_the_token(self, failure: httpx.Response | Exception) -> None:
        fake = FakeLoki()
        fake.script.append(failure)
        with pytest.raises((AuthError, SourceUnavailableError)) as caught:
            await query(client_for(fake, {"token": "s3cr3t-token-value"}, auth="bearer"))
        assert "s3cr3t-token-value" not in caught.value.message
        assert "s3cr3t-token-value" not in (caught.value.hint or "")


class TestClose:
    async def test_close_can_be_called_twice(self) -> None:
        client = client_for(FakeLoki())
        await client.aclose()
        await client.aclose()
