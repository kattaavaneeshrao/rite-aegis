"""Embeddings from the Cohere Embed API (v2: embed-v4.0, embed-english-v3.0, embed-multilingual-v3.0 ...).
Select it with ``AEGIS_KB_EMBED_BACKEND=cohere``.

Cohere embeds documents and queries differently, so this client sends ``input_type: search_document`` when
indexing and ``search_query`` when searching; mixing them up costs retrieval quality without any error.

``AEGIS_KB_EMBED_API_KEY`` and ``AEGIS_KB_EMBED_MODEL`` are required. ``AEGIS_KB_EMBED_URL`` defaults to
``https://api.cohere.com`` and only needs setting for a gateway or a private deployment. ``AEGIS_KB_EMBED_DIM`` is
the model's vector size (1024 for the v3 models, 1536 by default for embed-v4.0).

``AEGIS_KB_EMBED_OPTIONS`` is a JSON object merged into the request body (``{"output_dimension": 512}`` for
embed-v4.0, ``{"truncate": "END"}`` for the v3 models); ``AEGIS_KB_EMBED_QUERY_OPTIONS`` is merged over it for
queries. Keys that start with an underscore configure this client and are never sent: ``_auth_header`` names a
different header for the key (a gateway that wants ``x-api-key``; the bare key is sent) and ``_params`` adds URL
query parameters.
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

COHERE_URL = "https://api.cohere.com"
MAX_TEXTS_PER_REQUEST = 96  # Cohere refuses an ``texts`` array longer than this


class CohereEmbedder(BatchingEmbedder):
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
            batch_size=min(batch_size, MAX_TEXTS_PER_REQUEST),
            query_template=query_template,
            ingest_concurrency=ingest_concurrency,
            interactive_concurrency=interactive_concurrency,
        )
        options = dict(options or {})
        self._doc_body, doc_params = split_options(options)
        self._query_body, query_params = split_options({**options, **(query_options or {})})
        self._doc_path = with_params("/v2/embed", doc_params)
        self._query_path = with_params("/v2/embed", query_params)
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
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> CohereEmbedder:
        # The Settings defaults belong to TEI; they only count when the operator set them.
        url = settings.embed_url if "embed_url" in settings.model_fields_set else COHERE_URL
        api_key = settings.embed_api_key.get_secret_value() if settings.embed_api_key else None
        require(settings, embed_api_key=api_key)
        if "embed_model" not in settings.model_fields_set or not settings.embed_model:
            raise ProviderError(f"set {ENV_PREFIX}EMBED_MODEL (for example embed-v4.0)")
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

    # health() is the inherited one: Cohere has no endpoint that checks the key and the model together except
    # embedding a short text, which costs a few tokens.

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        body = self._query_body if is_query else self._doc_body
        resp = await self._http.post(
            self._query_path if is_query else self._doc_path,
            {
                "model": self.model,
                "texts": batch,
                "input_type": "search_query" if is_query else "search_document",
                "embedding_types": ["float"],
                **body,
            },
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
        try:
            vectors = resp.json()["embeddings"]["float"]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError(
                "model server returned an unexpected response: want {'embeddings': {'float': [[...], ...]}}"
            ) from exc
        return self._finish(vectors, len(batch))
