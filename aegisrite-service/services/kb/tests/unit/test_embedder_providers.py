"""What is particular to each embedding provider: request details, configuration, malformed answers.

The behaviour every provider shares (ordering, batching, retries, the circuit breaker, dimensions) is held by the
contract suite in ``tests/contract/test_embedder_contract.py``; this file covers what a contract cannot say.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any

import httpx
import pytest

from aegis_kb import providers
from aegis_kb.config import Settings
from aegis_kb.embedding.base import EmbeddingError, Priority, l2_normalize
from aegis_kb.embedding.cohere import CohereEmbedder
from aegis_kb.embedding.local import LocalEmbedder
from aegis_kb.embedding.ollama import OllamaEmbedder
from aegis_kb.embedding.openai import OpenAIEmbedder
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext
from tests.contract.cases.base import MockServer, nosleep
from tests.fake_secrets import fake_api_key

DIM = 16
KEY = fake_api_key()


@pytest.fixture(autouse=True)
def clean_embed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's own AEGIS_KB_EMBED_* variables must not change what Settings() holds here."""
    for name in [n for n in os.environ if n.startswith("AEGIS_KB_EMBED")]:
        monkeypatch.delenv(name)


def settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)


def body(req: httpx.Request) -> dict[str, Any]:
    result: dict[str, Any] = json.loads(req.content)
    return result


def _record(server: MockServer, texts: list[str]) -> None:
    server.texts_seen.extend(texts)
    server.batch_sizes.append(len(texts))


def openai_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = body(req)["input"]
    _record(server, texts)
    rows = [{"index": i, "embedding": server.vec(t)} for i, t in enumerate(texts)]
    return httpx.Response(200, json={"data": rows})


def ollama_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    if req.method == "GET":
        return httpx.Response(200, json={"version": "0.5.0"})
    texts = body(req)["input"]
    _record(server, texts)
    return httpx.Response(200, json={"embeddings": [server.vec(t) for t in texts]})


def cohere_shape(req: httpx.Request, server: MockServer) -> httpx.Response:
    texts = body(req)["texts"]
    _record(server, texts)
    return httpx.Response(200, json={"embeddings": {"float": [server.vec(t) for t in texts]}})


def canned(status: int = 200, **kw: Any) -> Any:
    """A server that answers every request with the same response, however wrong."""
    return lambda _req, _server: httpx.Response(status, **kw)


def make_openai(shape: Any = openai_shape, **kw: Any) -> tuple[OpenAIEmbedder, MockServer]:
    server = MockServer(shape=shape, dim=DIM)
    kw.setdefault("api_key", KEY)
    # the client carries the base URL (with its /v1) just as the one ModelHttp builds does
    client = server.client("http://model.test/v1")
    emb = OpenAIEmbedder(
        "http://model.test/v1", model="m", version=1, dim=DIM, client=client, sleep=nosleep, **kw
    )
    return emb, server


def make_ollama(shape: Any = ollama_shape, **kw: Any) -> tuple[OllamaEmbedder, MockServer]:
    server = MockServer(shape=shape, dim=DIM)
    emb = OllamaEmbedder(
        "http://model.test", model="m", version=1, dim=DIM, client=server.client(), sleep=nosleep, **kw
    )
    return emb, server


def make_cohere(shape: Any = cohere_shape, **kw: Any) -> tuple[CohereEmbedder, MockServer]:
    server = MockServer(shape=shape, dim=DIM)
    kw.setdefault("api_key", KEY)
    emb = CohereEmbedder(
        "http://model.test", model="m", version=1, dim=DIM, client=server.client(), sleep=nosleep, **kw
    )
    return emb, server


def base_url_of(emb: Any) -> str:
    return str(emb._http._client.base_url).rstrip("/")


# --- the registry resolves every name to its class -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "cls"),
    [
        ("openai", OpenAIEmbedder),
        ("ollama", OllamaEmbedder),
        ("cohere", CohereEmbedder),
        ("local", LocalEmbedder),
    ],
)
def test_the_registry_resolves_each_name_to_its_class(name: str, cls: type) -> None:
    assert providers.get("embedder", name).load() == cls.from_settings  # type: ignore[attr-defined]


