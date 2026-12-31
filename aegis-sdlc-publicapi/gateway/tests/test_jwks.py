import httpx
import pytest
import respx

from sdlc_public_api.jwks import JwksCache, JwksUnavailableError

URL = "https://aegis.example.test/.well-known/jwks.json"
DOCUMENT: dict[str, object] = {
    "keys": [{"kty": "OKP", "crv": "Ed25519", "x": "AAAA", "kid": "aegis-1", "alg": "EdDSA", "use": "sig"}]
}


async def test_second_get_within_ttl_is_served_from_cache(respx_mock: respx.MockRouter) -> None:
    route = respx_mock.get(URL).mock(return_value=httpx.Response(200, json=DOCUMENT))
    async with httpx.AsyncClient() as http:
        cache = JwksCache(http, ttl_seconds=300)

        first = await cache.get(URL)
        second = await cache.get(URL)

    assert first == DOCUMENT
    assert second == DOCUMENT
    assert route.call_count == 1


async def test_non_200_raises_jwks_unavailable(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(URL).mock(return_value=httpx.Response(500))
    async with httpx.AsyncClient() as http:
        cache = JwksCache(http)

        with pytest.raises(JwksUnavailableError):
            await cache.get(URL)


async def test_network_error_raises_jwks_unavailable(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(URL).mock(side_effect=httpx.ConnectError("unreachable"))
    async with httpx.AsyncClient() as http:
        cache = JwksCache(http)

        with pytest.raises(JwksUnavailableError):
            await cache.get(URL)


async def test_document_without_keys_raises_jwks_unavailable(respx_mock: respx.MockRouter) -> None:
    respx_mock.get(URL).mock(return_value=httpx.Response(200, json={"not": "a jwks"}))
    async with httpx.AsyncClient() as http:
        cache = JwksCache(http)

        with pytest.raises(JwksUnavailableError):
            await cache.get(URL)
