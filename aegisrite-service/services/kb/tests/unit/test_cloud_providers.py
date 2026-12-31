"""The cloud model providers: Gemini embeddings, Amazon Bedrock embeddings and the Amazon Bedrock reranker.

None of these can be called from a test, so the request and response shapes are held three ways:

* Gemini is plain HTTPS. The shared embedder contract runs against it (``tests/contract/cases/embedder_gemini.py``);
  this file adds what a contract cannot say (task types, ``gemini-embedding-2``, the batch cap, options).
* Bedrock goes through boto3, which does its own HTTP. ``botocore.stub.Stubber`` pins the exact parameters handed to
  ``invoke_model`` and ``rerank`` and the mapping of every error code; and a small HTTP server on 127.0.0.1 stands in
  for the Bedrock endpoint (``_endpoint_url``) with fake static credentials, so the real SigV4-signed request is
  built by boto3, sent, parsed and retried by boto3 exactly as in production.
* ``FakeAws`` enforces the documented parameter rules (allowed fields, sizes, the 96-text and 1,000-source limits), so
  a request the real API would refuse fails here too.

The ``test_*_contract`` sections below hold Bedrock to the assertions of ``tests/contract/test_embedder_contract.py``
and ``test_reranker_contract.py``.
"""

from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote

import boto3
import httpx
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from aegis_kb import providers
from aegis_kb.config import Settings
from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError, Priority, RerankError
from aegis_kb.embedding.bedrock import BedrockEmbedder
from aegis_kb.embedding.fake import FakeEmbedder
from aegis_kb.embedding.gemini import GeminiEmbedder
from aegis_kb.embedding.rerank_bedrock import BedrockReranker
from aegis_kb.embedding.sparse import tokenize
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext
from tests.contract.cases.base import nosleep, unit_norm
from tests.fake_secrets import fake_api_key

KEY = fake_api_key("AIza-")
FAKE_KEY_ID = "AKIAFAKEFAKEFAKE0000"
FAKE_SECRET = "fake-aws-secret-key-for-tests-0123456789"
REGION = "us-east-1"
QUERY = "purge staging files older than two days"
TEXTS = [f"runbook {i}: purge staging files older than {i} days" for i in range(5)]
CANDIDATES = [
    "Kafka consumer lag keeps growing; check the loader",
    "Staging filesystem is full; purge staging files older than two days",
    "ORA-12899 value too large for column",
    "Purge old files from staging",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """Nothing of the developer's environment may change what these tests build, and no test may reach AWS."""
    for name in [n for n in os.environ if n.startswith(("AEGIS_KB_EMBED", "AEGIS_KB_RERANK"))]:
        monkeypatch.delenv(name)
    for name in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_REGION", "HTTP_PROXY", "HTTPS_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", FAKE_KEY_ID)
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", FAKE_SECRET)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")  # no instance-metadata lookup
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "no-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "no-credentials"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    # boto3 backs off between its own retries (up to seconds); the tests count attempts, not wait for them
    import botocore.endpoint

    monkeypatch.setattr(botocore.endpoint, "time", types.SimpleNamespace(sleep=lambda _s: None))


def settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)


# ======================================================================================================
# Gemini
# ======================================================================================================