def test_the_local_embedder_is_not_installed_without_its_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # whatever this machine has installed
    prov = providers.get("embedder", "local")
    assert prov.installed is False
    assert prov.missing_modules() == ["sentence_transformers"] and prov.extra == "local"
    for name in ("openai", "ollama", "cohere"):
        assert providers.get("embedder", name).installed is True


async def test_build_creates_the_embedder_and_registers_its_cleanup() -> None:
    ctx = BuildContext()
    s = settings(embed_backend="ollama", embed_model="nomic-embed-text")
    emb = await providers.build("embedder", "ollama", s, ctx)
    assert isinstance(emb, OllamaEmbedder) and ctx.closers == [emb.aclose]
    await ctx.closers[0]()
    await ctx.closers[0]()  # closing twice is harmless


# --- OpenAI ----------------------------------------------------------------------------------------------------


async def test_openai_sends_the_documented_request() -> None:
    emb, server = make_openai()
    await emb.embed(["alpha", "beta"])
    req = server.calls[0]
    assert req.method == "POST" and req.url.path == "/v1/embeddings"
    assert body(req) == {"model": "m", "input": ["alpha", "beta"], "encoding_format": "float"}
    assert req.headers["authorization"] == f"Bearer {KEY}"


async def test_openai_answers_are_put_back_in_input_order() -> None:
    def shuffled(req: httpx.Request, server: MockServer) -> httpx.Response:
        rows = [{"index": i, "embedding": server.vec(t)} for i, t in enumerate(body(req)["input"])]
        return httpx.Response(200, json={"data": [rows[2], rows[0], rows[1]]})

    emb, server = make_openai(shuffled)
    texts = ["one", "two", "three"]
    vecs = await emb.embed(texts)
    assert vecs == [pytest.approx(l2_normalize(server.vec(t))) for t in texts]


async def test_openai_without_a_key_sends_no_credentials() -> None:
    emb, server = make_openai(api_key=None)
    await emb.embed(["x"])
    assert "authorization" not in server.calls[0].headers


async def test_openai_auth_header_option_names_the_header_and_sends_the_bare_key() -> None:
    emb, server = make_openai(options={"_auth_header": "api-key"})
    await emb.embed(["x"])
    req = server.calls[0]
    assert req.headers["api-key"] == KEY and "authorization" not in req.headers
    assert "_auth_header" not in body(req)


async def test_openai_auth_header_named_authorization_still_gets_the_bearer_prefix() -> None:
    emb, server = make_openai(options={"_auth_header": "authorization"})
    await emb.embed(["x"])
    assert server.calls[0].headers["authorization"] == f"Bearer {KEY}"


async def test_openai_params_option_goes_in_the_url_and_not_the_body() -> None:
    emb, server = make_openai(options={"_params": {"api-version": "2024-02-01"}, "dimensions": 8})
    await emb.embed(["x"])
    req = server.calls[0]
    assert req.url.path == "/v1/embeddings" and req.url.params["api-version"] == "2024-02-01"
    assert body(req) == {
        "model": "m",
        "input": ["x"],
        "encoding_format": "float",
        "dimensions": 8,
    }


async def test_openai_options_are_merged_and_query_options_apply_to_queries_only() -> None:
    emb, server = make_openai(
        options={"dimensions": 8, "user": "indexer"},
        query_options={"user": "searcher", "_params": {"mode": "q"}},
    )
    await emb.embed(["a document"])
    await emb.embed_query("a question")
    doc, query = (body(r) for r in server.calls)
    assert doc["dimensions"] == 8 and doc["user"] == "indexer"
    assert query["dimensions"] == 8 and query["user"] == "searcher"  # merged over the document options
    assert "mode" not in server.calls[0].url.params and server.calls[1].url.params["mode"] == "q"
    assert not any(k.startswith("_") for r in (doc, query) for k in r)


async def test_openai_caps_a_request_at_the_apis_limit() -> None:
    emb, server = make_openai(batch_size=5000)
    await emb.embed([f"t{i}" for i in range(2049)])
    assert server.batch_sizes == [2048, 1]


