"""Regressions for defects an independent review confirmed. Each test fails on the code as it was."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from aegis_kb import providers
from aegis_kb.cli import app
from aegis_kb.config import Settings, get_settings, mask_url, redact_options
from aegis_kb.doctor import run_doctor
from aegis_kb.embedding import CachedEmbedder, FakeEmbedder, InMemoryEmbeddingCache, TeiEmbedder, TeiReranker
from aegis_kb.embedding.base import EmbeddingError, RerankError
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.providers import registry
from aegis_kb.vectorstore import MemoryVectorStore
from tests.contract.cases.base import nosleep

runner = CliRunner()
LOCAL = {
    "env": "local",
    "vector_backend": "memory",
    "metadata_backend": "memory",
    "object_backend": "memory",
    "embed_backend": "fake",
    "auth_disabled": True,
}


def settings(**kw: Any) -> Settings:
    return Settings(**{**LOCAL, **kw})  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _registry() -> Iterator[None]:
    before = dict(registry._added)
    yield
    registry._added.clear()
    registry._added.update(before)


# ------------------------------------------------------------------------------- settings-check never prints a secret


def test_urls_are_masked_but_keep_their_host_and_user() -> None:
    assert mask_url("postgresql+asyncpg://aegis_kb:hunter2@db.internal:5432/aegis") == (
        "postgresql+asyncpg://aegis_kb:***@db.internal:5432/aegis"
    )
    assert mask_url("https://tok3n@es.example.com") == "https://***@es.example.com"
    assert mask_url("http://localhost:6333") == "http://localhost:6333"


def test_options_are_redacted_below_credential_looking_keys_only() -> None:
    opts = {
        "headers": {"Authorization": "ApiKey ZZZ", "X-Team": "ops"},
        "api_key": "k",
        "shards": 3,
        "verify": True,
    }
    out = redact_options(opts)
    assert out["headers"] == {
        "Authorization": "***",
        "X-Team": "***",
    }  # everything under a "headers" key is hidden
    assert out["api_key"] == "***" and out["shards"] == 3 and out["verify"] is True


def test_settings_check_masks_connection_passwords_and_option_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for k, v in {
        "ENV": "local",
        "DATABASE_URL": "postgresql+asyncpg://aegis_kb:hunter2pw@db:5432/aegis",
        "VECTOR_URL": "https://elastic:esPASSWORD@es.example.com:9200",
        "VECTOR_OPTIONS": '{"headers": {"Authorization": "ApiKey ZZZ"}}',
        "EMBED_API_KEY": "sk-live-abc",
        "AUTH_DISABLED": "true",
        "METADATA_BACKEND": "memory",
        "VECTOR_BACKEND": "memory",
        "EMBED_BACKEND": "fake",
    }.items():
        monkeypatch.setenv(f"AEGIS_KB_{k}", v)
    get_settings.cache_clear()
    out = runner.invoke(app, ["settings-check"]).output
    for secret in ("hunter2pw", "esPASSWORD", "ApiKey ZZZ", "sk-live-abc"):
        assert secret not in out, secret
    assert "db:5432" in out and "es.example.com" in out  # the useful part is still shown
    get_settings.cache_clear()


# ------------------------------------------------------------------------------- configuration


def test_a_backslash_n_in_the_query_template_becomes_a_line_break() -> None:
    """.env and Compose files do not interpret \\n: the instruction-tuned models need a real newline."""
    s = settings(embed_query_template="Instruct: find runbooks\\nQuery: {query}")
    assert s.embed_query_template == "Instruct: find runbooks\nQuery: {query}"
    assert (
        settings(embed_query_template="Instruct:\nQuery: {query}").embed_query_template
        == "Instruct:\nQuery: {query}"
    )


def test_the_placeholder_signing_secret_from_an_example_file_is_refused_in_every_environment() -> None:
    from pydantic import ValidationError

    base = {"env": "prod", "vector_backend": "qdrant", "metadata_backend": "pg", "embed_backend": "tei"}
    with pytest.raises(ValidationError, match="placeholder"):
        Settings(**base, jwt_secret="change-me-at-least-32-characters-long-secret")  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="placeholder"):
        Settings(**base, jwt_secret="<generate: openssl rand -hex 32>")  # type: ignore[arg-type]
    assert Settings(**base, jwt_secret="e" * 40).jwt_secret is not None  # type: ignore[arg-type]
    # local too: .env.example ships the placeholder, so a local stack must not accept it either
    local = {**base, "env": "local"}
    with pytest.raises(ValidationError, match="AEGIS_KB_JWT_SECRET.*openssl rand -hex 32"):
        Settings(**local, jwt_secret="change-me-to-a-random-string-of-32-or-more")  # type: ignore[arg-type]
    assert Settings(**local, jwt_secret="e" * 40).jwt_secret is not None  # type: ignore[arg-type]


# ------------------------------------------------------------------------------- the TEI reranker meets the contract


def tei_reranker(rows: Any) -> TeiReranker:
    client = httpx.AsyncClient(
        base_url="http://tei",
        transport=httpx.MockTransport(
            lambda r: (
                httpx.Response(200, text=rows) if isinstance(rows, str) else httpx.Response(200, json=rows)
            )
        ),
    )
    return TeiReranker("http://tei", model="r", client=client, sleep=nosleep)


async def test_tei_reranker_clamps_scores_into_zero_to_one() -> None:
    scores = await tei_reranker([{"index": 0, "score": 7.5}, {"index": 1, "score": -3.0}]).rerank(
        "q", ["a", "b"]
    )
    assert scores == [1.0, 0.0]


@pytest.mark.parametrize(
    "rows",
    [
        [
            {"index": -1, "score": 0.5}
        ],  # a negative index used to wrap round and overwrite the last text's score
        [{"index": 2, "score": 0.5}],  # out of range
        '[{"index": 0, "score": NaN}]',  # a server can send NaN as text; json.loads accepts it
        [{"index": 0, "score": "high"}],
        [{"index": 0, "score": 0.1}, {"index": 0, "score": 0.9}],  # the same text twice
        [{"index": True, "score": 0.5}],
        {"error": "nope"},
        ["not a row"],
    ],
)
async def test_tei_reranker_refuses_an_invalid_answer(rows: Any) -> None:
    with pytest.raises(RerankError, match="invalid rerank response"):
        await tei_reranker(rows).rerank("q", ["a", "b"])


async def test_tei_reranker_scores_a_text_the_server_left_out_as_zero() -> None:
    assert await tei_reranker([{"index": 1, "score": 0.8}]).rerank("q", ["a", "b"]) == [0.0, 0.8]


# ------------------------------------------------------------------------------- the embedding cache


async def test_a_cached_vector_of_the_wrong_size_is_recomputed_not_returned() -> None:
    cache = InMemoryEmbeddingCache()
    inner = FakeEmbedder(dim=8)
    from aegis_kb.ids import sha256_hex

    await cache.put_many(
        inner.model, inner.version, {sha256_hex("hello"): [1.0, 0.0]}
    )  # written under another size
    vec = (await CachedEmbedder(inner, cache).embed(["hello"]))[0]
    assert len(vec) == 8 and inner.texts_embedded == 1


# ------------------------------------------------------------------------------- health


class Counting(BatchingEmbedder):
    def __init__(self) -> None:
        super().__init__(model="m", version=1, dim=2)
        self.calls = 0
        self.fail = False

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise EmbeddingError("down")
        return self._finish([[1.0, 0.0] for _ in batch], len(batch))


async def test_embedder_health_is_reused_so_probes_do_not_bill_every_few_seconds() -> None:
    emb = Counting()
    assert [await emb.health() for _ in range(5)] == [True] * 5
    assert emb.calls == 1  # five readiness probes, one real (billed) call


async def test_a_failed_health_check_is_retried_soon_but_not_every_time() -> None:
    emb = Counting()
    emb.fail = True
    assert not await emb.health() and not await emb.health()
    assert emb.calls == 1


async def test_tei_health_sends_the_api_key() -> None:
    """With a key-checking gateway in front, an unauthenticated /info is a 401: the pod would never be ready."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization", ""))
        return httpx.Response(200 if seen[-1] == "Bearer k-123" else 401, json={})

    client = httpx.AsyncClient(base_url="http://tei", transport=httpx.MockTransport(handler))
    emb = TeiEmbedder("http://tei", model="m", version=1, dim=2, client=client, api_key="k-123")
    assert await emb.health() is True and seen == ["Bearer k-123"]