class Wire:
    """An httpx transport that records requests and answers every one with ``reply(request)``."""

    def __init__(self, reply: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.reply = reply or self.vectors
        self.requests: list[httpx.Request] = []
        self.dim = 8

    def vectors(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        fake = FakeEmbedder(dim=self.dim)
        rows = [{"values": fake._vec(r["content"]["parts"][0]["text"])} for r in body["requests"]]
        return httpx.Response(200, json={"embeddings": rows})

    def client(self) -> httpx.AsyncClient:
        def handler(req: httpx.Request) -> httpx.Response:
            self.requests.append(req)
            return self.reply(req)

        return httpx.AsyncClient(base_url="http://gemini.test/v1beta", transport=httpx.MockTransport(handler))

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests]


def gemini(wire: Wire, **kw: Any) -> GeminiEmbedder:
    args: dict[str, Any] = {
        "api_key": KEY,
        "model": "gemini-embedding-001",
        "version": 1,
        "dim": 8,
        "client": wire.client(),
        "sleep": nosleep,
    }
    return GeminiEmbedder("http://gemini.test/v1beta", **{**args, **kw})


def gemini_settings(**kw: Any) -> Settings:
    return settings(embed_backend="gemini", embed_api_key=KEY, embed_model="gemini-embedding-001", **kw)


def test_the_registry_resolves_the_cloud_providers() -> None:
    assert providers.get("embedder", "gemini").load() == GeminiEmbedder.from_settings
    assert providers.get("embedder", "bedrock").load() == BedrockEmbedder.from_settings
    assert providers.get("reranker", "bedrock").load() == BedrockReranker.from_settings


async def test_gemini_sends_one_request_per_text_in_the_documented_shape() -> None:
    wire = Wire()
    emb = gemini(wire, model="models/gemini-embedding-001")  # the ``models/`` prefix is accepted
    vecs = await emb.embed(["alpha beta", "gamma"])
    assert [len(v) for v in vecs] == [8, 8] and all(unit_norm(v) for v in vecs)
    (req,) = wire.requests
    assert req.method == "POST" and req.url.path == "/v1beta/models/gemini-embedding-001:batchEmbedContents"
    assert req.headers["x-goog-api-key"] == KEY and "authorization" not in req.headers
    assert KEY not in str(req.url)
    assert wire.bodies()[0] == {
        "requests": [
            {
                "model": "models/gemini-embedding-001",
                "content": {"parts": [{"text": t}]},
                "taskType": "RETRIEVAL_DOCUMENT",
                "outputDimensionality": 8,
            }
            for t in ("alpha beta", "gamma")
        ]
    }


async def test_gemini_queries_use_the_query_task_type() -> None:
    wire = Wire()
    await gemini(wire).embed_query("a question")
    assert wire.bodies()[0]["requests"][0]["taskType"] == "RETRIEVAL_QUERY"


async def test_gemini_asks_for_a_size_only_when_one_is_configured() -> None:
    wire = Wire()
    await gemini(wire, dim=0).embed(["x"])
    assert "outputDimensionality" not in wire.bodies()[0]["requests"][0]
    wire = Wire()
    await gemini(wire, dim=8, options={"outputDimensionality": 8, "title": "Runbook"}).embed(["x"])
    sent = wire.bodies()[0]["requests"][0]
    assert sent["outputDimensionality"] == 8 and sent["title"] == "Runbook"  # other options ride along


async def test_gemini_an_explicit_size_in_the_options_wins_over_embed_dim() -> None:
    wire = Wire()
    wire.dim = 4
    await gemini(wire, dim=4, options={"outputDimensionality": 4}).embed(["x"])
    assert wire.bodies()[0]["requests"][0]["outputDimensionality"] == 4


async def test_gemini_query_options_are_merged_over_the_options_for_queries_only() -> None:
    wire = Wire()
    emb = gemini(wire, options={"title": "doc"}, query_options={"title": "query", "_params": {"alt": "json"}})
    await emb.embed(["d"])
    await emb.embed_query("q")
    doc, query = wire.bodies()
    assert doc["requests"][0]["title"] == "doc" and query["requests"][0]["title"] == "query"
    assert wire.requests[0].url.query == b"" and wire.requests[1].url.params["alt"] == "json"


async def test_gemini_embedding_2_puts_the_task_in_the_text_and_sends_no_task_type() -> None:
    wire = Wire()
    emb = gemini(wire, model="gemini-embedding-2")
    await emb.embed(["the document"])
    await emb.embed_query("the question")
    doc, query = (b["requests"][0] for b in wire.bodies())
    assert "taskType" not in doc and "taskType" not in query
    assert doc["content"]["parts"][0]["text"] == "title: none | text: the document"
    assert query["content"]["parts"][0]["text"] == "task: search result | query: the question"
    assert doc["model"] == "models/gemini-embedding-2"


async def test_gemini_task_mode_can_be_forced_either_way_or_switched_off() -> None:
    wire = Wire()
    await gemini(wire, model="gemini-embedding-2", options={"_task_mode": "task_type"}).embed(["x"])
    assert wire.bodies()[0]["requests"][0]["taskType"] == "RETRIEVAL_DOCUMENT"
    wire = Wire()
    await gemini(wire, options={"_task_mode": "prefix"}).embed(["x"])
    assert "taskType" not in wire.bodies()[0]["requests"][0]
    wire = Wire()
    await gemini(wire, options={"_task_mode": "none"}).embed_query("x")
    sent = wire.bodies()[0]["requests"][0]
    assert "taskType" not in sent and sent["content"]["parts"][0]["text"] == "x"


async def test_gemini_embed_config_nests_the_task_and_the_size() -> None:
    wire = Wire()
    emb = gemini(
        wire,
        options={"_embed_config": True, "embedContentConfig": {"autoTruncate": True}, "title": "T"},
    )
    await emb.embed(["x"])
    sent = wire.bodies()[0]["requests"][0]
    assert sent["embedContentConfig"] == {
        "autoTruncate": True,
        "taskType": "RETRIEVAL_DOCUMENT",
        "outputDimensionality": 8,
        "title": "T",
    }
    assert "taskType" not in sent and "outputDimensionality" not in sent and "title" not in sent
    assert "_embed_config" not in sent and "_embed_config" not in json.dumps(wire.bodies()[0])


async def test_gemini_underscore_options_are_never_sent() -> None:
    wire = Wire()
    emb = gemini(wire, options={"_auth_header": "x-goog-api-key", "_max_batch": 10, "_params": {"a": "b"}})
    await emb.embed(["x"])
    assert "_" not in "".join(k[0] for k in wire.bodies()[0]["requests"][0])
    assert wire.requests[0].url.params["a"] == "b"


async def test_gemini_auth_header_can_be_changed_and_gets_a_bearer_prefix_only_for_authorization() -> None:
    wire = Wire()
    await gemini(wire, options={"_auth_header": "Authorization"}).embed(["x"])
    assert (
        wire.requests[0].headers["authorization"] == f"Bearer {KEY}"
        and "x-goog-api-key" not in wire.requests[0].headers
    )
    wire = Wire()
    await gemini(wire, options={"_auth_header": "x-api-key"}).embed(["x"])
    assert wire.requests[0].headers["x-api-key"] == KEY


async def test_gemini_a_batch_never_exceeds_the_cap() -> None:
    wire = Wire()
    emb = gemini(wire, batch_size=256)  # Settings allows 256; the cap is lower
    vecs = await emb.embed([f"text {i}" for i in range(250)])
    assert len(vecs) == 250
    assert [len(b["requests"]) for b in wire.bodies()] == [100, 100, 50]


async def test_gemini_the_cap_is_an_option_and_never_raises_the_configured_batch_size() -> None:
    wire = Wire()
    await gemini(wire, batch_size=64, options={"_max_batch": 10}).embed([f"t{i}" for i in range(25)])
    assert [len(b["requests"]) for b in wire.bodies()] == [10, 10, 5]
    wire = Wire()
    await gemini(wire, batch_size=4, options={"_max_batch": 500}).embed([f"t{i}" for i in range(6)])
    assert [len(b["requests"]) for b in wire.bodies()] == [4, 2]


async def test_gemini_a_413_splits_the_batch() -> None:
    def reply(req: httpx.Request) -> httpx.Response:
        if len(json.loads(req.content)["requests"]) > 2:
            return httpx.Response(413)
        return wire.vectors(req)

    wire = Wire(reply)
    vecs = await gemini(wire).embed([f"t{i}" for i in range(5)])
    assert len(vecs) == 5
    wire = Wire(lambda _r: httpx.Response(413))
    with pytest.raises(EmbeddingError, match="too large"):
        await gemini(wire).embed(["one"])


@pytest.mark.parametrize(
    "answer",
    [
        {"embeddings": "nope"},
        {"embedding": {"values": [1.0]}},  # the single-request shape
        {"embeddings": [{"vals": [1.0]}]},
        {"embeddings": [{"values": [1.0]}] * 2},  # one too many
        {"embeddings": [{"values": ["x", 1.0]}]},
    ],
)
async def test_gemini_a_malformed_answer_is_an_embedding_error(answer: dict[str, Any]) -> None:
    wire = Wire(lambda _r: httpx.Response(200, json=answer))
    with pytest.raises(EmbeddingError):
        await gemini(wire).embed(["x"])
    wire = Wire(lambda _r: httpx.Response(200, content=b"<html>"))
    with pytest.raises(EmbeddingError, match="unexpected response"):
        await gemini(wire).embed(["x"])


async def test_gemini_the_key_never_appears_in_an_error() -> None:
    wire = Wire(lambda _r: httpx.Response(400, json={"error": {"message": f"bad key {KEY}"}}))
    with pytest.raises(EmbeddingError) as exc:
        await gemini(wire).embed(["x"])
    assert KEY not in str(exc.value) and KEY not in exc.value.detail and "***" in str(exc.value)
    wire = Wire(lambda _r: httpx.Response(503, json={"error": KEY}))
    with pytest.raises(EmbeddingError) as exc:
        await gemini(wire).embed(["x"])
    assert KEY not in str(exc.value)


def test_gemini_rejects_unknown_underscore_options_and_bad_values() -> None:
    wire = Wire()
    with pytest.raises(ProviderError, match=r"_nope.*the reserved keys are"):
        gemini(wire, options={"_nope": 1})
    with pytest.raises(ProviderError, match="EMBED_QUERY_OPTIONS"):
        gemini(wire, query_options={"_task_mode": "none"})  # client keys belong in EMBED_OPTIONS
    for bad in (0, -1, "10", True, 1.5):
        with pytest.raises(ProviderError, match="_max_batch"):
            gemini(wire, options={"_max_batch": bad})
    with pytest.raises(ProviderError, match="_task_mode"):
        gemini(wire, options={"_task_mode": "banana"})
    with pytest.raises(ProviderError, match="_embed_config"):
        gemini(wire, options={"_embed_config": "yes"})
    with pytest.raises(ProviderError, match="_params"):
        gemini(wire, options={"_params": "a=b"})
    with pytest.raises(ProviderError, match="_auth_header"):
        gemini(wire, options={"_auth_header": ""})
    with pytest.raises(ProviderError, match="EMBED_MODEL"):
        gemini(wire, model=" ")


def test_gemini_from_settings_needs_a_key_and_a_model_and_never_prints_the_key() -> None:
    with pytest.raises(ProviderError, match="AEGIS_KB_EMBED_API_KEY"):
        GeminiEmbedder.from_settings(
            settings(embed_backend="gemini", embed_model="gemini-embedding-001"), BuildContext()
        )
    with pytest.raises(ProviderError, match=r"AEGIS_KB_EMBED_MODEL.*gemini-embedding-001") as exc:
        GeminiEmbedder.from_settings(settings(embed_backend="gemini", embed_api_key=KEY), BuildContext())
    assert KEY not in exc.value.detail and KEY not in str(exc.value)


def test_gemini_from_settings_does_not_borrow_teis_model_or_url() -> None:
    # Settings defaults belong to TEI: bge-m3 on localhost:8081. They count only when the operator set them.
    s = settings(embed_backend="gemini", embed_api_key=KEY)
    assert "embed_model" not in s.model_fields_set and s.embed_model == "BAAI/bge-m3"
    with pytest.raises(ProviderError, match="AEGIS_KB_EMBED_MODEL"):
        GeminiEmbedder.from_settings(s, BuildContext())
    ctx = BuildContext()
    emb = GeminiEmbedder.from_settings(gemini_settings(), ctx)
    assert str(emb._http._client.base_url) == "https://generativelanguage.googleapis.com/v1beta/"
    assert ctx.closers == [emb.aclose] and emb.model == "gemini-embedding-001"
    custom = gemini_settings(embed_url="https://gw.example/gemini")
    assert str(GeminiEmbedder.from_settings(custom, BuildContext())._http._client.base_url).startswith(
        "https://gw.example/gemini"
    )
    # a model equal to TEI's default, set on purpose, counts as set
    chosen = settings(embed_backend="gemini", embed_api_key=KEY, embed_model="BAAI/bge-m3")
    assert GeminiEmbedder.from_settings(chosen, BuildContext()).model == "BAAI/bge-m3"


def test_gemini_embed_dim_is_zero_unless_the_operator_chose_one() -> None:
    assert GeminiEmbedder.from_settings(gemini_settings(), BuildContext()).dim == 0
    assert GeminiEmbedder.from_settings(gemini_settings(embed_dim=768), BuildContext()).dim == 768


async def test_gemini_from_settings_wires_options_key_and_cap() -> None:
    s = gemini_settings(
        embed_dim=768,
        embed_batch_size=256,
        embed_options={"title": "x", "_max_batch": 50},
        embed_query_options={"title": "q"},
    )
    emb = GeminiEmbedder.from_settings(s, BuildContext())
    wire = Wire()
    wire.dim = 768
    emb._http._client = wire.client()  # the wiring under test is what from_settings built, not the transport
    await emb.embed([f"t{i}" for i in range(60)])
    assert [len(b["requests"]) for b in wire.bodies()] == [50, 10]
    assert wire.requests[0].headers["x-goog-api-key"] == KEY
    assert wire.bodies()[0]["requests"][0]["outputDimensionality"] == 768
    await emb.aclose()


# ======================================================================================================
# A stand-in for the Bedrock endpoints
# ======================================================================================================

COHERE_INPUT_TYPES = {"search_document", "search_query", "classification", "clustering"}
COHERE_FIELDS = {"texts", "input_type", "embedding_types", "truncate", "output_dimension", "max_tokens"}
TITAN_V2_FIELDS = {"inputText", "dimensions", "normalize", "embeddingTypes"}
RERANK_FIELDS = {"queries", "sources", "rerankingConfiguration", "nextToken"}


@dataclass
class Seen:
    path: str
    headers: dict[str, str]
    body: dict[str, Any]


class FakeAws:
    """``bedrock-runtime`` (``/model/{id}/invoke``) and ``bedrock-agent-runtime`` (``/rerank``) on 127.0.0.1.

    It checks each request against the documented rules and answers in the documented shapes, in a different order
    from the one sent where the real API does. ``failures`` is a queue of ``(status, error code, message)`` answered
    before it behaves; ``wrong_dim`` makes every vector one element too long.
    """

    def __init__(self) -> None:
        self.dim = 16
        self.cohere_style = "list"
        self.failures: list[tuple[int, str, str]] = []
        self.wrong_dim = False
        self.delay = 0.0
        self.page_size: int | None = None  # rerank: answer this many results, then a nextToken
        self.scores: Callable[[str, str], float] = self.overlap
        self.calls: list[Seen] = []
        self.texts_seen: list[str] = []
        self.batch_sizes: list[int] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._lock = threading.Lock()
        self._vectors: dict[int, FakeEmbedder] = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length) or b"{}")
                seen = Seen(unquote(self.path), {k.lower(): v for k, v in self.headers.items()}, body)
                status, headers, payload = fake.handle(seen)
                raw = json.dumps(payload).encode()
                self.send_response(status)
                for k, v in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: object) -> None:
                return None

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    @staticmethod
    def overlap(query: str, text: str) -> float:
        q = set(tokenize(query))
        return len(q & set(tokenize(text))) / len(q) if q else 0.0

    def vec(self, text: str, dim: int) -> list[float]:
        v = self._vectors.setdefault(dim, FakeEmbedder(dim=dim))._vec(text)
        return [*v, 0.5] if self.wrong_dim else v

    # --- the server side -------------------------------------------------------------------------------
    def handle(self, seen: Seen) -> tuple[int, dict[str, str], Any]:
        with self._lock:
            self.calls.append(seen)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            failure = self.failures.pop(0) if self.failures else None
        try:
            if self.delay:
                time.sleep(self.delay)
            if failure:
                status, code, message = failure
                return status, {"X-Amzn-Errortype": code}, {"message": message}
            if seen.path == "/rerank":
                return self.rerank(seen.body)
            match = re.fullmatch(r"/model/(.+)/invoke", seen.path)
            if match:
                return self.invoke(match.group(1), seen.body)
            return 404, {"X-Amzn-Errortype": "ResourceNotFoundException"}, {"message": seen.path}
        finally:
            with self._lock:
                self.in_flight -= 1

    @staticmethod
    def invalid(message: str) -> tuple[int, dict[str, str], Any]:
        return 400, {"X-Amzn-Errortype": "ValidationException"}, {"message": message}

    def invoke(self, model: str, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        if model.startswith("amazon.titan-embed-text"):
            return self.titan(model, body)
        if model.startswith("cohere.embed"):
            return self.cohere(model, body)
        return 404, {"X-Amzn-Errortype": "ResourceNotFoundException"}, {"message": f"model {model}"}

    def titan(self, model: str, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        allowed = TITAN_V2_FIELDS if "-v2" in model else {"inputText"}
        if set(body) - allowed or not isinstance(body.get("inputText"), str):
            return self.invalid(f"Malformed input request: fields {sorted(body)}, expected {sorted(allowed)}")
        dim = body.get("dimensions", self.dim)
        if "-v2" in model and dim not in (256, 512, 1024):
            return self.invalid("dimensions must be one of 256, 512, 1024")
        with self._lock:
            self.texts_seen.append(body["inputText"])
            self.batch_sizes.append(1)
        out: dict[str, Any] = {"embedding": self.vec(body["inputText"], dim), "inputTextTokenCount": 3}
        if "-v2" in model:
            out["embeddingsByType"] = {"float": out["embedding"]}
        return 200, {}, out

    def cohere(self, model: str, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        texts = body.get("texts")
        if set(body) - COHERE_FIELDS or not isinstance(texts, list) or not 1 <= len(texts) <= 96:
            return self.invalid("Malformed input request: texts must hold 1 to 96 strings")
        if body.get("input_type") not in COHERE_INPUT_TYPES:
            return self.invalid("input_type is required")
        dim = body.get("output_dimension", self.dim)
        if "output_dimension" in body and (model != "cohere.embed-v4:0" or dim not in (256, 512, 1024, 1536)):
            return self.invalid("output_dimension is not supported here")
        with self._lock:
            self.texts_seen.extend(texts)
            self.batch_sizes.append(len(texts))
        vectors = [self.vec(t, dim) for t in texts]
        if self.cohere_style == "list":
            return (
                200,
                {},
                {"id": "x", "embeddings": vectors, "response_type": "embeddings_floats", "texts": texts},
            )
        return (
            200,
            {},
            {
                "id": "x",
                "embeddings": {"float": vectors},
                "response_type": "embeddings_by_type",
                "texts": texts,
            },
        )

    def rerank(self, body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        try:
            if set(body) - RERANK_FIELDS:
                raise ValueError("unknown field")
            (query,) = body["queries"]
            assert query["type"] == "TEXT"
            text = query["textQuery"]["text"]
            sources = body["sources"]
            assert 1 <= len(sources) <= 1000
            docs = []
            for s in sources:
                assert s["type"] == "INLINE" and s["inlineDocumentSource"]["type"] == "TEXT"
                docs.append(s["inlineDocumentSource"]["textDocument"]["text"])
            cfg = body["rerankingConfiguration"]
            assert cfg["type"] == "BEDROCK_RERANKING_MODEL"
            inner = cfg["bedrockRerankingConfiguration"]
            assert inner["modelConfiguration"]["modelArn"].startswith("arn:")
            assert 1 <= inner["numberOfResults"] <= 1000
        except (KeyError, ValueError, AssertionError, TypeError, IndexError) as exc:
            return self.invalid(f"rerank request does not match the API: {type(exc).__name__}")
        with self._lock:
            if "nextToken" not in body:
                self.texts_seen.extend(docs)
                self.batch_sizes.append(len(docs))
        rows = [{"index": i, "relevanceScore": self.scores(text, d)} for i, d in enumerate(docs)]
        rows.sort(
            key=lambda r: -float(r["relevanceScore"])
        )  # the API answers best first, not in request order
        rows = rows[: inner["numberOfResults"]]
        out: dict[str, Any] = {}
        if self.page_size and "nextToken" not in body:
            out["nextToken"] = "page-2"
            out["results"] = rows[: self.page_size]
        elif self.page_size:
            out["results"] = rows[self.page_size :]
        else:
            out["results"] = rows
        return 200, {}, out


@pytest.fixture
def aws() -> Iterator[FakeAws]:
    fake = FakeAws()
    fake.start()
    yield fake
    fake.stop()


# ======================================================================================================
# The Bedrock embedder, held to the embedder contract
# ======================================================================================================


@dataclass(frozen=True)
class EmbCase:
    id: str
    model: str
    dim: int  # a size the model produces, so EMBED_DIM can be sent to it
    per_text: bool  # Titan answers one text per call
    cohere_style: str = "list"
    queries_differ: bool = False


EMB_CASES = [
    EmbCase("titan-v2", "amazon.titan-embed-text-v2:0", 256, per_text=True),
    EmbCase("titan-v1", "amazon.titan-embed-text-v1", 16, per_text=True),
    EmbCase(
        "cohere-v3",
        "cohere.embed-english-v3",
        16,
        per_text=False,
        cohere_style="by_type",
        queries_differ=True,
    ),
    EmbCase("cohere-v4", "cohere.embed-v4:0", 256, per_text=False, cohere_style="list", queries_differ=True),
]


@pytest.fixture(params=EMB_CASES, ids=lambda c: c.id)
def case(request: pytest.FixtureRequest) -> EmbCase:
    return request.param  # type: ignore[no-any-return]


def bedrock(
    case: EmbCase,
    aws: FakeAws,
    *,
    dim: int | None = None,
    batch: int = 64,
    template: str = "{query}",
    options: dict[str, Any] | None = None,
    **kw: Any,
) -> BedrockEmbedder:
    aws.dim, aws.cohere_style = case.dim, case.cohere_style
    return BedrockEmbedder(
        model=case.model,
        version=1,
        dim=case.dim if dim is None else dim,
        batch_size=batch,
        query_template=template,
        options={"_endpoint_url": aws.url, "_region": REGION, **(options or {})},
        **kw,
    )


def mode_of(seen: Seen) -> str | None:
    value = seen.body.get("input_type")
    return value if isinstance(value, str) else None


async def test_bedrock_vectors_have_the_configured_dimension_and_unit_length(
    case: EmbCase, aws: FakeAws
) -> None:
    emb = bedrock(case, aws)
    vecs = await emb.embed(TEXTS)
    assert len(vecs) == len(TEXTS)
    assert all(len(v) == case.dim and unit_norm(v) for v in vecs)
    assert emb.dim == case.dim and emb.model == case.model and emb.version >= 1


async def test_bedrock_order_is_preserved_across_batches(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws, batch=2)
    vecs = await emb.embed(TEXTS)
    expected = FakeEmbedder(dim=case.dim)
    for text, vec in zip(TEXTS, vecs, strict=True):
        assert vec == pytest.approx(expected._vec(text), abs=1e-6), text
    assert sorted(aws.texts_seen) == sorted(TEXTS)  # every text sent once
    if case.per_text:
        assert aws.batch_sizes == [1] * 5  # Titan takes one text per call, so the texts run concurrently
    else:
        assert aws.texts_seen == TEXTS and aws.batch_sizes == [2, 2, 1]


async def test_bedrock_an_empty_list_costs_no_request(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws)
    assert await emb.embed([]) == []
    assert aws.calls == []


async def test_bedrock_the_query_template_applies_to_queries_only(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws, template="Instruct: find runbooks\nQuery: {query}")
    await emb.embed(["a document"])
    await emb.embed_query("502 bad gateway")
    assert aws.texts_seen == ["a document", "Instruct: find runbooks\nQuery: 502 bad gateway"]


async def test_bedrock_queries_use_the_query_mode_when_the_provider_has_one(
    case: EmbCase, aws: FakeAws
) -> None:
    emb = bedrock(case, aws)
    await emb.embed(["a document"], priority=Priority.INGEST)
    await emb.embed_query("a question")
    doc_mode, query_mode = (mode_of(c) for c in aws.calls)
    if case.queries_differ:
        assert (doc_mode, query_mode) == ("search_document", "search_query")
    else:
        assert doc_mode == query_mode is None


async def test_bedrock_dimension_zero_is_learned_from_the_first_answer(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws, dim=0)
    assert emb.dim == 0
    vec = await emb.embed_query("anything")
    assert len(vec) == case.dim and emb.dim == case.dim
    assert len((await emb.embed(["more"]))[0]) == case.dim
    assert all(
        "dimensions" not in c.body and "output_dimension" not in c.body for c in aws.calls
    )  # not asked for


async def test_bedrock_a_wrong_dimension_is_refused(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws)
    aws.wrong_dim = True
    with pytest.raises(EmbeddingError, match="dim"):
        await emb.embed(["x"])


async def test_bedrock_a_transient_failure_is_retried(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws)  # three attempts by default, made by boto3
    aws.failures = [(503, "ServiceUnavailableException", "busy"), (429, "ThrottlingException", "slow down")]
    vecs = await emb.embed(["x"])
    assert len(vecs) == 1 and len(aws.calls) == 3


async def test_bedrock_a_bad_request_is_not_retried(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws)
    aws.failures = [(403, "AccessDeniedException", "not authorized")]
    with pytest.raises(EmbeddingError, match="denied access"):
        await emb.embed(["x"])
    assert len(aws.calls) == 1
    aws.failures = [(400, "ValidationException", "input is too long")]
    with pytest.raises(EmbeddingError, match=r"rejected the request \(ValidationException, HTTP 400\)"):
        await emb.embed(["x"])
    assert len(aws.calls) == 2


async def test_bedrock_a_dead_endpoint_opens_the_circuit_and_fails_fast(case: EmbCase, aws: FakeAws) -> None:
    # boto3 makes the retries inside one call, so the breaker counts calls that failed after them: 5 in 60 s
    emb = bedrock(case, aws, options={"_max_attempts": 1})
    aws.failures = [(503, "ServiceUnavailableException", "down")] * 100
    for _ in range(5):
        with pytest.raises(EmbeddingError):
            await emb.embed(["x"])
    seen = len(aws.calls)
    assert emb.breaker.state == "open"
    with pytest.raises(EmbeddingError, match="circuit"):
        await emb.embed(["x"])
    assert len(aws.calls) == seen  # the open circuit made no request


async def test_bedrock_a_request_we_built_wrongly_does_not_trip_the_breaker(
    case: EmbCase, aws: FakeAws
) -> None:
    emb = bedrock(case, aws, options={"_max_attempts": 1})
    aws.failures = [(400, "ValidationException", "bad")] * 20
    for _ in range(10):
        with pytest.raises(EmbeddingError):
            await emb.embed(["x"])
    assert emb.breaker.state == "closed" and len(aws.calls) == 10


async def test_bedrock_close_is_safe_to_call_twice(case: EmbCase, aws: FakeAws) -> None:
    emb = bedrock(case, aws)
    await emb.embed(["x"])
    await emb.aclose()
    await emb.aclose()


# --- what the contract cannot say: the real signed request -------------------------------------------------


async def test_bedrock_titan_v2_sends_a_signed_invoke_model_request(aws: FakeAws) -> None:
    case = EMB_CASES[0]
    emb = bedrock(case, aws, options={"normalize": False})
    await emb.embed(["alpha beta"])
    (call,) = aws.calls
    assert call.path == "/model/amazon.titan-embed-text-v2:0/invoke"
    assert call.body == {"inputText": "alpha beta", "dimensions": 256, "normalize": False}
    h = call.headers
    assert h["content-type"] == "application/json" and h["accept"] == "application/json"
    assert re.fullmatch(
        rf"AWS4-HMAC-SHA256 Credential={FAKE_KEY_ID}/\d{{8}}/{REGION}/bedrock/aws4_request, "
        r"SignedHeaders=[a-z0-9;-]+, Signature=[0-9a-f]{64}",
        h["authorization"],
    ), h["authorization"]
    assert re.fullmatch(r"\d{8}T\d{6}Z", h["x-amz-date"])
    assert "aegis-kb" in h["user-agent"]
    blob = json.dumps(call.headers) + json.dumps(call.body)
    assert FAKE_SECRET not in blob  # the secret signs the request and is never sent


async def test_bedrock_titan_v1_sends_the_text_only(aws: FakeAws) -> None:
    case = EMB_CASES[1]
    await bedrock(case, aws, dim=0).embed(["alpha"])
    assert aws.calls[0].path == "/model/amazon.titan-embed-text-v1/invoke"
    assert aws.calls[0].body == {"inputText": "alpha"}


@pytest.mark.parametrize("style", ["list", "by_type"])
@pytest.mark.parametrize("case", EMB_CASES[2:], ids=lambda c: c.id)
async def test_bedrock_cohere_reads_both_documented_response_shapes(
    case: EmbCase, style: str, aws: FakeAws
) -> None:
    emb = bedrock(case, aws)
    aws.cohere_style = style
    vecs = await emb.embed(TEXTS[:2])  # bedrock() resets the style, so it is set after
    assert len(vecs) == 2 and all(len(v) == case.dim for v in vecs)
    body = aws.calls[0].body
    assert body["texts"] == TEXTS[:2] and body["input_type"] == "search_document"
    assert body["embedding_types"] == ["float"]
    assert aws.calls[0].path == f"/model/{case.model}/invoke"


async def test_bedrock_cohere_v4_asks_for_the_configured_size_and_v3_does_not(aws: FakeAws) -> None:
    await bedrock(EMB_CASES[3], aws).embed(["x"])
    assert aws.calls[0].body["output_dimension"] == 256
    await bedrock(EMB_CASES[2], aws).embed(["x"])  # v3 vectors have a fixed size: nothing to ask for
    assert "output_dimension" not in aws.calls[1].body


async def test_bedrock_cohere_batches_never_exceed_96_texts(aws: FakeAws) -> None:
    emb = bedrock(EMB_CASES[3], aws, batch=256)
    vecs = await emb.embed([f"t{i}" for i in range(200)])
    assert len(vecs) == 200 and aws.batch_sizes == [96, 96, 8]


async def test_bedrock_titan_calls_run_concurrently_up_to_the_configured_bound(aws: FakeAws) -> None:
    aws.delay = 0.05
    emb = bedrock(EMB_CASES[0], aws, options={"_concurrency": 3})
    vecs = await emb.embed([f"t{i}" for i in range(12)])
    assert len(vecs) == 12 and aws.max_in_flight == 3


async def test_bedrock_query_options_are_merged_over_the_options_for_queries(aws: FakeAws) -> None:
    emb = bedrock(EMB_CASES[3], aws, options={"truncate": "RIGHT"}, query_options={"truncate": "LEFT"})
    await emb.embed(["d"])
    await emb.embed_query("q")
    assert [c.body["truncate"] for c in aws.calls] == ["RIGHT", "LEFT"]


async def test_bedrock_the_inference_profile_and_arn_forms_of_a_model_id_are_accepted(aws: FakeAws) -> None:
    aws.cohere_style = "list"
    emb = BedrockEmbedder(
        model="us.cohere.embed-v4:0",
        version=1,
        dim=0,
        options={"_endpoint_url": aws.url, "_region": REGION},
    )
    # the fake serves ``cohere.embed...``; a profile id goes to Bedrock unchanged and is refused here by the fake
    with pytest.raises(EmbeddingError, match="ResourceNotFoundException"):
        await emb.embed(["x"])
    assert aws.calls[0].path == "/model/us.cohere.embed-v4:0/invoke"


# --- errors through the real client -------------------------------------------------------------------------


async def test_bedrock_throttling_is_retried_by_boto3_then_reported_with_what_to_do(aws: FakeAws) -> None:
    emb = bedrock(EMB_CASES[3], aws, options={"_max_attempts": 2})
    aws.failures = [(429, "ThrottlingException", "Too many requests")] * 5
    with pytest.raises(
        EmbeddingError, match=r"throttled the request \(ThrottlingException\).*EMBED_INGEST_CONCURRENCY"
    ):
        await emb.embed(["x"])
    assert len(aws.calls) == 2  # _max_attempts is the total, made by boto3


async def test_bedrock_the_attempts_option_is_the_total_number_of_requests(aws: FakeAws) -> None:
    emb = bedrock(EMB_CASES[3], aws, options={"_max_attempts": 4})
    aws.failures = [(503, "ServiceUnavailableException", "x")] * 10
    with pytest.raises(EmbeddingError):
        await emb.embed(["x"])
    assert len(aws.calls) == 4


async def test_bedrock_an_error_message_never_holds_credentials(aws: FakeAws) -> None:
    emb = bedrock(EMB_CASES[3], aws)
    leaked = f"The security token for {FAKE_KEY_ID} is invalid"
    aws.failures = [(403, "UnrecognizedClientException", leaked)]
    with pytest.raises(EmbeddingError) as exc:
        await emb.embed(["x"])
    text = f"{exc.value} {exc.value.detail}"
    assert FAKE_KEY_ID not in text and "***" in text


async def test_bedrock_missing_credentials_are_reported_without_a_request(
    aws: FakeAws, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    emb = bedrock(EMB_CASES[0], aws)
    with pytest.raises(EmbeddingError, match="no usable AWS credentials"):
        await emb.embed(["x"])
    assert aws.calls == []


async def test_bedrock_an_unreachable_endpoint_is_an_embedding_error() -> None:
    emb = BedrockEmbedder(
        model="amazon.titan-embed-text-v2:0",
        version=1,
        dim=0,
        options={
            "_endpoint_url": "http://127.0.0.1:9",
            "_region": REGION,
            "_max_attempts": 1,
            "_timeout_s": 1,
        },
    )
    with pytest.raises(EmbeddingError, match="could not reach Bedrock"):
        await emb.embed(["x"])
    assert emb.breaker.state == "closed"  # one failure of five


async def test_bedrock_a_body_that_is_not_json_is_an_embedding_error() -> None:
    client = boto3.client("bedrock-runtime", region_name=REGION)
    with Stubber(client) as stub:
        raw = b"<html>"
        stub.add_response(
            "invoke_model", {"body": StreamingBody(io.BytesIO(raw), len(raw)), "contentType": "text/html"}
        )
        emb = BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=0, client=client)
        with pytest.raises(EmbeddingError, match="not JSON"):
            await emb.embed(["x"])


# --- the exact parameters, and every error code, with the stubbed client --------------------------------------


class JsonBody:
    """Matches an ``invoke_model`` body string by what it says, not by key order or spacing."""

    def __init__(self, expected: Any) -> None:
        self.expected = expected

    def __eq__(self, other: object) -> bool:
        return isinstance(other, str) and json.loads(other) == self.expected

    def __repr__(self) -> str:
        return f"JsonBody({self.expected!r})"


def answer(payload: Any) -> dict[str, Any]:
    raw = json.dumps(payload).encode()
    return {"body": StreamingBody(io.BytesIO(raw), len(raw)), "contentType": "application/json"}


def invoke_params(model: str, body: Any) -> dict[str, Any]:
    return {
        "modelId": model,
        "body": JsonBody(body),
        "contentType": "application/json",
        "accept": "application/json",
    }


def runtime_client() -> Any:
    return boto3.client(
        "bedrock-runtime", region_name=REGION, aws_access_key_id="x", aws_secret_access_key="y"
    )


async def test_stubbed_titan_v2_parameters() -> None:
    client = runtime_client()
    with Stubber(client) as stub:
        stub.add_response(
            "invoke_model",
            answer({"embedding": [3.0, 4.0], "inputTextTokenCount": 2}),
            invoke_params("amazon.titan-embed-text-v2:0", {"inputText": "hello", "dimensions": 512}),
        )
        emb = BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=512, client=client)
        with pytest.raises(EmbeddingError, match="expected 512-dim"):
            await emb.embed(
                ["hello"]
            )  # the call matched the stubbed parameters; the 2-number answer is refused
        stub.assert_no_pending_responses()


async def test_stubbed_titan_v2_options_and_normalisation() -> None:
    client = runtime_client()
    with Stubber(client) as stub:
        stub.add_response(
            "invoke_model",
            answer({"embedding": [3.0, 4.0], "inputTextTokenCount": 2}),
            invoke_params("amazon.titan-embed-text-v2:0", {"inputText": "hello", "normalize": False}),
        )
        emb = BedrockEmbedder(
            model="amazon.titan-embed-text-v2:0",
            version=1,
            dim=0,
            options={"normalize": False},
            client=client,
        )
        (vec,) = await emb.embed(["hello"])
        assert vec == pytest.approx([0.6, 0.8]) and emb.dim == 2  # we normalise even when Titan did not
        stub.assert_no_pending_responses()


async def test_stubbed_cohere_parameters_for_documents_and_queries() -> None:
    client = runtime_client()
    with Stubber(client) as stub:
        stub.add_response(
            "invoke_model",
            answer(
                {
                    "embeddings": {"float": [[1.0, 0.0], [0.0, 1.0]]},
                    "id": "a",
                    "response_type": "embeddings_by_type",
                }
            ),
            invoke_params(
                "cohere.embed-english-v3",
                {"texts": ["a", "b"], "input_type": "search_document", "embedding_types": ["float"]},
            ),
        )
        stub.add_response(
            "invoke_model",
            answer({"embeddings": [[1.0, 1.0]], "id": "b", "response_type": "embeddings_floats"}),
            invoke_params(
                "cohere.embed-english-v3",
                {
                    "texts": ["q"],
                    "input_type": "search_query",
                    "embedding_types": ["float"],
                    "truncate": "END",
                },
            ),
        )
        emb = BedrockEmbedder(
            model="cohere.embed-english-v3",
            version=1,
            dim=0,
            query_options={"truncate": "END"},
            client=client,
        )
        assert await emb.embed(["a", "b"]) == [[1.0, 0.0], [0.0, 1.0]]
        assert await emb.embed_query("q") == pytest.approx([2**-0.5, 2**-0.5])
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    ("code", "status", "text", "transient"),
    [
        ("ThrottlingException", 429, "throttled the request", True),
        ("ServiceQuotaExceededException", 400, "throttled the request", True),
        ("ModelNotReadyException", 429, "throttled the request", True),
        ("ModelTimeoutException", 408, "tried again later", True),
        ("ServiceUnavailableException", 503, "tried again later", True),
        ("InternalServerException", 500, "tried again later", True),
        ("ModelErrorException", 424, "tried again later", True),
        ("AccessDeniedException", 403, "denied access", False),
        ("ExpiredTokenException", 403, "denied access", False),
        ("ResourceNotFoundException", 404, "does not know", False),
        ("ValidationException", 400, "rejected the request", False),
        ("SomethingNewException", 400, "rejected the request", False),
    ],
)
async def test_stubbed_error_codes_map_to_an_embedding_error(
    code: str, status: int, text: str, transient: bool
) -> None:
    client = runtime_client()
    breaker = CircuitBreaker(failures=1)
    with Stubber(client) as stub:
        stub.add_client_error(
            "invoke_model", service_error_code=code, service_message="details", http_status_code=status
        )
        emb = BedrockEmbedder(
            model="amazon.titan-embed-text-v2:0", version=1, dim=0, client=client, breaker=breaker
        )
        with pytest.raises(EmbeddingError, match=text) as exc:
            await emb.embed(["x"])
    assert str(exc.value)  # never empty
    assert breaker.state == ("open" if transient else "closed")


async def test_stubbed_access_denied_says_how_to_fix_it() -> None:
    client = runtime_client()
    with Stubber(client) as stub:
        stub.add_client_error(
            "invoke_model", service_error_code="AccessDeniedException", service_message="no"
        )
        emb = BedrockEmbedder(model="cohere.embed-v4:0", version=1, dim=0, client=client)
        with pytest.raises(EmbeddingError) as exc:
            await emb.embed(["x"])
    assert "bedrock:InvokeModel" in str(exc.value) and "cohere.embed-v4:0 in us-east-1" in str(exc.value)
    assert "enabled for this account" in str(exc.value)


async def test_stubbed_unexpected_answers_are_embedding_errors() -> None:
    client = runtime_client()
    with Stubber(client) as stub:
        stub.add_response("invoke_model", answer({"embeddingsByType": {"binary": [1, 0]}}))
        stub.add_response("invoke_model", answer({"vectors": []}))
        titan = BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=0, client=client)
        with pytest.raises(EmbeddingError, match="want {'embedding'"):
            await titan.embed(["x"])
        cohere = BedrockEmbedder(model="cohere.embed-v4:0", version=1, dim=0, client=client)
        with pytest.raises(EmbeddingError, match="want {'embeddings'"):
            await cohere.embed(["x"])


# --- construction ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    ["amazon.titan-embed-image-v1", "amazon.nova-micro-v1:0", "cohere.command-r-v1:0", "BAAI/bge-m3", "x"],
)
def test_bedrock_unsupported_models_are_refused_with_the_list_of_those_that_work(model: str) -> None:
    with pytest.raises(
        ProviderError, match=r"not supported.*amazon\.titan-embed-text-v2:0.*cohere\.embed-v4:0"
    ):
        BedrockEmbedder(model=model, version=1, dim=0, client=object())