async def test_openai_splits_a_batch_the_server_calls_too_large() -> None:
    emb, server = make_openai()
    server.failures = [413]
    vecs = await emb.embed(["a", "b", "c", "d"])
    assert len(vecs) == 4 and server.batch_sizes == [2, 2]  # the refused call never reached the shape
    assert server.texts_seen == ["a", "b", "c", "d"]


async def test_openai_a_single_input_too_large_is_an_error() -> None:
    emb, server = make_openai()
    server.failures = [413]
    with pytest.raises(EmbeddingError, match="too large"):
        await emb.embed(["x"])


@pytest.mark.parametrize(
    "response",
    [
        {"json": {}},
        {"json": []},
        {"json": {"data": "nope"}},
        {"json": {"data": None}},
        {"json": {"data": [{"embedding": [1.0] * DIM}]}},  # no index
        {"json": {"data": [{"index": 3, "embedding": [1.0] * DIM}]}},  # the index is not this input's
        {"json": {"data": [{"index": 0, "embedding": [1.0] * DIM}, {"index": 0, "embedding": [1.0] * DIM}]}},
        {"json": {"data": [{"index": 0}]}},
        {
            "json": {"data": [{"index": 0, "embedding": "AAAA"}]}
        },  # base64 would mean encoding_format was ignored
        {"json": {"data": ["x"]}},
        {"content": b"<html>gateway</html>"},
    ],
    ids=lambda r: str(r)[:50],
)
async def test_openai_a_malformed_response_is_an_embedding_error(response: dict[str, Any]) -> None:
    emb, _ = make_openai(canned(**response))
    with pytest.raises(EmbeddingError):
        await emb.embed(["x"])


async def test_openai_rejects_a_params_option_that_is_not_an_object() -> None:
    with pytest.raises(ProviderError, match="_params"):
        make_openai(options={"_params": "api-version=1"})


def test_openai_from_settings_needs_a_key_for_hosted_openai() -> None:
    s = settings(embed_backend="openai", embed_model="text-embedding-3-small")
    with pytest.raises(ProviderError, match="AEGIS_KB_EMBED_API_KEY"):
        OpenAIEmbedder.from_settings(s, BuildContext())
    # the trailing slash is still the hosted service
    s = settings(embed_backend="openai", embed_model="m", embed_url="https://api.openai.com/v1/")
    with pytest.raises(ProviderError, match="AEGIS_KB_EMBED_API_KEY"):
        OpenAIEmbedder.from_settings(s, BuildContext())


def test_openai_from_settings_uses_its_own_default_url_not_teis() -> None:
    s = settings(
        embed_backend="openai", embed_api_key=KEY, embed_model="text-embedding-3-small", embed_dim=1536
    )
    ctx = BuildContext()
    emb = OpenAIEmbedder.from_settings(s, ctx)
    assert base_url_of(emb) == "https://api.openai.com/v1"
    assert emb.model == "text-embedding-3-small" and emb.dim == 1536 and ctx.closers == [emb.aclose]


def test_openai_from_settings_needs_the_model_to_be_set_and_does_not_borrow_teis() -> None:
    s = settings(embed_backend="openai", embed_api_key=KEY)  # embed_model is only the TEI default
    with pytest.raises(ProviderError, match=r"AEGIS_KB_EMBED_MODEL.*text-embedding-3-small") as exc:
        OpenAIEmbedder.from_settings(s, BuildContext())
    assert KEY not in exc.value.detail


def test_openai_from_settings_counts_a_model_set_to_the_default_value_as_set() -> None:
    s = settings(embed_backend="openai", embed_url="http://vllm:8000/v1", embed_model="BAAI/bge-m3")
    emb = OpenAIEmbedder.from_settings(
        s, BuildContext()
    )  # the operator chose it; no key needed for a custom URL
    assert emb.model == "BAAI/bge-m3" and base_url_of(emb) == "http://vllm:8000/v1"


