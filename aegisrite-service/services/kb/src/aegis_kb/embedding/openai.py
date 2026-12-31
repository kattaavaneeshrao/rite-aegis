"""Embeddings from any OpenAI-compatible ``/embeddings`` endpoint.

One client for OpenAI, Azure OpenAI, vLLM, LiteLLM, Hugging Face TEI (``/v1/embeddings``), Ollama (``/v1``), Voyage,
Jina, Mistral, Together and every other server that copies the OpenAI request and response shapes. Select it with
``AEGIS_KB_EMBED_BACKEND=openai``.

``AEGIS_KB_EMBED_URL`` is the base URL up to and including ``/v1`` (the client appends ``/embeddings``). Left unset
it is ``https://api.openai.com/v1``, and then an API key is required; for any other URL the key is optional, because
self-hosted servers usually have none.

``AEGIS_KB_EMBED_OPTIONS`` is a JSON object merged into the request body (``{"dimensions": 512}`` shortens
``text-embedding-3-*`` vectors); ``AEGIS_KB_EMBED_QUERY_OPTIONS`` is merged over it for queries. Keys that start
with an underscore configure this client and are never sent to the server:

``_auth_header``
    The header that carries the key. The default is ``Authorization`` with a ``Bearer `` prefix. Azure OpenAI wants
    ``{"_auth_header": "api-key"}``, which sends the bare key.
``_params``
    URL query parameters added to every request, for example Azure's ``{"_params": {"api-version": "2024-02-01"}}``.
    A ``_params`` in the query options replaces the one in the options for queries.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.embedding.http import ModelHttp, Sleep
from aegis_kb.embedding.remote import auth_headers, split_options, with_params
from aegis_kb.errors import ProviderError
from aegis_kb.providers.factories import require
from aegis_kb.providers.registry import BuildContext

OPENAI_URL = "https://api.openai.com/v1"
MAX_INPUTS_PER_REQUEST = 2048  # OpenAI and Azure OpenAI refuse an ``input`` array longer than this


class OpenAIEmbedder(BatchingEmbedder):
    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        model: str,
        version: int,
        dim: int,
        batch_size: int = 64,
        query_template: str = "{query}",
        timeout_s: float = 60.0,
        ingest_concurrency: int = 2,
        interactive_concurrency: int = 8,
        options: dict[str, Any] | None = None,
        query_options: dict[str, Any] | None = None,
        breaker: CircuitBreaker | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        super().__init__(
            model=model,
            version=version,
            dim=dim,
            batch_size=min(batch_size, MAX_INPUTS_PER_REQUEST),
            query_template=query_template,
            ingest_concurrency=ingest_concurrency,
            interactive_concurrency=interactive_concurrency,
        )
        options = dict(options or {})
        self._doc_body, doc_params = split_options(options)
        self._query_body, query_params = split_options({**options, **(query_options or {})})
        self._doc_path = with_params("/embeddings", doc_params)
        self._query_path = with_params("/embeddings", query_params)
        # Sent with each request rather than set on the client, so an injected client carries them too.
        self._auth = auth_headers(api_key, options)
        self._http = ModelHttp(
            base_url,
            timeout_s=timeout_s,
            breaker=breaker or CircuitBreaker(),
            error_cls=EmbeddingError,
            client=client,
            sleep=sleep,
            secrets=(api_key,) if api_key else (),
        )

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> OpenAIEmbedder:
        # The Settings defaults belong to TEI; they only count when the operator set them.
        url = settings.embed_url if "embed_url" in settings.model_fields_set else OPENAI_URL
        api_key = settings.embed_api_key.get_secret_value() if settings.embed_api_key else None
        if url.rstrip("/") == OPENAI_URL:
            require(settings, embed_api_key=api_key)  # hosted OpenAI refuses anonymous calls
        if "embed_model" not in settings.model_fields_set or not settings.embed_model:
            raise ProviderError(f"set {ENV_PREFIX}EMBED_MODEL (for example text-embedding-3-small)")
        emb = cls(
            url,
            api_key=api_key,
            model=settings.embed_model,
            version=settings.embed_version,
            dim=settings.embed_dim,
            batch_size=settings.embed_batch_size,
            query_template=settings.embed_query_template,
            timeout_s=settings.embed_timeout_s,
            ingest_concurrency=settings.embed_ingest_concurrency,
            interactive_concurrency=settings.embed_interactive_concurrency,
            options=settings.embed_options,
            query_options=settings.embed_query_options,
        )
        ctx.on_close(emb.aclose)
        return emb

    @property
    def breaker(self) -> CircuitBreaker:
        return self._http.breaker

    async def aclose(self) -> None:
        await self._http.aclose()

    # health() is the inherited one: embedding a short text is the only check that every OpenAI-compatible
    # server answers (Azure has no /models, vLLM and TEI differ in what they list), and it costs a few tokens.

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        body = self._query_body if is_query else self._doc_body
        resp = await self._http.post(
            self._query_path if is_query else self._doc_path,
            {"model": self.model, "input": batch, "encoding_format": "float", **body},
            self._auth,
        )
        if resp.status_code == 413:
            if len(batch) == 1:
                raise EmbeddingError("single input rejected as too large")
            mid = len(batch) // 2
            return [
                *await self._call(batch[:mid], is_query=is_query),
                *await self._call(batch[mid:], is_query=is_query),
            ]
        return self._finish(self._vectors(resp, len(batch)), len(batch))

    @staticmethod
    def _vectors(resp: httpx.Response, expected: int) -> list[Any]:
        """The embeddings in input order. A server may answer in any order; ``index`` says which input each is."""
        try:
            rows = resp.json()["data"]
            ordered = sorted(rows, key=lambda r: r["index"])
            if [r["index"] for r in ordered] != list(range(expected)):
                raise EmbeddingError(f"the response indexes do not cover the {expected} inputs exactly once")
            return [r["embedding"] for r in ordered]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError(
                "model server returned an unexpected response: want {'data': [{'index': ..., 'embedding': [...]}]}"
            ) from exc
