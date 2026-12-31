"""A credential must never reach an error message, whatever the server echoes back.

Providers that call a hosted API send a key. Some servers echo a rejected request in their error body, key included, and
those messages end up in logs and in the response to an operator: so every provider scrubs the keys it sends."""

from __future__ import annotations

import httpx
import pytest

from aegis_kb.embedding import TeiEmbedder, TeiReranker
from aegis_kb.embedding.base import EmbeddingError, RerankError
from aegis_kb.embedding.cohere import CohereEmbedder
from aegis_kb.embedding.ollama import OllamaEmbedder
from aegis_kb.embedding.openai import OpenAIEmbedder
from aegis_kb.embedding.rerank_http import HttpReranker
from tests.fake_secrets import fake_api_key

SECRET = fake_api_key("sk-LIVE-")


def echo_the_key(request: httpx.Request) -> httpx.Response:
    """A server that rejects the call and repeats the credential it was given, in the body."""
    given = request.headers.get("authorization", "") or request.headers.get("api-key", "")
    return httpx.Response(400, text=f"invalid credential {given} for this request; also {SECRET}")


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url="http://model.test", transport=httpx.MockTransport(echo_the_key))


EMBEDDERS = {
    "openai": lambda: OpenAIEmbedder(
        "http://model.test", api_key=SECRET, model="m", version=1, dim=4, client=client()
    ),
    "cohere": lambda: CohereEmbedder(
        "http://model.test", api_key=SECRET, model="m", version=1, dim=4, client=client()
    ),
    "ollama": lambda: OllamaEmbedder(
        "http://model.test", api_key=SECRET, model="m", version=1, dim=4, client=client()
    ),
    "tei": lambda: TeiEmbedder(
        "http://model.test", model="m", version=1, dim=4, client=client(), api_key=SECRET
    ),
}
RERANKERS = {
    "tei": lambda: TeiReranker("http://model.test", model="m", client=client(), api_key=SECRET),
    "cohere": lambda: HttpReranker(
        "http://model.test", style="cohere", model="m", api_key=SECRET, client=client()
    ),
    "jina": lambda: HttpReranker(
        "http://model.test", style="jina", model="m", api_key=SECRET, client=client()
    ),
    "voyage": lambda: HttpReranker(
        "http://model.test", style="voyage", model="m", api_key=SECRET, client=client()
    ),
}


@pytest.mark.parametrize("name", EMBEDDERS)
async def test_an_embedder_never_puts_its_key_in_an_error(name: str) -> None:
    with pytest.raises(EmbeddingError) as e:
        await EMBEDDERS[name]().embed(["x"])
    assert SECRET not in str(e.value) and "rejected the request" in str(e.value)


@pytest.mark.parametrize("name", RERANKERS)
async def test_a_reranker_never_puts_its_key_in_an_error(name: str) -> None:
    with pytest.raises(RerankError) as e:
        await RERANKERS[name]().rerank("q", ["a"])
    assert SECRET not in str(e.value)


async def test_a_client_with_no_key_leaves_the_message_alone() -> None:
    emb = TeiEmbedder("http://model.test", model="m", version=1, dim=4, client=client())
    with pytest.raises(EmbeddingError, match="invalid credential"):
        await emb.embed(["x"])