def test_openai_from_settings_a_custom_url_needs_no_key() -> None:
    s = settings(embed_backend="openai", embed_url="http://vllm:8000/v1", embed_model="intfloat/e5-large")
    assert OpenAIEmbedder.from_settings(s, BuildContext()).model == "intfloat/e5-large"


async def test_openai_from_settings_passes_the_options_and_the_key_to_the_requests() -> None:
    s = settings(
        embed_backend="openai",
        embed_url="https://res.openai.azure.com/openai/deployments/emb",
        embed_api_key=KEY,
        embed_model="text-embedding-3-small",
        embed_dim=DIM,
        embed_options={"_auth_header": "api-key", "_params": {"api-version": "2024-02-01"}},
    )
    emb = OpenAIEmbedder.from_settings(s, BuildContext())
    server = MockServer(shape=openai_shape, dim=DIM)
    emb._http._client = server.client(
        base_url_of(emb)
    )  # the wiring under test is what from_settings built, not the transport
    await emb.embed(["x"])
    req = server.calls[0]
    assert req.headers["api-key"] == KEY and req.url.params["api-version"] == "2024-02-01"


# --- Ollama ----------------------------------------------------------------------------------------------------


async def test_ollama_sends_the_documented_request() -> None:
    emb, server = make_ollama(options={"keep_alive": "30m", "_params": {"x": "1"}})
    await emb.embed(["alpha", "beta"])
    req = server.calls[0]
    assert req.url.path == "/api/embed" and req.url.params["x"] == "1"
    assert body(req) == {"model": "m", "input": ["alpha", "beta"], "truncate": True, "keep_alive": "30m"}
    assert "authorization" not in req.headers


async def test_ollama_query_options_apply_to_queries_only() -> None:
    emb, server = make_ollama(options={"keep_alive": "5m"}, query_options={"keep_alive": "1h"})
    await emb.embed(["a document"])
    await emb.embed_query("a question")
    assert [body(r)["keep_alive"] for r in server.calls] == ["5m", "1h"]


async def test_ollama_a_model_that_is_not_pulled_says_how_to_pull_it() -> None:
    emb, server = make_ollama()
    server.failures = [404]
    with pytest.raises(EmbeddingError, match=r"ollama pull m\b") as exc:
        await emb.embed(["x"])
    assert len(server.calls) == 1  # a missing model is not retried
    assert "AEGIS_KB_EMBED_URL" in exc.value.detail


async def test_ollama_other_client_errors_keep_their_own_message() -> None:
    emb, server = make_ollama()
    server.failures = [400]
    with pytest.raises(EmbeddingError, match="400") as exc:
        await emb.embed(["x"])
    assert "ollama pull" not in exc.value.detail


async def test_ollama_splits_a_batch_the_server_calls_too_large() -> None:
    emb, server = make_ollama()
    server.failures = [413]
    assert len(await emb.embed(["a", "b", "c"])) == 3
    assert server.batch_sizes == [1, 2]


async def test_ollama_health_asks_for_the_version() -> None:
    emb, server = make_ollama()
    assert await emb.health() is True
    assert server.calls[0].method == "GET" and server.calls[0].url.path == "/api/version"
    server.failures = [500]
    assert await emb.health() is False


@pytest.mark.parametrize(
    "response",
    [
        {"json": {}},
        {"json": []},
        {"json": {"embeddings": None}},
        {"json": {"embeddings": [[]]}},
        {"json": {"embeddings": "x"}},
        {"json": {"embeddings": [[1.0] * DIM, [1.0] * DIM]}},  # two vectors for one input
        {"content": b"not json"},
    ],
    ids=lambda r: str(r)[:50],
)
async def test_ollama_a_malformed_response_is_an_embedding_error(response: dict[str, Any]) -> None:
    emb, _ = make_ollama(canned(**response))
    with pytest.raises(EmbeddingError):
        await emb.embed(["x"])