def test_bedrock_option_validation() -> None:
    def build(**kw: Any) -> BedrockEmbedder:
        return BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=0, client=object(), **kw)

    with pytest.raises(ProviderError, match=r"_nope.*the reserved keys are _region"):
        build(options={"_nope": 1})
    with pytest.raises(ProviderError, match="EMBED_QUERY_OPTIONS"):
        build(query_options={"_region": "eu-west-1"})
    for bad in (0, 11, "3", True, 2.5):
        with pytest.raises(ProviderError, match="_max_attempts"):
            build(options={"_max_attempts": bad})
    for bad in (0, -1, "10", True):
        with pytest.raises(ProviderError, match="_timeout_s"):
            build(options={"_timeout_s": bad})
    for bad in (0, "8", False):
        with pytest.raises(ProviderError, match="_concurrency"):
            build(options={"_concurrency": bad})
    for key in ("_region", "_profile", "_endpoint_url"):
        for bad in ("", " ", 3):
            with pytest.raises(ProviderError, match=key):
                build(options={key: bad})
    with pytest.raises(ProviderError, match="dimensions 768"):
        BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=768, client=object())
    with pytest.raises(ProviderError, match="output_dimension 384"):
        BedrockEmbedder(model="cohere.embed-v4:0", version=1, dim=384, client=object())
    with pytest.raises(ProviderError, match="takes no parameters besides the text"):
        BedrockEmbedder(
            model="amazon.titan-embed-text-v1", version=1, dim=0, options={"normalize": True}, client=object()
        )


