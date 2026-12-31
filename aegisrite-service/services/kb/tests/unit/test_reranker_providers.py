"""The HTTP rerankers (Cohere, Jina, Voyage, generic) and the in-process CrossEncoder reranker.

The shared behaviour (ordering, batching, error mapping) is held by ``tests/contract/test_reranker_contract.py``;
this file covers what is specific to these providers: credentials, request options, score normalisation,
malformed answers, building from settings, and the local reranker against a stub of sentence-transformers.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
import time
import types
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from aegis_kb import providers
from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import RerankError
from aegis_kb.embedding.rerank_http import (
    HttpReranker,
    cohere_reranker,
    http_reranker,
    jina_reranker,
    sigmoid,
    voyage_reranker,
)
from aegis_kb.embedding.rerank_local import LocalReranker
from aegis_kb.errors import ProviderError
from aegis_kb.providers import BuildContext

KEY = "sk-very-secret-key"
QUERY = "purge staging"
TEXTS = ["a", "b", "c"]


def results(*scores: float | None, key: str = "results") -> dict[str, Any]:
    """An answer with one row per score, ``None`` leaving that document out."""
    return {key: [{"index": i, "relevance_score": s} for i, s in enumerate(scores) if s is not None]}


class Wire:
    """An httpx transport that records requests and answers with ``reply(request)`` (JSON for a dict or list)."""

    def __init__(self, reply: Callable[[httpx.Request], httpx.Response | Any] | Any) -> None:
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        out = self.reply(request) if callable(self.reply) else self.reply
        return out if isinstance(out, httpx.Response) else httpx.Response(200, json=out)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(base_url="http://model.test", transport=httpx.MockTransport(self.handler))

    @property
    def body(self) -> dict[str, Any]:
        return json.loads(self.requests[-1].content)  # type: ignore[no-any-return]


def reranker(wire: Wire, style: str = "cohere", **kw: Any) -> HttpReranker:
    kw.setdefault("model", "m")
    return HttpReranker("http://model.test", style=style, client=wire.client(), **kw)


def settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)


# --- credentials -------------------------------------------------------------------------------------------


async def test_the_key_is_sent_as_a_bearer_token_by_default() -> None:
    wire = Wire(results(0.5))
    await reranker(wire, api_key=KEY).rerank(QUERY, ["a"])
    assert wire.requests[0].headers["authorization"] == f"Bearer {KEY}"


async def test_a_named_header_carries_the_bare_key() -> None:
    wire = Wire(results(0.5))
    await reranker(wire, style="http", api_key=KEY, options={"_auth_header": "X-Api-Key"}).rerank(
        QUERY, ["a"]
    )
    headers = wire.requests[0].headers
    assert headers["x-api-key"] == KEY and "authorization" not in headers


async def test_naming_authorization_explicitly_still_sends_bearer() -> None:
    wire = Wire(results(0.5))
    await reranker(wire, api_key=KEY, options={"_auth_header": "authorization"}).rerank(QUERY, ["a"])
    assert wire.requests[0].headers["authorization"] == f"Bearer {KEY}"


async def test_no_key_sends_no_credential() -> None:
    wire = Wire(results(0.5))
    await reranker(wire, style="jina").rerank(QUERY, ["a"])
    assert "authorization" not in wire.requests[0].headers


async def test_a_credential_echoed_by_the_server_never_reaches_the_error() -> None:
    wire = Wire(lambda r: httpx.Response(401, text=f"invalid key {KEY}"))
    with pytest.raises(RerankError, match="401") as err:
        await reranker(wire, api_key=KEY).rerank(QUERY, ["a"])
    assert KEY not in str(err.value) and KEY not in repr(err.value)


# --- request body ------------------------------------------------------------------------------------------


async def test_underscore_options_are_not_sent_and_the_others_are_merged() -> None:
    wire = Wire(results(0.5))
    options = {"_normalize": "none", "_auth_header": "X-K", "return_documents": False, "truncation": True}
    await reranker(wire, options=options).rerank(QUERY, ["a"])
    assert wire.body == {
        "model": "m",
        "query": QUERY,
        "documents": ["a"],
        "top_n": 1,
        "return_documents": False,
        "truncation": True,
    }


async def test_options_may_change_provider_parameters_but_not_the_query_or_the_texts() -> None:
    wire = Wire(results(0.5))
    options = {"top_n": 99, "query": "hijacked", "documents": ["x"]}
    await reranker(wire, options=options).rerank(QUERY, ["a"])
    assert wire.body["top_n"] == 99 and wire.body["query"] == QUERY and wire.body["documents"] == ["a"]


@pytest.mark.parametrize(
    ("style", "path", "top_key"),
    [("cohere", "/v2/rerank", "top_n"), ("jina", "/v1/rerank", "top_n"), ("voyage", "/v1/rerank", "top_k")],
)
async def test_each_hosted_style_asks_for_every_document_back(style: str, path: str, top_key: str) -> None:
    wire = Wire(results(0.1, 0.2, key="data" if style == "voyage" else "results"))
    await reranker(wire, style=style).rerank(QUERY, ["a", "b"])
    assert wire.requests[0].url.path == path and wire.body[top_key] == 2


async def test_texts_are_cut_to_max_text_chars() -> None:
    wire = Wire(results(0.5))
    await reranker(wire, max_text_chars=5).rerank(QUERY, ["0123456789"])
    assert wire.body["documents"] == ["01234"]


async def test_the_path_option_is_honoured_with_or_without_a_slash() -> None:
    for path in ("/rerank", "rerank"):
        wire = Wire(results(0.5))
        await reranker(wire, style="jina", options={"_path": path}).rerank(QUERY, ["a"])
        assert wire.requests[0].url.path == "/rerank"


async def test_the_generic_style_sends_only_what_it_is_told_to() -> None:
    wire = Wire(results(0.5))
    await reranker(wire, style="http", model="").rerank(QUERY, ["a"])
    assert wire.requests[0].url.path == "/rerank"
    assert wire.body == {"query": QUERY, "documents": ["a"]}  # no model, no top_n


# --- response mapping and normalisation --------------------------------------------------------------------


async def test_the_generic_style_maps_every_field_and_accepts_a_bare_list() -> None:
    wire = Wire([{"i": 1, "s": 0.9}, {"i": 0, "s": 0.1}])  # the TEI shape: the body is the list
    options = {"_documents_field": "texts", "_results_field": "", "_index_field": "i", "_score_field": "s"}
    scores = await reranker(wire, style="http", options=options).rerank(QUERY, ["a", "b"])
    assert scores == [0.1, 0.9] and wire.body["texts"] == ["a", "b"]


async def test_a_document_the_server_left_out_scores_zero() -> None:
    wire = Wire(results(0.9, None, 0.4))
    assert await reranker(wire).rerank(QUERY, TEXTS) == [0.9, 0.0, 0.4]


async def test_a_missing_document_stays_zero_under_sigmoid() -> None:
    wire = Wire(results(0.0, None))
    scores = await reranker(wire, options={"_normalize": "sigmoid"}).rerank(QUERY, ["a", "b"])
    assert scores == [0.5, 0.0]


async def test_scores_are_clamped_to_zero_one() -> None:
    wire = Wire(results(1.7, -0.2, 3))
    assert await reranker(wire).rerank(QUERY, TEXTS) == [1.0, 0.0, 1.0]


async def test_sigmoid_squashes_logits_and_survives_extremes() -> None:
    wire = Wire(results(-2000, 0, 2000, 2.0))
    scores = await reranker(wire, options={"_normalize": "sigmoid"}).rerank(QUERY, list("abcd"))
    assert scores[0] == 0.0 and scores[1] == 0.5 and scores[2] == 1.0
    assert scores[3] == pytest.approx(sigmoid(2.0)) and 0.8 < scores[3] < 0.9


async def test_minmax_rescales_across_batches_not_within_each() -> None:
    answers = iter([results(2.0, 4.0), results(8.0)])
    wire = Wire(lambda r: next(answers))
    scores = await reranker(wire, batch_size=2, options={"_normalize": "minmax"}).rerank(QUERY, TEXTS)
    assert scores == pytest.approx([0.0, 1 / 3, 1.0])  # 8 in the second request stretches the first


async def test_minmax_of_equal_scores_is_neutral() -> None:
    wire = Wire(results(3.0, 3.0))
    assert await reranker(wire, options={"_normalize": "minmax"}).rerank(QUERY, ["a", "b"]) == [0.5, 0.5]


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"results": [{"index": 3, "relevance_score": 0.5}]}, id="index-too-large"),
        pytest.param({"results": [{"index": -1, "relevance_score": 0.5}]}, id="index-negative"),
        pytest.param({"results": [{"index": 0.0, "relevance_score": 0.5}]}, id="index-float"),
        pytest.param({"results": [{"index": "0", "relevance_score": 0.5}]}, id="index-string"),
        pytest.param({"results": [{"index": True, "relevance_score": 0.5}]}, id="index-bool"),
        pytest.param({"results": [{"relevance_score": 0.5}]}, id="index-missing"),
        pytest.param({"results": [{"index": 0}]}, id="score-missing"),
        pytest.param({"results": [{"index": 0, "relevance_score": "0.5"}]}, id="score-string"),
        pytest.param({"results": [{"index": 0, "relevance_score": None}]}, id="score-null"),
        pytest.param({"results": [{"index": 0, "relevance_score": True}]}, id="score-bool"),
        pytest.param({"results": [0.5]}, id="row-not-an-object"),
        pytest.param({"results": {"0": 0.5}}, id="results-not-a-list"),
        pytest.param({"data": []}, id="results-field-absent"),
        pytest.param([{"index": 0, "relevance_score": 0.5}], id="body-is-a-list"),
        pytest.param("ok", id="body-is-a-string"),
    ],
)
async def test_a_malformed_answer_is_a_rerank_error_never_a_crash(answer: Any) -> None:
    with pytest.raises(RerankError, match="invalid rerank response"):
        await reranker(Wire(answer)).rerank(QUERY, TEXTS[:1])


async def test_json_that_is_not_json_or_not_finite_is_a_rerank_error() -> None:
    for raw in (b"<html>gateway</html>", b'{"results": [{"index": 0, "relevance_score": NaN}]}'):
        wire = Wire(httpx.Response(200, content=raw))
        with pytest.raises(RerankError, match="invalid rerank response"):
            await reranker(wire).rerank(QUERY, TEXTS[:1])


async def test_a_bare_list_is_invalid_unless_results_field_is_empty() -> None:
    wire = Wire([{"index": 0, "relevance_score": 0.5}])
    assert await reranker(wire, style="http", options={"_results_field": ""}).rerank(QUERY, ["a"]) == [0.5]


async def test_413_says_the_request_was_too_large() -> None:
    wire = Wire(httpx.Response(413, json={"error": "too big"}))
    with pytest.raises(RerankError, match="rerank request too large"):
        await reranker(wire).rerank(QUERY, TEXTS)
    assert len(wire.requests) == 1  # the caller decides what to do; there is no retry


async def test_health_follows_the_circuit_breaker() -> None:
    wire = Wire(httpx.Response(503, json={}))
    rr = reranker(wire)
    assert await rr.health()
    for _ in range(5):
        with pytest.raises(RerankError):
            await rr.rerank(QUERY, ["a"])
    assert not await rr.health()


# --- configuration errors ----------------------------------------------------------------------------------


def test_construction_rejects_what_it_cannot_honour() -> None:
    with pytest.raises(ProviderError, match="unknown rerank style 'bogus'"):
        HttpReranker("http://x", style="bogus", model="m")
    with pytest.raises(ProviderError, match="_pth"):
        HttpReranker("http://x", style="http", model="m", options={"_pth": "/x"})
    with pytest.raises(ProviderError, match="_normalize must be one of"):
        HttpReranker("http://x", style="http", model="m", options={"_normalize": "softmax"})
    with pytest.raises(ProviderError, match="_path must be a non-empty string"):
        HttpReranker("http://x", style="http", model="m", options={"_path": 7})


# --- building from settings --------------------------------------------------------------------------------

HOSTED = [
    (cohere_reranker, "https://api.cohere.com", "rerank-v3.5"),
    (jina_reranker, "https://api.jina.ai", "jina-reranker-v2-base-multilingual"),
    (voyage_reranker, "https://api.voyageai.com", "rerank-2"),
]


def base_url(rr: HttpReranker) -> str:
    return str(rr._http._client.base_url).rstrip("/")


@pytest.mark.parametrize(("factory", "url", "example"), HOSTED, ids=["cohere", "jina", "voyage"])
async def test_a_hosted_style_defaults_to_its_own_service(factory: Any, url: str, example: str) -> None:
    ctx = BuildContext()
    rr = factory(settings(rerank_model="some-model", rerank_api_key=KEY), ctx)
    assert base_url(rr) == url and rr.model == "some-model"
    assert ctx.closers  # Services.aclose closes the client
    await rr.aclose()


@pytest.mark.parametrize(("factory", "url", "example"), HOSTED, ids=["cohere", "jina", "voyage"])
def test_a_hosted_style_refuses_the_tei_default_model(factory: Any, url: str, example: str) -> None:
    with pytest.raises(ProviderError) as err:
        factory(settings(rerank_api_key=KEY), BuildContext())
    assert f"{ENV_PREFIX}RERANK_MODEL" in str(err.value) and example in str(err.value)


@pytest.mark.parametrize("factory", [cohere_reranker, voyage_reranker], ids=["cohere", "voyage"])
def test_a_hosted_style_needs_a_key(factory: Any) -> None:
    with pytest.raises(ProviderError, match=f"{ENV_PREFIX}RERANK_API_KEY"):
        factory(settings(rerank_model="m"), BuildContext())


async def test_jina_needs_a_key_only_for_its_own_service() -> None:
    with pytest.raises(ProviderError, match=f"{ENV_PREFIX}RERANK_API_KEY"):
        jina_reranker(settings(rerank_model="m"), BuildContext())
    rr = jina_reranker(settings(rerank_model="m", rerank_url="http://infinity.internal:7997"), BuildContext())
    assert base_url(rr) == "http://infinity.internal:7997"
    await rr.aclose()


async def test_a_url_the_user_set_replaces_the_default() -> None:
    rr = cohere_reranker(
        settings(rerank_model="m", rerank_api_key=KEY, rerank_url="https://proxy.internal/cohere"),
        BuildContext(),
    )
    assert base_url(rr) == "https://proxy.internal/cohere"
    await rr.aclose()


async def test_settings_reach_the_reranker() -> None:
    rr = voyage_reranker(
        settings(
            rerank_model="rerank-2",
            rerank_api_key=KEY,
            rerank_batch_size=7,
            rerank_timeout_s=3.0,
            rerank_options={"_normalize": "sigmoid", "truncation": False},
        ),
        BuildContext(),
    )
    assert rr._batch == 7 and rr._normalize == "sigmoid" and rr._extra == {"truncation": False}
    assert rr._headers == {"Authorization": f"Bearer {KEY}"}
    await rr.aclose()


def test_the_generic_style_needs_a_url() -> None:
    with pytest.raises(ProviderError, match=f"{ENV_PREFIX}RERANK_URL"):
        http_reranker(settings(rerank_model="m"), BuildContext())


async def test_the_generic_style_sends_a_model_only_when_one_is_set() -> None:
    ctx = BuildContext()
    without = http_reranker(settings(rerank_url="http://rr.internal"), ctx)
    with_model = http_reranker(settings(rerank_url="http://rr.internal", rerank_model="bge"), ctx)
    assert without.model == "" and with_model.model == "bge" and len(ctx.closers) == 2
    await without.aclose()
    await with_model.aclose()


def test_a_key_never_appears_in_a_configuration_error() -> None:
    with pytest.raises(ProviderError) as err:
        cohere_reranker(settings(rerank_api_key=KEY), BuildContext())  # no model
    assert KEY not in str(err.value)


# --- the registry ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "factory"),
    [
        ("cohere", cohere_reranker),
        ("jina", jina_reranker),
        ("voyage", voyage_reranker),
        ("http", http_reranker),
    ],
)
def test_the_registry_resolves_each_http_reranker(name: str, factory: Any) -> None:
    prov = providers.get("reranker", name)
    assert prov.load() is factory and prov.installed and not prov.dev_only


async def test_the_registry_builds_a_reranker_from_the_environment_settings() -> None:
    s = settings(rerank_backend="cohere", rerank_model="rerank-v3.5", rerank_api_key=KEY)
    ctx = BuildContext()
    rr = await providers.build("reranker", s.rerank_backend, s, ctx)
    assert isinstance(rr, HttpReranker) and rr.model == "rerank-v3.5"
    await rr.aclose()


def test_the_local_reranker_is_registered_with_its_extra() -> None:
    prov = providers.get("reranker", "local")
    assert prov.load() == LocalReranker.from_settings and prov.extra == "local"
    if importlib.util.find_spec("sentence_transformers") is None:
        assert not prov.installed


@pytest.mark.skipif(
    importlib.util.find_spec("sentence_transformers") is not None, reason="the extra is installed"
)
async def test_building_the_local_reranker_without_the_extra_says_how_to_install_it() -> None:
    s = settings(rerank_backend="local")
    with pytest.raises(ProviderError, match=r"pip install 'aegis-kb\[local\]'"):
        await providers.build("reranker", "local", s, BuildContext())


# --- the local reranker, against a stub of sentence-transformers -------------------------------------------


@dataclass
class Script:
    """What the stub does on ``predict``; a plain object so that a lambda is not turned into a method."""

    score: Callable[[str, str], float] = lambda q, t: len(t) / 10
    delay: float = 0.0
    fail: Exception | None = None
    answer: Callable[[int], list[Any]] | None = None


class StubCrossEncoder:
    """Records how it is built and called."""

    instances: list[StubCrossEncoder] = []
    script = Script()

    def __init__(self, model: str, **kwargs: Any) -> None:
        self.model, self.kwargs = model, kwargs
        self.batches: list[list[list[str]]] = []
        self.threads: list[int] = []
        self.running = 0
        self.peak = 0
        self._guard = threading.Lock()
        StubCrossEncoder.instances.append(self)

    def predict(self, pairs: list[list[str]], **kwargs: Any) -> list[float]:
        with self._guard:
            self.running += 1
            self.peak = max(self.peak, self.running)
        try:
            self.batches.append(pairs)
            self.threads.append(threading.get_ident())
            time.sleep(self.script.delay)
            if self.script.fail is not None:
                raise self.script.fail
            if self.script.answer is not None:
                return self.script.answer(len(pairs))
            return [self.script.score(q, t) for q, t in pairs]
        finally:
            with self._guard:
                self.running -= 1


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> type[StubCrossEncoder]:
    module = types.ModuleType("sentence_transformers")
    module.CrossEncoder = StubCrossEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    monkeypatch.setattr(StubCrossEncoder, "instances", [])
    monkeypatch.setattr(StubCrossEncoder, "script", Script())
    return StubCrossEncoder


async def test_local_scores_come_back_in_input_order(stub: type[StubCrossEncoder]) -> None:
    rr = LocalReranker("m")
    assert await rr.rerank(QUERY, ["aaaa", "a", "aaa"]) == [0.4, 0.1, 0.3]
    assert stub.instances[0].batches == [[[QUERY, "aaaa"], [QUERY, "a"], [QUERY, "aaa"]]]


async def test_local_no_texts_costs_no_prediction(stub: type[StubCrossEncoder]) -> None:
    assert await LocalReranker("m").rerank(QUERY, []) == []
    assert stub.instances[0].batches == []


async def test_local_logits_are_squashed_as_a_whole_so_the_order_survives(
    stub: type[StubCrossEncoder],
) -> None:
    stub.script.answer = lambda n: [-3.0, 0.9, 2.0][:n]  # 0.9 is in range, 2.0 is not
    scores = await LocalReranker("m").rerank(QUERY, TEXTS)
    assert scores == pytest.approx([sigmoid(-3.0), sigmoid(0.9), sigmoid(2.0)])
    assert scores == sorted(scores) and all(0.0 < s < 1.0 for s in scores)


async def test_local_scores_already_in_range_are_left_alone(stub: type[StubCrossEncoder]) -> None:
    stub.script.answer = lambda n: [0.0, 0.25, 1.0][:n]
    assert await LocalReranker("m").rerank(QUERY, TEXTS) == [0.0, 0.25, 1.0]


async def test_local_long_lists_are_split_into_batches(stub: type[StubCrossEncoder]) -> None:
    rr = LocalReranker("m", batch_size=2)
    texts = ["a", "bb", "ccc", "dddd", "eeeee"]
    assert await rr.rerank(QUERY, texts) == pytest.approx([0.1, 0.2, 0.3, 0.4, 0.5])
    assert [len(b) for b in stub.instances[0].batches] == [2, 2, 1]


async def test_local_texts_are_cut_to_max_text_chars(stub: type[StubCrossEncoder]) -> None:
    await LocalReranker("m", max_text_chars=3).rerank(QUERY, ["0123456789"])
    assert stub.instances[0].batches[0] == [[QUERY, "012"]]


async def test_local_scoring_runs_off_the_event_loop_thread(stub: type[StubCrossEncoder]) -> None:
    await LocalReranker("m").rerank(QUERY, TEXTS)
    assert stub.instances[0].threads and threading.get_ident() not in stub.instances[0].threads


async def test_local_never_scores_two_batches_at_once(stub: type[StubCrossEncoder]) -> None:
    stub.script.delay = 0.02
    rr = LocalReranker("m", batch_size=1)
    await asyncio.gather(rr.rerank(QUERY, TEXTS), rr.rerank(QUERY, TEXTS))
    assert stub.instances[0].peak == 1 and len(stub.instances[0].batches) == 6


async def test_the_event_loop_stays_responsive_while_the_model_scores(stub: type[StubCrossEncoder]) -> None:
    stub.script.delay = 0.1
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    await LocalReranker("m").rerank(QUERY, ["a"])
    task.cancel()
    assert ticks >= 3  # a blocking predict() would have frozen the loop for the whole 0.1 s


@pytest.mark.parametrize(
    ("script", "message"),
    [
        pytest.param(
            Script(fail=RuntimeError("CUDA out of memory: secret text")),
            "failed .RuntimeError",
            id="model-error",
        ),
        pytest.param(Script(answer=lambda n: [0.5]), "invalid result", id="wrong-count"),
        pytest.param(Script(answer=lambda n: [float("nan")] * n), "invalid result", id="not-finite"),
        pytest.param(
            Script(answer=lambda n: [[0.1, 0.2]] * n), "failed .TypeError", id="two-scores-per-text"
        ),
    ],
)
async def test_local_model_failures_become_rerank_errors(
    stub: type[StubCrossEncoder], script: Script, message: str
) -> None:
    stub.script = script
    with pytest.raises(RerankError, match=message) as err:
        await LocalReranker("m").rerank(QUERY, TEXTS)
    assert "secret text" not in str(err.value)  # a model error may quote the input


async def test_local_a_failed_call_does_not_poison_the_next(stub: type[StubCrossEncoder]) -> None:
    rr = LocalReranker("m")
    stub.script.fail = RuntimeError("boom")
    with pytest.raises(RerankError):
        await rr.rerank(QUERY, TEXTS)
    stub.script.fail = None
    assert len(await rr.rerank(QUERY, TEXTS)) == 3


async def test_local_close_releases_the_model_and_is_safe_twice(stub: type[StubCrossEncoder]) -> None:
    rr = LocalReranker("m")
    assert await rr.health()
    await rr.aclose()
    await rr.aclose()
    assert not await rr.health()
    with pytest.raises(RerankError, match="closed"):
        await rr.rerank(QUERY, TEXTS)


def test_local_without_sentence_transformers_says_how_to_install_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)  # makes the import raise ImportError
    with pytest.raises(ProviderError, match=r"pip install 'aegis-kb\[local\]'"):
        LocalReranker("m")


def test_local_a_model_that_cannot_load_is_a_provider_error(
    stub: type[StubCrossEncoder], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(model: str, **kw: Any) -> None:
        raise OSError("no such model")

    monkeypatch.setattr(sys.modules["sentence_transformers"], "CrossEncoder", broken)
    with pytest.raises(ProviderError, match="cannot load reranker model 'nope'"):
        LocalReranker("nope")


def test_local_from_settings_passes_the_options_and_registers_cleanup(stub: type[StubCrossEncoder]) -> None:
    ctx = BuildContext()
    s = settings(
        rerank_model="BAAI/bge-reranker-v2-m3",
        rerank_batch_size=4,
        rerank_options={"device": "cuda:1", "max_length": 256, "trust_remote_code": True},
    )
    rr = LocalReranker.from_settings(s, ctx)
    assert stub.instances[0].model == "BAAI/bge-reranker-v2-m3"
    assert stub.instances[0].kwargs == {"device": "cuda:1", "max_length": 256, "trust_remote_code": True}
    assert rr._batch == 4 and ctx.closers


def test_local_remote_code_is_off_unless_asked_for(stub: type[StubCrossEncoder]) -> None:
    LocalReranker.from_settings(settings(), BuildContext())
    assert stub.instances[0].kwargs == {"trust_remote_code": False}


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"devise": "cpu"}, "unknown .*devise"),
        ({"device": 0}, "device must be a string"),
        ({"max_length": 0}, "max_length must be a positive integer"),
        ({"max_length": "512"}, "max_length must be a positive integer"),
        ({"trust_remote_code": "yes"}, "trust_remote_code must be true or false"),
    ],
)
def test_local_from_settings_rejects_bad_options(
    stub: type[StubCrossEncoder], options: dict[str, Any], message: str
) -> None:
    with pytest.raises(ProviderError, match=message):
        LocalReranker.from_settings(settings(rerank_options=options), BuildContext())
    assert stub.instances == []  # nothing is loaded for a configuration that is wrong