def test_ollama_from_settings_uses_its_default_url_and_needs_the_model() -> None:
    with pytest.raises(ProviderError, match=r"AEGIS_KB_EMBED_MODEL.*nomic-embed-text"):
        OllamaEmbedder.from_settings(settings(embed_backend="ollama"), BuildContext())
    ctx = BuildContext()
    emb = OllamaEmbedder.from_settings(settings(embed_backend="ollama", embed_model="nomic-embed-text"), ctx)
    assert base_url_of(emb) == "http://localhost:11434" and ctx.closers == [emb.aclose]


def test_ollama_from_settings_takes_the_url_when_it_is_set() -> None:
    s = settings(embed_backend="ollama", embed_model="m", embed_url="http://gpu-box:11434")
    assert base_url_of(OllamaEmbedder.from_settings(s, BuildContext())) == "http://gpu-box:11434"


async def test_ollama_behind_a_proxy_can_send_a_bearer_token() -> None:
    emb, server = make_ollama(api_key=KEY)
    await emb.embed(["x"])
    assert server.calls[0].headers["authorization"] == f"Bearer {KEY}"


# --- Cohere ----------------------------------------------------------------------------------------------------


async def test_cohere_sends_the_documented_request_with_the_input_type_of_the_use() -> None:
    emb, server = make_cohere()
    await emb.embed(["a document"], priority=Priority.INGEST)
    await emb.embed_query("a question")
    doc, query = server.calls
    assert doc.url.path == "/v2/embed" and doc.headers["authorization"] == f"Bearer {KEY}"
    assert body(doc) == {
        "model": "m",
        "texts": ["a document"],
        "input_type": "search_document",
        "embedding_types": ["float"],
    }
    assert body(query)["input_type"] == "search_query" and body(query)["texts"] == ["a question"]


async def test_cohere_options_are_merged_and_query_options_apply_to_queries_only() -> None:
    emb, server = make_cohere(
        options={"truncate": "END", "_params": {"a": "1"}}, query_options={"truncate": "START"}
    )
    await emb.embed(["a document"])
    await emb.embed_query("a question")
    assert [body(r)["truncate"] for r in server.calls] == ["END", "START"]
    assert all(r.url.params["a"] == "1" for r in server.calls)
    assert not any(k.startswith("_") for r in server.calls for k in body(r))


async def test_cohere_auth_header_option_names_the_header_and_sends_the_bare_key() -> None:
    emb, server = make_cohere(options={"_auth_header": "x-api-key"})
    await emb.embed(["x"])
    assert server.calls[0].headers["x-api-key"] == KEY and "authorization" not in server.calls[0].headers


async def test_cohere_never_sends_more_than_96_texts_in_one_request() -> None:
    emb, server = make_cohere(batch_size=256)
    vecs = await emb.embed([f"t{i}" for i in range(200)])
    assert len(vecs) == 200 and server.batch_sizes == [96, 96, 8]


async def test_cohere_splits_a_batch_the_server_calls_too_large() -> None:
    emb, server = make_cohere()
    server.failures = [413]
    assert len(await emb.embed(["a", "b", "c", "d"])) == 4
    assert server.batch_sizes == [2, 2]


@pytest.mark.parametrize(
    "response",
    [
        {"json": {}},
        {"json": []},
        {"json": {"embeddings": [[1.0] * DIM]}},  # v1 shape: a list, not a dict by type
        {"json": {"embeddings": {"int8": [[1, 2]]}}},  # the float type is missing
        {"json": {"embeddings": {"float": None}}},
        {"json": {"embeddings": {"float": []}}},
        {"content": b"not json"},
    ],
    ids=lambda r: str(r)[:50],
)
async def test_cohere_a_malformed_response_is_an_embedding_error(response: dict[str, Any]) -> None:
    emb, _ = make_cohere(canned(**response))
    with pytest.raises(EmbeddingError):
        await emb.embed(["x"])


def test_cohere_from_settings_needs_a_key_and_a_model_and_never_prints_the_key() -> None:
    with pytest.raises(ProviderError, match="AEGIS_KB_EMBED_API_KEY"):
        CohereEmbedder.from_settings(
            settings(embed_backend="cohere", embed_model="embed-v4.0"), BuildContext()
        )
    with pytest.raises(ProviderError, match=r"AEGIS_KB_EMBED_MODEL.*embed-v4\.0") as exc:
        CohereEmbedder.from_settings(settings(embed_backend="cohere", embed_api_key=KEY), BuildContext())
    assert KEY not in exc.value.detail and KEY not in str(exc.value)