def test_bedrock_options_are_accepted_for_every_documented_key() -> None:
    BedrockEmbedder(
        model="amazon.titan-embed-text-v2:0",
        version=1,
        dim=1024,
        options={
            "_region": "eu-west-1",
            "_endpoint_url": "https://vpce-1.bedrock-runtime.eu-west-1.vpce.amazonaws.com",
            "_max_attempts": 5,
            "_timeout_s": 20,
            "_concurrency": 4,
            "normalize": True,
        },
    )


def test_bedrock_a_missing_region_or_profile_is_a_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    with pytest.raises(ProviderError, match="no AWS region.*AWS_DEFAULT_REGION"):
        BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=0)
    with pytest.raises(ProviderError, match="profile 'nope' not found"):
        BedrockEmbedder(
            model="amazon.titan-embed-text-v2:0",
            version=1,
            dim=0,
            options={"_profile": "nope", "_region": REGION},
        )


def test_bedrock_the_region_comes_from_the_option_then_the_chain_then_aws_region(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def region(**options: Any) -> str | None:
        emb = BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=0, options=options)
        return emb._region

    assert region() == REGION  # AWS_DEFAULT_REGION
    assert region(_region="eu-west-1") == "eu-west-1"
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")  # set by EKS and Lambda, ignored by boto3 itself
    assert region() == "ap-south-1"
    assert region(_region="eu-west-1") == "eu-west-1"


