from __future__ import annotations

from typing import Any

import pytest
from aegis_connector import ConfigError, validate_config, with_defaults

from aegis_connector_loki import LokiTailConnector
from aegis_connector_loki.config import parse_config

MANIFEST = LokiTailConnector.describe()


def config(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"url": "https://loki.example", "selector": '{app="extractor"}'}
    base.update(overrides)
    return base


def check_schema(document: dict[str, Any]) -> None:
    validate_config(MANIFEST, with_defaults(MANIFEST, document))


class TestSchema:
    def test_the_minimal_config_is_valid_and_gets_defaults(self) -> None:
        filled = with_defaults(MANIFEST, config())
        check_schema(config())
        assert filled["auth"] == "none"
        assert filled["batchLimit"] == 1000
        assert filled["firstRunLookback"] == "5m"
        assert filled["lag"] == "3s"
        assert filled["overlap"] == "10s"

    def test_a_typo_is_rejected_not_ignored(self) -> None:
        with pytest.raises(ConfigError, match="selectr"):
            check_schema({"url": "https://x", "selectr": "{}"})

    @pytest.mark.parametrize("missing", ["url", "selector"])
    def test_url_and_selector_are_required(self, missing: str) -> None:
        document = config()
        del document[missing]
        with pytest.raises(ConfigError, match=missing):
            check_schema(document)

    @pytest.mark.parametrize(
        "selector", ['rate({app="x"}[1m])', 'sum by (app) (count_over_time({app="x"}[1m]))', "app=x", ""]
    )
    def test_a_selector_must_be_a_log_query(self, selector: str) -> None:
        with pytest.raises(ConfigError, match="selector"):
            check_schema(config(selector=selector))

    @pytest.mark.parametrize(
        "selector", ['{app="x"}', ' {app="x"}', '{app="x"} |= "ERROR"', '{app="x"} | json | level="error"']
    )
    def test_log_queries_are_accepted(self, selector: str) -> None:
        check_schema(config(selector=selector))

    @pytest.mark.parametrize("limit", [0, -1, 5001, "many"])
    def test_the_batch_limit_must_be_in_range(self, limit: object) -> None:
        with pytest.raises(ConfigError, match="batchLimit"):
            check_schema(config(batchLimit=limit))

    @pytest.mark.parametrize("field", ["firstRunLookback", "lag", "overlap", "requestTimeout", "staleAfter"])
    @pytest.mark.parametrize("value", ["5 minutes", "soon", "-1s", "10"])
    def test_durations_must_look_like_durations(self, field: str, value: str) -> None:
        with pytest.raises(ConfigError, match=field):
            check_schema(config(**{field: value}))

    def test_auth_must_be_a_known_type(self) -> None:
        with pytest.raises(ConfigError, match="auth"):
            check_schema(config(auth="kerberos"))

    def test_tls_rejects_unknown_fields(self) -> None:
        with pytest.raises(ConfigError, match="verfy"):
            check_schema(config(tls={"verfy": False}))