def test_cohere_from_settings_uses_its_default_url_not_teis() -> None:
    ctx = BuildContext()
    s = settings(embed_backend="cohere", embed_api_key=KEY, embed_model="embed-v4.0", embed_dim=1536)
    emb = CohereEmbedder.from_settings(s, ctx)
    assert base_url_of(emb) == "https://api.cohere.com" and emb.dim == 1536 and ctx.closers == [emb.aclose]
    s = settings(
        embed_backend="cohere", embed_api_key=KEY, embed_model="m", embed_url="https://gw.example/cohere"
    )
    assert base_url_of(CohereEmbedder.from_settings(s, BuildContext())) == "https://gw.example/cohere"


@pytest.mark.parametrize("make", [make_openai, make_ollama, make_cohere])
async def test_a_failed_request_never_puts_the_key_in_the_error(make: Any) -> None:
    emb, server = make(api_key=KEY)
    server.failures = [401]
    with pytest.raises(EmbeddingError) as exc:
        await emb.embed(["x"])
    assert KEY not in exc.value.detail and KEY not in repr(exc.value)


# --- local (sentence-transformers) -----------------------------------------------------------------------------


@dataclass
class StubST:
    """Stands in for the sentence_transformers module, which is an optional extra that is not installed here."""

    loads: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    encodes: list[tuple[list[str], dict[str, Any]]] = field(default_factory=list)
    threads: list[int] = field(default_factory=list)
    active: int = 0
    peak: int = 0
    fail: Exception | None = None  # raised by encode
    load_error: Exception | None = None  # raised by the constructor

    class _Rows:
        def __init__(self, rows: list[list[float]]) -> None:
            self._rows = rows

        def tolist(self) -> list[list[float]]:
            return self._rows

    def module(self) -> ModuleType:
        stub = self

        class SentenceTransformer:
            def __init__(self, name: str, **kw: Any) -> None:
                if stub.load_error:
                    raise stub.load_error
                stub.loads.append((name, kw))

            def encode(self, sentences: list[str], **kw: Any) -> StubST._Rows:
                stub.encodes.append((list(sentences), kw))
                stub.threads.append(threading.get_ident())
                stub.active += 1
                stub.peak = max(stub.peak, stub.active)
                time.sleep(0.02)  # long enough for an unguarded second call to overlap
                stub.active -= 1
                if stub.fail:
                    raise stub.fail
                # distinct, un-normalised vectors: [length, 1, 0]
                return StubST._Rows([[float(len(s)), 1.0, 0.0] for s in sentences])

        mod = ModuleType("sentence_transformers")
        mod.SentenceTransformer = SentenceTransformer  # type: ignore[attr-defined]
        return mod


@pytest.fixture
def st(monkeypatch: pytest.MonkeyPatch) -> StubST:
    stub = StubST()
    monkeypatch.setitem(sys.modules, "sentence_transformers", stub.module())
    return stub


def local(**kw: Any) -> LocalEmbedder:
    kw.setdefault("version", 1)
    kw.setdefault("dim", 3)
    return LocalEmbedder("some/model", **kw)


async def test_local_loads_the_model_once_and_keeps_input_order_and_unit_length(st: StubST) -> None:
    emb = local()
    texts = ["a", "bbb", "cc"]
    vecs = await emb.embed(texts)
    assert vecs == [pytest.approx(l2_normalize([float(len(t)), 1.0, 0.0])) for t in texts]
    await emb.embed(["d"])
    await emb.embed_query("q")
    assert st.loads == [("some/model", {"device": None, "trust_remote_code": False})]


async def test_local_asks_the_library_to_normalise_and_encodes_in_batches(st: StubST) -> None:
    emb = local(batch_size=2)
    await emb.embed(["a", "b", "c", "d", "e"])
    assert [len(batch) for batch, _ in st.encodes] == [2, 2, 1]
    assert all(kw["normalize_embeddings"] is True for _, kw in st.encodes)