def test_bedrock_the_client_is_built_from_the_options_without_touching_the_network() -> None:
    emb = BedrockEmbedder(
        model="amazon.titan-embed-text-v2:0",
        version=1,
        dim=0,
        timeout_s=30,
        options={
            "_endpoint_url": "http://127.0.0.1:9",
            "_region": "eu-west-1",
            "_max_attempts": 4,
            "_timeout_s": 7,
        },
    )
    config = emb._client.meta.config
    assert emb._client.meta.endpoint_url == "http://127.0.0.1:9" and emb._region == "eu-west-1"
    assert config.retries == {"total_max_attempts": 4, "mode": "standard"}
    assert config.read_timeout == 7 and config.connect_timeout == 5


def test_bedrock_from_settings_needs_the_model_and_does_not_borrow_teis() -> None:
    s = settings(embed_backend="bedrock")
    assert "embed_model" not in s.model_fields_set
    with pytest.raises(ProviderError, match=r"AEGIS_KB_EMBED_MODEL.*amazon\.titan-embed-text-v2:0"):
        BedrockEmbedder.from_settings(s, BuildContext())
    with pytest.raises(ProviderError, match="not supported"):
        # the TEI default model, set on purpose, counts as set and is refused as a Bedrock model
        BedrockEmbedder.from_settings(
            settings(embed_backend="bedrock", embed_model="BAAI/bge-m3"), BuildContext()
        )