# ------------------------------------------------------------------------------- reindex and doctor with a detected size


def probing_embedder(record: list[bool]) -> None:
    def make(s: Settings, ctx: providers.BuildContext) -> FakeEmbedder:
        record.append("embed_url" in s.model_fields_set)
        return FakeEmbedder(dim=16)

    providers.register("embedder", "url-probe", make, summary="records whether embed_url counts as user-set")


def memory_env(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    for k, v in {
        "ENV": "local",
        "VECTOR_BACKEND": "memory",
        "METADATA_BACKEND": "memory",
        "OBJECT_BACKEND": "memory",
        "EMBED_BACKEND": backend,
        "AUTH_DISABLED": "true",
    }.items():
        monkeypatch.setenv(f"AEGIS_KB_{k}", v)
    monkeypatch.delenv("AEGIS_KB_EMBED_URL", raising=False)
    monkeypatch.delenv("AEGIS_KB_EMBED_DIM", raising=False)
    get_settings.cache_clear()


def test_reindex_does_not_mark_the_embedding_url_as_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Found by review: reindex always passed embed_url, so a hosted provider lost its own default URL and the API key
    went to the TEI default instead."""
    record: list[bool] = []
    probing_embedder(record)
    memory_env(monkeypatch, "url-probe")
    out = runner.invoke(app, ["reindex", "--model", "m2", "--dim", "16", "--version", "2"])
    assert out.exit_code == 0, out.output
    assert record == [False, False]  # the running embedder, then the new model's: neither has a URL "set"
    record.clear()
    runner.invoke(
        app, ["reindex", "--model", "m3", "--dim", "16", "--version", "3", "--embed-url", "http://other:1"]
    )
    assert record == [False, True]  # asked for explicitly: now it counts
    get_settings.cache_clear()


def needs_a_size(s: Settings, ctx: providers.BuildContext) -> MemoryVectorStore:
    if s.embed_dim == 0:
        raise EmbeddingError("0-dimensional vectors: the store was built before the model was asked")
    return MemoryVectorStore()


async def test_doctor_builds_the_vector_store_with_the_models_real_size() -> None:
    providers.register("embedder", "sized", lambda s, c: FakeEmbedder(dim=24), summary="24 dimensions")
    providers.register("vector_store", "needs-size", needs_a_size, summary="refuses a size of 0")
    checks = await run_doctor(settings(embed_backend="sized", vector_backend="needs-size", embed_dim=0))
    by = {c.part: c for c in checks}
    assert by["embedder"].status == "ok" and by["vector_store"].status == "ok", by["vector_store"].detail


async def test_doctor_says_why_it_skips_the_store_when_the_model_did_not_answer() -> None:
    def broken(s: Settings, ctx: providers.BuildContext) -> Any:
        raise EmbeddingError("model server unreachable")

    providers.register("embedder", "broken", broken, summary="never answers")
    providers.register("vector_store", "needs-size", needs_a_size, summary="refuses a size of 0")
    by = {
        c.part: c
        for c in await run_doctor(settings(embed_backend="broken", vector_backend="needs-size", embed_dim=0))
    }
    assert (
        by["embedder"].failed
        and by["vector_store"].status == "skip"
        and "unknown" in by["vector_store"].detail
    )


def test_copy_store_opens_the_old_store_with_the_models_real_size(monkeypatch: pytest.MonkeyPatch) -> None:
    providers.register("embedder", "sized", lambda s, c: FakeEmbedder(dim=24), summary="24 dimensions")
    providers.register("vector_store", "needs-size", needs_a_size, summary="refuses a size of 0")
    memory_env(monkeypatch, "sized")
    out = runner.invoke(app, ["copy-store", "--from", "needs-size"])
    assert out.exit_code == 0, out.output + str(out.exception)
    get_settings.cache_clear()


def test_the_registry_messages_follow_the_configured_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KB_ENV_PREFIX", "MYAPP_KB_")
    with pytest.raises(Exception, match="MYAPP_KB_VECTOR_BACKEND"):
        providers.get("vector_store", "no-such-store")
    assert json.dumps(providers.names("vector_store"))  # the registry itself is unaffected