async def test_local_learns_the_dimension_from_the_first_answer_and_refuses_a_wrong_one(st: StubST) -> None:
    emb = local(dim=0)
    await emb.embed(["x"])
    assert emb.dim == 3
    # the stub always answers 3 numbers, so a configured 5 must be refused
    with pytest.raises(EmbeddingError, match="dim"):
        await local(dim=5).embed(["x"])


async def test_local_applies_the_query_template_to_queries_only(st: StubST) -> None:
    emb = local(query_template="query: {query}")
    await emb.embed(["doc"])
    await emb.embed_query("hi")
    assert [batch for batch, _ in st.encodes] == [["doc"], ["query: hi"]]


async def test_local_encodes_off_the_event_loop_thread(st: StubST) -> None:
    emb = local()
    await emb.embed(["x"])
    assert st.threads and st.threads[0] != threading.get_ident()


async def test_local_runs_one_encode_at_a_time(st: StubST) -> None:
    emb = local(batch_size=1)
    await asyncio.gather(*(emb.embed_query(f"q{i}") for i in range(6)), emb.embed(["a", "b", "c"]))
    assert len(st.encodes) == 9 and st.peak == 1


async def test_local_the_prompt_name_applies_to_queries_only(st: StubST) -> None:
    emb = local(options={"prompt_name": "query"})
    await emb.embed(["doc"])
    await emb.embed_query("hi")
    docs, query = (kw for _, kw in st.encodes)
    assert "prompt_name" not in docs and query["prompt_name"] == "query"


async def test_local_passes_the_device_and_trust_remote_code_to_the_loader(st: StubST) -> None:
    local(options={"device": "cuda:1", "trust_remote_code": True})
    assert st.loads[0][1] == {"device": "cuda:1", "trust_remote_code": True}


def test_local_refuses_an_option_it_does_not_know(st: StubST) -> None:
    with pytest.raises(
        ProviderError, match=r"unknown devcie.*accepts device, prompt_name, trust_remote_code"
    ):
        local(options={"devcie": "cpu"})
    assert st.loads == []  # nothing was loaded for a misspelled option


async def test_local_model_exceptions_become_embedding_errors(st: StubST) -> None:
    emb = local()
    st.fail = RuntimeError("CUDA out of memory")
    with pytest.raises(EmbeddingError, match="CUDA out of memory"):
        await emb.embed(["x"])
    st.fail = None
    assert len(await emb.embed(["x"])) == 1  # the lock was released: one failure does not wedge the embedder


async def test_local_a_model_that_cannot_be_loaded_is_a_start_up_error(st: StubST) -> None:
    st.load_error = OSError("no such model or directory")
    with pytest.raises(ProviderError, match=r"cannot load.*some/model.*no such model"):
        local()


def test_local_without_sentence_transformers_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # makes the import fail on any machine
    with pytest.raises(ProviderError, match=r"pip install 'aegis-kb\[local\]'"):
        local()


async def test_local_health_is_true_while_the_model_is_loaded(st: StubST) -> None:
    emb = local()
    assert await emb.health() is True
    await emb.aclose()
    await emb.aclose()  # safe twice
    assert await emb.health() is False
    with pytest.raises(EmbeddingError, match="closed"):
        await emb.embed(["x"])


async def test_local_from_settings_reads_the_embed_settings(st: StubST) -> None:
    s = settings(
        embed_backend="local",
        embed_model="BAAI/bge-small-en-v1.5",
        embed_dim=3,
        embed_batch_size=2,
        embed_options={"device": "cpu"},
    )
    ctx = BuildContext()
    emb = LocalEmbedder.from_settings(s, ctx)
    assert emb.model == "BAAI/bge-small-en-v1.5" and ctx.closers == [emb.aclose]
    assert st.loads == [("BAAI/bge-small-en-v1.5", {"device": "cpu", "trust_remote_code": False})]
    await emb.embed(["a", "b", "c"])
    assert [len(b) for b, _ in st.encodes] == [2, 1]