def test_bedrock_from_settings_reads_the_embed_settings_and_registers_its_cleanup() -> None:
    ctx = BuildContext()
    s = settings(
        embed_backend="bedrock",
        embed_model="cohere.embed-v4:0",
        embed_batch_size=200,
        embed_timeout_s=12,
        embed_options={"_region": "eu-west-1", "truncate": "RIGHT"},
        embed_query_options={"truncate": "LEFT"},
    )
    assert s.embed_dim == 0  # not TEI's 1024: the model's own size is learned
    emb = BedrockEmbedder.from_settings(s, ctx)
    assert ctx.closers == [emb.aclose] and emb.model == "cohere.embed-v4:0" and emb.dim == 0
    assert emb._batch == 96 and emb._region == "eu-west-1"
    assert emb._doc_fields["truncate"] == "RIGHT" and emb._query_fields["truncate"] == "LEFT"
    assert emb._client.meta.config.read_timeout == 12


async def test_bedrock_from_settings_works_end_to_end(aws: FakeAws) -> None:
    s = settings(
        embed_backend="bedrock",
        embed_model="amazon.titan-embed-text-v2:0",
        embed_dim=256,
        embed_options={"_endpoint_url": aws.url},
    )
    emb = BedrockEmbedder.from_settings(s, BuildContext())
    aws.dim = 256
    vecs = await emb.embed(["alpha", "beta"])
    assert [len(v) for v in vecs] == [256, 256] and sorted(aws.texts_seen) == ["alpha", "beta"]
    assert aws.calls[0].body["dimensions"] == 256
    await emb.aclose()


async def test_bedrock_an_injected_client_is_not_closed_by_the_embedder() -> None:
    closed: list[bool] = []
    client = runtime_client()
    client.close = lambda: closed.append(True)
    emb = BedrockEmbedder(model="amazon.titan-embed-text-v2:0", version=1, dim=0, client=client)
    await emb.aclose()
    assert closed == []


# ======================================================================================================
# The Bedrock reranker, held to the reranker contract
# ======================================================================================================

MODEL = "cohere.rerank-v3-5:0"


