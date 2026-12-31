"""Embeddings from an Ollama server, through its native ``/api/embed`` endpoint (nomic-embed-text, mxbai-embed-large,
bge-m3, snowflake-arctic-embed ...). Select it with ``AEGIS_KB_EMBED_BACKEND=ollama``.

``AEGIS_KB_EMBED_URL`` defaults to ``http://localhost:11434`` and ``AEGIS_KB_EMBED_MODEL`` must be set (and pulled
with ``ollama pull <model>``). Ollama has no API key; ``AEGIS_KB_EMBED_API_KEY`` is sent as a bearer token only for
a reverse proxy in front of Ollama that asks for one. ``AEGIS_KB_EMBED_DIM`` must be the model's vector size, or
``0`` to learn it from the first answer.

``AEGIS_KB_EMBED_OPTIONS`` is a JSON object merged into the request body (``{"keep_alive": "30m"}`` keeps the model
in memory between calls); ``AEGIS_KB_EMBED_QUERY_OPTIONS`` is merged over it for queries. Keys that start with an
underscore configure this client and are never sent: ``_params`` adds URL query parameters, for a gateway in front
of Ollama that wants them.

Ollama also serves the OpenAI dialect under ``/v1`` (``EMBED_BACKEND=openai``); this client talks to the native
endpoint and is the one that tells the operator when the model has not been pulled.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.embedding.http import ModelHttp, Sleep
from aegis_kb.embedding.remote import split_options, with_params
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext

OLLAMA_URL = "http://localhost:11434"


class OllamaEmbedder(BatchingEmbedder):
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
            batch_size=batch_size,  # Ollama has no cap on the inputs of one request
            query_template=query_template,
            ingest_concurrency=ingest_concurrency,
            interactive_concurrency=interactive_concurrency,
        )
        options = dict(options or {})
        self._doc_body, doc_params = split_options(options)
        self._query_body, query_params = split_options({**options, **(query_options or {})})
        self._doc_path = with_params("/api/embed", doc_params)
        self._query_path = with_params("/api/embed", query_params)
        # Ollama itself has no authentication; a key means a reverse proxy in front of it expects a bearer token.
        self._auth = {"Authorization": f"Bearer {api_key}"} if api_key else {}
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
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> OllamaEmbedder:
        # The Settings defaults belong to TEI; they only count when the operator set them.
        url = settings.embed_url if "embed_url" in settings.model_fields_set else OLLAMA_URL
        if "embed_model" not in settings.model_fields_set or not settings.embed_model:
            raise ProviderError(f"set {ENV_PREFIX}EMBED_MODEL (for example nomic-embed-text)")
        emb = cls(
            url,
            api_key=settings.embed_api_key.get_secret_value() if settings.embed_api_key else None,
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

    async def health(self) -> bool:
        try:
            await self._http.get_json("/api/version", self._auth)
        except EmbeddingError:
            return False
        return True

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        body = self._query_body if is_query else self._doc_body
        try:
            resp = await self._http.post(
                self._query_path if is_query else self._doc_path,
                {"model": self.model, "input": batch, "truncate": True, **body},
                self._auth,
            )
        except EmbeddingError as exc:
            if "HTTP 404" in exc.detail:  # ModelHttp words every non-retryable 4xx this way
                raise EmbeddingError(
                    f"Ollama answered 404 for model {self.model!r}: pull it with `ollama pull {self.model}` "
                    f"on the Ollama host, or check that {ENV_PREFIX}EMBED_URL points at an Ollama server"
                ) from exc
            raise
        if resp.status_code == 413:
            if len(batch) == 1:
                raise EmbeddingError("single input rejected as too large")
            mid = len(batch) // 2
            return [
                *await self._call(batch[:mid], is_query=is_query),
                *await self._call(batch[mid:], is_query=is_query),
            ]
        try:
            vectors = resp.json()["embeddings"]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError(
                "model server returned an unexpected response: want {'embeddings': [[...], ...]}"
            ) from exc
        return self._finish(vectors, len(batch))
