from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import respx

from aegis_sdlc.security.jwks_cache import JwksCache, JwksUnavailableError

JWKS = {"keys": [{"kid": "aegis-1", "kty": "OKP", "crv": "Ed25519", "x": "abc"}]}
URL = "https://aegis.example/.well-known/jwks.json"


@dataclass(frozen=True)
class FakeClient:
    id: str
    jwks_url: str


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@respx.mock
async def test_https_fetch_is_cached_until_it_expires() -> None:
    route = respx.get(URL).mock(return_value=httpx.Response(200, json=JWKS))
    clock = Clock()
    cache = JwksCache(app_env="production", ttl_seconds=300, clock=clock)
    client = FakeClient("aegis", URL)

    assert await cache.get(client) == JWKS
    clock.now += 299
    assert await cache.get(client) == JWKS
    assert route.call_count == 1

    clock.now += 2
    await cache.get(client)
    assert route.call_count == 2


@pytest.mark.parametrize("env", ["local", "test"])
@respx.mock
async def test_plain_http_is_allowed_outside_production(env: str) -> None:
    respx.get("http://aegis.local/jwks.json").mock(return_value=httpx.Response(200, json=JWKS))
    cache = JwksCache(app_env=env, ttl_seconds=300)
    assert await cache.get(FakeClient("aegis", "http://aegis.local/jwks.json")) == JWKS


@pytest.mark.parametrize("url", ["http://aegis.local/jwks.json", "file:///tmp/jwks.json", "ftp://x/y"])
async def test_production_allows_only_https(url: str) -> None:
    cache = JwksCache(app_env="production", ttl_seconds=300)
    with pytest.raises(JwksUnavailableError, match="not allowed"):
        await cache.get(FakeClient("aegis", url))


async def test_file_url_is_allowed_only_in_test(tmp_path: Path) -> None:
    path = tmp_path / "jwks.json"
    path.write_text(json.dumps(JWKS))
    client = FakeClient("aegis", path.as_uri())
    assert await JwksCache(app_env="test", ttl_seconds=300).get(client) == JWKS
    with pytest.raises(JwksUnavailableError, match="not allowed"):
        await JwksCache(app_env="local", ttl_seconds=300).get(client)


async def test_missing_file_is_unavailable(tmp_path: Path) -> None:
    cache = JwksCache(app_env="test", ttl_seconds=300)
    with pytest.raises(JwksUnavailableError, match="could not read"):
        await cache.get(FakeClient("aegis", (tmp_path / "nope.json").as_uri()))


@respx.mock
async def test_http_error_is_unavailable() -> None:
    respx.get(URL).mock(return_value=httpx.Response(503))
    cache = JwksCache(app_env="production", ttl_seconds=300)
    with pytest.raises(JwksUnavailableError, match="could not fetch"):
        await cache.get(FakeClient("aegis", URL))


@respx.mock
async def test_document_without_keys_is_refused() -> None:
    respx.get(URL).mock(return_value=httpx.Response(200, json={"nope": 1}))
    cache = JwksCache(app_env="production", ttl_seconds=300)
    with pytest.raises(JwksUnavailableError, match="not a JWKS"):
        await cache.get(FakeClient("aegis", URL))


@respx.mock
async def test_failed_fetch_is_not_cached() -> None:
    route = respx.get(URL).mock(side_effect=[httpx.Response(500), httpx.Response(200, json=JWKS)])
    cache = JwksCache(app_env="production", ttl_seconds=300)
    client = FakeClient("aegis", URL)
    with pytest.raises(JwksUnavailableError):
        await cache.get(client)
    assert await cache.get(client) == JWKS
    assert route.call_count == 2