class _ReplyClient:
    """A client that answers ``rerank`` with a fixed payload, for shapes the stubbed API model would refuse."""

    def __init__(self, payload: Any) -> None:
        self.payload = payload
        self.meta = types.SimpleNamespace(region_name=REGION)

    def rerank(self, **_: Any) -> Any:
        return self.payload


def reranker(
    aws: FakeAws, *, batch: int = 32, model: str = MODEL, options: dict[str, Any] | None = None, **kw: Any
) -> BedrockReranker:
    return BedrockReranker(
        model=model,
        batch_size=batch,
        options={"_endpoint_url": aws.url, "_region": REGION, **(options or {})},
        **kw,
    )


async def test_rerank_one_score_per_text_in_input_order(aws: FakeAws) -> None:
    scores = await reranker(aws).rerank(QUERY, CANDIDATES)
    assert len(scores) == len(CANDIDATES) and all(isinstance(s, float) for s in scores)
    assert scores == pytest.approx([aws.overlap(QUERY, t) for t in CANDIDATES], abs=1e-6)  # matched by index
    assert max(range(len(CANDIDATES)), key=scores.__getitem__) == 1


async def test_rerank_scores_are_between_zero_and_one(aws: FakeAws) -> None:
    aws.scores = lambda _q, t: {"a": 1.7, "b": -0.3, "c": 0.4}[t]
    assert await reranker(aws).rerank(QUERY, ["a", "b", "c"]) == [1.0, 0.0, 0.4]  # clamped


async def test_rerank_no_texts_costs_no_request(aws: FakeAws) -> None:
    assert await reranker(aws).rerank(QUERY, []) == []
    assert aws.calls == []


async def test_rerank_long_candidate_lists_are_split_into_batches(aws: FakeAws) -> None:
    texts = [f"{t} {i}" for i, t in enumerate(CANDIDATES * 2)]  # 8 texts
    scores = await reranker(aws, batch=3).rerank(QUERY, texts)
    assert len(scores) == 8 and aws.batch_sizes == [3, 3, 2]
    assert scores == pytest.approx([aws.overlap(QUERY, t) for t in texts], abs=1e-6)


async def test_rerank_a_server_error_raises_rerank_error_without_retry(aws: FakeAws) -> None:
    rr = reranker(aws)
    aws.failures = [(503, "ServiceUnavailableException", "down")] * 10
    with pytest.raises(RerankError, match="tried again later"):
        await rr.rerank(QUERY, CANDIDATES)
    assert len(aws.calls) == 1  # a slow reranker is not retried: retrying doubles the user's wait


async def test_rerank_the_attempts_option_allows_boto3_to_retry(aws: FakeAws) -> None:
    rr = reranker(aws, options={"_max_attempts": 3})
    aws.failures = [(429, "ThrottlingException", "x"), (503, "ServiceUnavailableException", "x")]
    assert len(await rr.rerank(QUERY, CANDIDATES)) == 4 and len(aws.calls) == 3


async def test_rerank_a_bad_request_raises_rerank_error_without_retry(aws: FakeAws) -> None:
    rr = reranker(aws, options={"_max_attempts": 3})
    aws.failures = [(403, "AccessDeniedException", "no")]
    with pytest.raises(RerankError, match=r"denied access.*bedrock:Rerank"):
        await rr.rerank(QUERY, CANDIDATES)
    assert len(aws.calls) == 1


async def test_rerank_throttling_names_the_quota(aws: FakeAws) -> None:
    aws.failures = [(429, "ThrottlingException", "x")]
    with pytest.raises(RerankError, match="10 requests per second"):
        await reranker(aws).rerank(QUERY, CANDIDATES)


async def test_rerank_close_is_safe_to_call_twice(aws: FakeAws) -> None:
    rr = reranker(aws)
    await rr.rerank(QUERY, CANDIDATES[:1])
    await rr.aclose()
    await rr.aclose()


async def test_rerank_the_breaker_opens_after_repeated_failures_and_health_reports_it(aws: FakeAws) -> None:
    rr = reranker(aws)
    assert await rr.health() is True and aws.calls == []  # health never calls the paid API
    aws.failures = [(503, "ServiceUnavailableException", "down")] * 100
    for _ in range(5):
        with pytest.raises(RerankError):
            await rr.rerank(QUERY, CANDIDATES)
    seen = len(aws.calls)
    assert await rr.health() is False and len(aws.calls) == seen
    with pytest.raises(RerankError, match="circuit"):
        await rr.rerank(QUERY, CANDIDATES)
    assert len(aws.calls) == seen


async def test_rerank_a_request_we_built_wrongly_does_not_trip_the_breaker(aws: FakeAws) -> None:
    rr = reranker(aws)
    aws.failures = [(400, "ValidationException", "bad")] * 20
    for _ in range(10):
        with pytest.raises(RerankError):
            await rr.rerank(QUERY, CANDIDATES)
    assert await rr.health() is True


# --- what the contract cannot say ------------------------------------------------------------------------------