class TestParse:
    def parse(self, secrets: dict[str, str] | None = None, **overrides: Any) -> Any:
        document = with_defaults(MANIFEST, config(**overrides))
        return parse_config(document, secrets or {})

    def test_defaults(self) -> None:
        parsed = self.parse()
        assert parsed.batch_limit == 1000
        assert parsed.first_run_lookback_s == 300.0
        assert parsed.lag_s == 3.0
        assert parsed.overlap_s == 10.0
        assert parsed.request_timeout_s == 15.0
        assert parsed.stale_after_s == 900.0
        assert parsed.tls_verify is True
        assert parsed.tenant is None
        assert parsed.auth == "none"

    def test_the_url_is_normalised(self) -> None:
        assert self.parse(url="https://loki.example/").base_url == "https://loki.example"
        assert (
            self.parse(url="  http://loki.internal:3100/prefix/ ").base_url
            == "http://loki.internal:3100/prefix"
        )

    @pytest.mark.parametrize(
        ("pasted", "expected"),
        [
            ("http://192.0.2.10:3100/loki/api/v1/query_range", "http://192.0.2.10:3100"),
            ("http://192.0.2.10:3100/loki/api/v1/query_range/", "http://192.0.2.10:3100"),
            ("https://loki.example/loki/api/v1", "https://loki.example"),
            ("https://loki.example/loki/api/v1/labels", "https://loki.example"),
            (
                "https://gateway.example/loki-prefix/loki/api/v1/query_range",
                "https://gateway.example/loki-prefix",
            ),
            ("https://loki.example/loki/api/v1x", "https://loki.example/loki/api/v1x"),  # not the API path
        ],
    )
    def test_a_pasted_api_address_is_reduced_to_the_base_address(self, pasted: str, expected: str) -> None:
        assert self.parse(url=pasted).base_url == expected

    def test_a_pasted_query_string_is_refused_with_a_hint_about_the_selector(self) -> None:
        with pytest.raises(ConfigError) as caught:
            self.parse(url='http://loki.example:3100/loki/api/v1/query_range?query={job="x"}')
        assert caught.value.hint is not None
        assert "selector" in caught.value.hint

    def test_the_host_for_messages_includes_a_port_when_given(self) -> None:
        assert self.parse(url="http://loki.internal:3100").host == "loki.internal:3100"
        assert self.parse(url="https://loki.example").host == "loki.example"

    @pytest.mark.parametrize("url", ["loki.example", "ftp://loki.example", "https://", "//loki.example"])
    def test_a_url_needs_http_or_https_and_a_host(self, url: str) -> None:
        with pytest.raises(ConfigError, match="http"):
            self.parse(url=url)

    def test_credentials_in_the_url_are_refused_with_a_hint(self) -> None:
        with pytest.raises(ConfigError) as caught:
            self.parse(url="https://admin:hunter2@loki.example")
        assert "user name or password" in caught.value.message
        assert caught.value.hint is not None
        assert "secrets" in caught.value.hint
        assert "hunter2" not in caught.value.message

    @pytest.mark.parametrize("url", ["https://loki.example?x=1", "https://loki.example#frag"])
    def test_a_query_or_fragment_in_the_url_is_refused(self, url: str) -> None:
        with pytest.raises(ConfigError, match="query string"):
            self.parse(url=url)

    def test_bearer_needs_the_token(self) -> None:
        with pytest.raises(ConfigError, match="token"):
            self.parse(auth="bearer")
        assert self.parse({"token": "t"}, auth="bearer").auth == "bearer"

    def test_basic_needs_both_username_and_password(self) -> None:
        with pytest.raises(ConfigError, match="username"):
            self.parse({"username": "u"}, auth="basic")
        assert self.parse({"username": "u", "password": "p"}, auth="basic").auth == "basic"

    @pytest.mark.parametrize("secret", ["token", "username", "password"])
    def test_credentials_with_auth_none_are_refused_because_they_would_never_be_sent(
        self, secret: str
    ) -> None:
        with pytest.raises(ConfigError, match="never be sent"):
            self.parse({secret: "x"})

    def test_tls_options(self) -> None:
        parsed = self.parse(tls={"verify": False, "caBundle": "/etc/ca.pem"})
        assert parsed.tls_verify is False
        assert parsed.ca_bundle == "/etc/ca.pem"

    def test_durations_are_parsed_to_seconds(self) -> None:
        parsed = self.parse(
            lag="500ms", overlap="2m", firstRunLookback="1h", requestTimeout="30s", staleAfter="1h"
        )
        assert (parsed.lag_s, parsed.overlap_s, parsed.first_run_lookback_s) == (0.5, 120.0, 3600.0)
        assert (parsed.request_timeout_s, parsed.stale_after_s) == (30.0, 3600.0)

    def test_the_tenant_and_selector_are_kept(self) -> None:
        parsed = self.parse(tenant="ritesync", selector='  {app="a"} |= "x"  ')
        assert parsed.tenant == "ritesync"
        assert parsed.selector == '{app="a"} |= "x"'
