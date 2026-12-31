"""Embeddings from the Google Gemini API (Google AI Studio, API key): ``gemini-embedding-001``,
``gemini-embedding-2`` and the older ``text-embedding-004``. Select it with ``AEGIS_KB_EMBED_BACKEND=gemini``.

Request and response shapes follow Google's documentation, read on 2026-10-14:

* https://ai.google.dev/api/embeddings (``models.batchEmbedContents``, ``TaskType``)
* https://ai.google.dev/gemini-api/docs/embeddings (REST examples, task types, dimensions, normalisation)

One ``POST {base}/models/{model}:batchEmbedContents`` carries one ``embedContent`` request per text, because a single
``embedContent`` request holding several strings returns one aggregated vector on ``gemini-embedding-2``. The answer is
``{"embeddings": [{"values": [...]}, ...]}`` in request order. The key travels in the ``x-goog-api-key`` header.

``AEGIS_KB_EMBED_API_KEY`` and ``AEGIS_KB_EMBED_MODEL`` (for example ``gemini-embedding-001``) are required.
``AEGIS_KB_EMBED_URL`` defaults to ``https://generativelanguage.googleapis.com/v1beta``. ``AEGIS_KB_EMBED_DIM`` is
sent as ``outputDimensionality`` when it is not 0 (the models default to 3072; 768, 1536 and 3072 are the sizes
Google recommends). The vectors of a reduced size are not unit length on ``gemini-embedding-001``; the shared
embedder base normalises every vector, so that needs no setting.

Document and query modes
    ``gemini-embedding-001`` takes a ``taskType``: ``RETRIEVAL_DOCUMENT`` when indexing and ``RETRIEVAL_QUERY`` when
    searching. ``gemini-embedding-2`` does not support ``taskType``; Google asks for the task in the text instead
    (``task: search result | query: ...`` for queries, ``title: none | text: ...`` for documents), and this client
    does that for any model whose name starts with ``gemini-embedding-2``.

``AEGIS_KB_EMBED_OPTIONS`` is a JSON object merged into every request (``{"title": "Runbook"}``, or
``{"embedContentConfig": {"autoTruncate": true}}``); ``AEGIS_KB_EMBED_QUERY_OPTIONS`` is merged over it for queries.
Keys that start with an underscore configure this client and are never sent:

``_auth_header``
    The header that carries the key (default ``x-goog-api-key``; a gateway may want ``Authorization``, which then
    gets a ``Bearer `` prefix).
``_params``
    URL query parameters added to every request. Both option objects may carry it.
``_task_mode``
    ``auto`` (the default: the prefix style for ``gemini-embedding-2*``, ``taskType`` for every other model),
    ``task_type``, ``prefix`` or ``none`` (symmetric: no task information at all).
``_embed_config``
    ``true`` puts ``taskType`` and ``outputDimensionality`` inside ``embedContentConfig``. Google's reference marks
    the top-level fields deprecated in favour of that object, but its REST example for ``gemini-embedding-001``
    still uses the top-level ``taskType``, which is what is sent by default. If Google removes them, set this.
``_max_batch``
    The most requests per ``batchEmbedContents`` call. Google's pages do not state a limit, so this defaults to a
    conservative 100 (the figure of Google's earlier batch embedding API); raise it if your quota allows more.

Vertex AI (OAuth and service accounts) is out of scope. Google documents an OpenAI-compatible endpoint for the Gemini
API itself (``https://generativelanguage.googleapis.com/v1beta/openai/``, read on 2026-10-14), which the ``openai``
provider can use with the same key. The Vertex AI OpenAI-compatible page read the same day documents chat only,
with access tokens that expire after an hour, so a Vertex user should put a gateway that speaks the OpenAI
``/embeddings`` API in front of Vertex (LiteLLM is one) and point the ``openai`` provider at that.

Errors never contain the key: a server that echoes it has it replaced before the message is raised.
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

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MAX_BATCH = 100  # not documented by Google; see the module docstring
AUTH_HEADER = "x-goog-api-key"
TASK_MODES = ("auto", "task_type", "prefix", "none")

_CLIENT_KEYS = ("_auth_header", "_params", "_task_mode", "_embed_config", "_max_batch")
_CONFIG_FIELDS = ("taskType", "title", "outputDimensionality", "autoTruncate")


def _check_keys(options: dict[str, Any], allowed: tuple[str, ...], name: str) -> None:
    unknown = sorted(k for k in options if k.startswith("_") and k not in allowed)
    if unknown:
        raise ProviderError(
            f"unknown {ENV_PREFIX}{name} key(s) {', '.join(unknown)}; the reserved keys are {', '.join(allowed)}"
        )


class GeminiEmbedder(BatchingEmbedder):
    def __init__(
        self,
        base_url: str,
        *,
        api_key: str,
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
        options = dict(options or {})
        query_options = dict(query_options or {})
        _check_keys(options, _CLIENT_KEYS, "EMBED_OPTIONS")
        _check_keys(query_options, ("_params",), "EMBED_QUERY_OPTIONS")
        max_batch = options.get("_max_batch", DEFAULT_MAX_BATCH)
        if type(max_batch) is not int or max_batch < 1:
            raise ProviderError(f"{ENV_PREFIX}EMBED_OPTIONS: _max_batch must be a positive integer")
        super().__init__(
            model=model,
            version=version,
            dim=dim,
            batch_size=min(batch_size, max_batch),
            query_template=query_template,
            ingest_concurrency=ingest_concurrency,
            interactive_concurrency=interactive_concurrency,
        )
        name = model.strip().removeprefix("models/")
        if not name:
            raise ProviderError(f"set {ENV_PREFIX}EMBED_MODEL (for example gemini-embedding-001)")
        self._model_ref = f"models/{name}"
        self._task_mode = self._resolve_mode(options.get("_task_mode", "auto"), name)
        nest = options.get("_embed_config", False)
        if not isinstance(nest, bool):
            raise ProviderError(f"{ENV_PREFIX}EMBED_OPTIONS: _embed_config must be true or false")
        doc_body, doc_params = split_options(options)
        query_body, query_params = split_options({**options, **query_options})
        self._doc_fields = self._fields(doc_body, "RETRIEVAL_DOCUMENT", dim, nest)
        self._query_fields = self._fields(query_body, "RETRIEVAL_QUERY", dim, nest)
        path = f"/models/{name}:batchEmbedContents"
        self._doc_path = with_params(path, doc_params)
        self._query_path = with_params(path, query_params)
        # Sent with each request rather than set on the client, so an injected client carries it too.
        self._auth = auth_headers(api_key, {"_auth_header": options.get("_auth_header", AUTH_HEADER)})
        self._http = ModelHttp(
            base_url,
            timeout_s=timeout_s,
            breaker=breaker or CircuitBreaker(),
            error_cls=EmbeddingError,
            client=client,
            sleep=sleep,
            secrets=(api_key,),
        )

    @staticmethod
    def _resolve_mode(mode: object, name: str) -> str:
        """``task_type``, ``prefix`` (the task goes into the text, as ``gemini-embedding-2`` wants) or ``none``."""
        if mode not in TASK_MODES:
            raise ProviderError(
                f"{ENV_PREFIX}EMBED_OPTIONS: _task_mode must be one of {', '.join(TASK_MODES)}"
            )
        if mode == "auto":
            return "prefix" if name.startswith("gemini-embedding-2") else "task_type"
        return str(mode)

    def _fields(self, body: dict[str, Any], task: str, dim: int, nest: bool) -> dict[str, Any]:
        """The request fields beside ``model`` and ``content``, for documents or for queries."""
        fields = dict(body)
        if self._task_mode == "task_type":
            fields.setdefault("taskType", task)
        if dim:
            fields.setdefault("outputDimensionality", dim)
        if nest:
            config = dict(fields.pop("embedContentConfig", {}))
            config.update({k: fields.pop(k) for k in _CONFIG_FIELDS if k in fields})
            if config:
                fields["embedContentConfig"] = config
        return fields

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> GeminiEmbedder:
        # The Settings defaults belong to TEI; they only count when the operator set them.
        url = settings.embed_url if "embed_url" in settings.model_fields_set else GEMINI_URL
        api_key = settings.embed_api_key.get_secret_value() if settings.embed_api_key else None
        require(settings, embed_api_key=api_key)
        if "embed_model" not in settings.model_fields_set or not settings.embed_model.strip():
            raise ProviderError(f"set {ENV_PREFIX}EMBED_MODEL (for example gemini-embedding-001)")
        # require() raised otherwise
        if api_key is None:
            raise RuntimeError("the Gemini API key is missing")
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

    # health() is the inherited one: embedding a short text is the only call that checks the key and the model
    # together, and it costs a few tokens.

    def _text(self, text: str, is_query: bool) -> str:
        if self._task_mode != "prefix":
            return text
        # the documented retrieval formats of gemini-embedding-2 (https://ai.google.dev/gemini-api/docs/embeddings)
        return f"task: search result | query: {text}" if is_query else f"title: none | text: {text}"

    def _request(self, text: str, is_query: bool) -> dict[str, Any]:
        return {
            "model": self._model_ref,  # must match the model in the URL, for every request of the batch
            "content": {"parts": [{"text": self._text(text, is_query)}]},
            **(self._query_fields if is_query else self._doc_fields),
        }

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        resp = await self._http.post(
            self._query_path if is_query else self._doc_path,
            {"requests": [self._request(t, is_query) for t in batch]},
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
            vectors = [e["values"] for e in resp.json()["embeddings"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingError(
                "model server returned an unexpected response: want {'embeddings': [{'values': [...]}, ...]}"
            ) from exc
        return self._finish(vectors, len(batch))