async def test_rerank_sends_the_documented_signed_request(aws: FakeAws) -> None:
    await reranker(aws, options={"_max_text_chars": 12}).rerank("what is it", ["a" * 30, "short"])
    (call,) = aws.calls
    assert call.path == "/rerank"
    assert call.body == {
        "queries": [{"type": "TEXT", "textQuery": {"text": "what is it"}}],
        "sources": [
            {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": "a" * 12}}},
            {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": "short"}}},
        ],
        "rerankingConfiguration": {
            "type": "BEDROCK_RERANKING_MODEL",
            "bedrockRerankingConfiguration": {
                "modelConfiguration": {"modelArn": f"arn:aws:bedrock:{REGION}::foundation-model/{MODEL}"},
                "numberOfResults": 2,
            },
        },
    }
    h = call.headers
    assert re.fullmatch(
        rf"AWS4-HMAC-SHA256 Credential={FAKE_KEY_ID}/\d{{8}}/{REGION}/bedrock/aws4_request, "
        r"SignedHeaders=[a-z0-9;-]+, Signature=[0-9a-f]{64}",
        h["authorization"],
    )
    assert re.fullmatch(r"\d{8}T\d{6}Z", h["x-amz-date"]) and h["content-type"] == "application/json"
    assert FAKE_SECRET not in json.dumps(call.headers)


async def test_rerank_model_arn_forms(aws: FakeAws) -> None:
    await reranker(aws, model="amazon.rerank-v1:0", options={"_region": "us-west-2"}).rerank("q", ["a"])
    arn = "arn:aws:bedrock:us-west-2::foundation-model/amazon.rerank-v1:0"
    assert (
        aws.calls[0].body["rerankingConfiguration"]["bedrockRerankingConfiguration"]["modelConfiguration"][
            "modelArn"
        ]
        == arn
    )
    full = "arn:aws:bedrock:eu-central-1::foundation-model/cohere.rerank-v3-5:0"
    rr = reranker(aws, model=full)
    assert rr.model == full
    await rr.rerank("q", ["a"])
    sent = aws.calls[1].body["rerankingConfiguration"]["bedrockRerankingConfiguration"]["modelConfiguration"]
    assert sent["modelArn"] == full  # a full ARN is used exactly as given


@pytest.mark.parametrize(
    ("region", "partition"), [("us-east-1", "aws"), ("us-gov-west-1", "aws-us-gov"), ("cn-north-1", "aws-cn")]
)
def test_rerank_the_arn_partition_follows_the_region(region: str, partition: str) -> None:
    rr = BedrockReranker(model=MODEL, options={"_region": region, "_endpoint_url": "http://127.0.0.1:9"})
    assert rr._arn == f"arn:{partition}:bedrock:{region}::foundation-model/{MODEL}"


async def test_rerank_options_become_additional_model_request_fields(aws: FakeAws) -> None:
    rr = reranker(aws, options={"max_tokens_per_doc": 1024})
    await rr.rerank("q", ["a"])
    config = aws.calls[0].body["rerankingConfiguration"]["bedrockRerankingConfiguration"][
        "modelConfiguration"
    ]
    assert config["additionalModelRequestFields"] == {"max_tokens_per_doc": 1024}
    assert "_region" not in json.dumps(aws.calls[0].body) and "_endpoint_url" not in json.dumps(
        aws.calls[0].body
    )


async def test_rerank_a_candidate_the_api_leaves_out_scores_zero(aws: FakeAws) -> None:
    original = aws.rerank

    def drop_one(body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        status, headers, out = original(body)
        out["results"] = [r for r in out["results"] if r["index"] != 1]
        return status, headers, out

    aws.rerank = drop_one  # type: ignore[method-assign]
    scores = await reranker(aws).rerank(QUERY, CANDIDATES)
    assert scores[1] == 0.0 and scores[0] == pytest.approx(aws.overlap(QUERY, CANDIDATES[0]))


async def test_rerank_a_next_token_is_followed(aws: FakeAws) -> None:
    aws.page_size = 2
    scores = await reranker(aws).rerank(QUERY, CANDIDATES)
    assert scores == pytest.approx([aws.overlap(QUERY, t) for t in CANDIDATES])
    assert len(aws.calls) == 2 and aws.calls[1].body["nextToken"] == "page-2"
    assert aws.calls[1].body["queries"] == aws.calls[0].body["queries"]


async def test_rerank_pages_are_followed_a_bounded_number_of_times(aws: FakeAws) -> None:
    def endless(_body: dict[str, Any]) -> tuple[int, dict[str, str], Any]:
        return 200, {}, {"results": [], "nextToken": "again"}

    aws.rerank = endless  # type: ignore[method-assign]
    assert await reranker(aws).rerank(QUERY, CANDIDATES) == [0.0] * 4
    assert len(aws.calls) == 5


@pytest.mark.parametrize(
    "payload",
    [
        {"results": "nope"},
        {},
        {"results": [{"index": 9, "relevanceScore": 0.5}]},
        {"results": [{"index": -1, "relevanceScore": 0.5}]},
        {"results": [{"index": 0, "relevanceScore": "high"}]},
        {"results": [{"index": 0}]},
        {"results": [{"index": True, "relevanceScore": 0.5}]},
        {"results": [0.5]},
    ],
)
async def test_rerank_a_malformed_answer_is_a_rerank_error(payload: dict[str, Any]) -> None:
    rr = BedrockReranker(model=MODEL, client=_ReplyClient(payload))
    with pytest.raises(RerankError, match="invalid rerank response"):
        await rr.rerank("q", ["a"])


def agent_client() -> Any:
    return boto3.client(
        "bedrock-agent-runtime", region_name=REGION, aws_access_key_id="x", aws_secret_access_key="y"
    )


async def test_stubbed_rerank_parameters_and_response() -> None:
    client = agent_client()
    expected = {
        "queries": [{"type": "TEXT", "textQuery": {"text": "q"}}],
        "sources": [
            {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": t}}}
            for t in ("a", "b", "c")
        ],
        "rerankingConfiguration": {
            "type": "BEDROCK_RERANKING_MODEL",
            "bedrockRerankingConfiguration": {
                "modelConfiguration": {"modelArn": f"arn:aws:bedrock:{REGION}::foundation-model/{MODEL}"},
                "numberOfResults": 3,
            },
        },
    }
    with Stubber(client) as stub:
        stub.add_response(
            "rerank",
            {"results": [{"index": 2, "relevanceScore": 0.9}, {"index": 0, "relevanceScore": 0.2}]},
            expected,
        )
        rr = BedrockReranker(model=MODEL, client=client)
        assert await rr.rerank("q", ["a", "b", "c"]) == [0.2, 0.0, 0.9]
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    ("code", "status", "text", "transient"),
    [
        ("ThrottlingException", 429, "throttled the request", True),
        ("ServiceQuotaExceededException", 400, "throttled the request", True),
        ("InternalServerException", 500, "tried again later", True),
        ("BadGatewayException", 502, "tried again later", True),
        ("DependencyFailedException", 424, "tried again later", True),
        ("AccessDeniedException", 403, "denied access", False),
        ("ResourceNotFoundException", 404, "does not know", False),
        ("ValidationException", 400, "rejected the request", False),
        ("ConflictException", 409, "rejected the request", False),
    ],
)
async def test_stubbed_rerank_error_codes_map_to_a_rerank_error(
    code: str, status: int, text: str, transient: bool
) -> None:
    client = agent_client()
    breaker = CircuitBreaker(failures=1)
    with Stubber(client) as stub:
        stub.add_client_error(
            "rerank", service_error_code=code, service_message="details", http_status_code=status
        )
        rr = BedrockReranker(model=MODEL, client=client, breaker=breaker)
        with pytest.raises(RerankError, match=text):
            await rr.rerank("q", ["a"])
    assert breaker.state == ("open" if transient else "closed")


async def test_stubbed_rerank_error_names_the_model_and_region_and_hides_keys() -> None:
    client = agent_client()
    with Stubber(client) as stub:
        stub.add_client_error(
            "rerank",
            service_error_code="ResourceNotFoundException",
            service_message=f"no model for {FAKE_KEY_ID}",
            http_status_code=404,
        )
        rr = BedrockReranker(model="amazon.rerank-v1:0", client=client)
        with pytest.raises(RerankError) as exc:
            await rr.rerank("q", ["a"])
    assert f"amazon.rerank-v1:0 in {REGION}" in str(exc.value) and FAKE_KEY_ID not in str(exc.value)


def test_rerank_option_validation() -> None:
    def build(**kw: Any) -> BedrockReranker:
        return BedrockReranker(model=MODEL, client=_ReplyClient({}), **kw)

    with pytest.raises(ProviderError, match=r"_nope.*the reserved keys are .*_max_text_chars"):
        build(options={"_nope": 1})
    for bad in (0, "6000", True):
        with pytest.raises(ProviderError, match="_max_text_chars"):
            build(options={"_max_text_chars": bad})
    for bad in (0, 11, "1"):
        with pytest.raises(ProviderError, match="_max_attempts"):
            build(options={"_max_attempts": bad})
    with pytest.raises(ProviderError, match="RERANK_MODEL"):
        BedrockReranker(model="  ", client=_ReplyClient({}))
    with pytest.raises(ProviderError, match="_embed"):
        build(options={"_embed": 1})  # an embedder key is not a reranker key


def test_rerank_the_batch_size_never_exceeds_the_api_limit() -> None:
    assert BedrockReranker(model=MODEL, batch_size=5000, client=_ReplyClient({}))._batch == 1000


def test_rerank_without_a_region_a_model_id_is_refused_and_a_full_arn_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _ReplyClient({})
    client.meta = types.SimpleNamespace(region_name=None)
    with pytest.raises(ProviderError, match="no AWS region to build the model ARN"):
        BedrockReranker(model=MODEL, client=client)
    arn = "arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0"
    assert BedrockReranker(model=arn, client=client).model == arn


def test_rerank_from_settings_needs_the_model_and_does_not_borrow_teis() -> None:
    s = settings(rerank_backend="bedrock", rerank_enabled=True)
    assert "rerank_model" not in s.model_fields_set and s.rerank_model == "BAAI/bge-reranker-v2-m3"
    with pytest.raises(ProviderError, match=r"AEGIS_KB_RERANK_MODEL.*cohere\.rerank-v3-5:0"):
        BedrockReranker.from_settings(s, BuildContext())


def test_rerank_from_settings_reads_the_rerank_settings_and_registers_its_cleanup() -> None:
    ctx = BuildContext()
    s = settings(
        rerank_backend="bedrock",
        rerank_model=MODEL,
        rerank_batch_size=64,
        rerank_timeout_s=9,
        rerank_options={"_region": "eu-central-1", "max_tokens_per_doc": 512},
    )
    rr = BedrockReranker.from_settings(s, ctx)
    assert ctx.closers == [rr.aclose] and rr._batch == 64 and rr._region == "eu-central-1"
    assert rr._arn == f"arn:aws:bedrock:eu-central-1::foundation-model/{MODEL}"
    assert rr._extra == {"max_tokens_per_doc": 512}
    assert rr._client.meta.config.read_timeout == 9
    assert rr._client.meta.config.retries == {
        "total_max_attempts": 1,
        "mode": "standard",
    }  # no retry by default


async def test_rerank_from_settings_works_end_to_end(aws: FakeAws) -> None:
    s = settings(
        rerank_backend="bedrock",
        rerank_model=MODEL,
        rerank_options={"_endpoint_url": aws.url, "_region": REGION},
    )
    rr = BedrockReranker.from_settings(s, BuildContext())
    assert len(await rr.rerank(QUERY, CANDIDATES)) == 4
    await rr.aclose()


async def test_the_aws_secret_is_never_in_any_error_message(aws: FakeAws) -> None:
    messages: list[str] = []
    aws.failures = [(403, "AccessDeniedException", "denied")] * 3
    for fn in (
        lambda: bedrock(EMB_CASES[0], aws).embed(["x"]),
        lambda: bedrock(EMB_CASES[3], aws).embed(["x"]),
        lambda: reranker(aws).rerank("q", ["a"]),
    ):
        with pytest.raises((EmbeddingError, RerankError)) as exc:
            await fn()
        messages.append(f"{exc.value} {exc.value.detail}")
    assert not any(FAKE_SECRET in m or FAKE_KEY_ID in m for m in messages)
