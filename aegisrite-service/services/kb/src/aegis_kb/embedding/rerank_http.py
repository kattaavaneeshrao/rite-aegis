"""Rerankers behind an HTTP API: Cohere, Jina (also Infinity and vLLM), Voyage, and any endpoint you describe.

One class, :class:`HttpReranker`, speaks four API *styles*. They differ only in the request path, the field
names and where the results are in the response, so a style is a small table of defaults (``STYLES``) and
``rerank_options`` can override every entry, which is how an unlisted service is supported without code:

====================  ===========================================  ======================================
``rerank_options``    meaning                                      default of the ``http`` style
====================  ===========================================  ======================================
``_path``             request path, appended to the URL            ``/rerank``
``_query_field``      request field holding the query              ``query``
``_documents_field``  request field holding the list of texts      ``documents``
``_results_field``    response field holding the result list;      ``results``
                      ``""`` means the response body is the list
``_index_field``      result field with the position in the        ``index``
                      request
``_score_field``      result field with the relevance              ``relevance_score``
``_normalize``        ``none``, ``sigmoid`` (for logits) or        ``none``
                      ``minmax`` (rescale within one call)
``_auth_header``      header carrying the API key; the default     ``Authorization`` with ``Bearer ``
                      sends ``Authorization: Bearer <key>``,
                      any other name sends the bare key
====================  ===========================================  ======================================

Keys that start with ``_`` are instructions to this module and are never sent. Every other key is merged into
the request body (``{"return_documents": false}``, ``{"truncation": true}``), so provider features need no code
either; the query and the texts always win over a same-named option.

Behaviour shared by all styles, matching :class:`~aegis_kb.embedding.tei.TeiReranker`:

* **no retry.** A timeout means the reranker is overloaded; retrying doubles the user's wait, and search already
  degrades to the dense similarity without a reranker. The circuit breaker still turns a dead server into an
  immediate error.
* results are matched to their text by ``index``, never by position, because real APIs answer sorted by score
  and omit documents they dropped; an omitted text scores 0.0;
* a malformed answer (bad JSON, an index out of range, a score that is not a number) is a ``RerankError``;
* the final score is clamped to [0, 1], the range the retriever's relevance bar assumes. ``minmax`` is relative
  to the candidates of one call, so it ranks well but its absolute value says little about relevance.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass
from typing import Any

import httpx

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import CircuitBreaker, RerankError
from aegis_kb.embedding.http import ModelHttp, Sleep
from aegis_kb.errors import ProviderError
from aegis_kb.providers.factories import require
from aegis_kb.providers.registry import BuildContext

_NORMALIZERS = ("none", "sigmoid", "minmax")


@dataclass(frozen=True)
class Style:
    """Request and response shape of one API. ``top_key`` asks the server to return every document of the
    batch (Cohere and Jina call it ``top_n``, Voyage ``top_k``); a generic endpoint sends nothing."""

    path: str
    query_field: str = "query"
    documents_field: str = "documents"
    results_field: str = "results"
    index_field: str = "index"
    score_field: str = "relevance_score"
    top_key: str | None = None
    default_url: str | None = None  # the hosted service; None for a style that always needs a URL


STYLES: dict[str, Style] = {
    "cohere": Style("/v2/rerank", top_key="top_n", default_url="https://api.cohere.com"),
    "jina": Style("/v1/rerank", top_key="top_n", default_url="https://api.jina.ai"),
    "voyage": Style(
        "/v1/rerank", results_field="data", top_key="top_k", default_url="https://api.voyageai.com"
    ),
    "http": Style("/rerank"),
}

_RESERVED = (
    "_path",
    "_query_field",
    "_documents_field",
    "_results_field",
    "_index_field",
    "_score_field",
    "_normalize",
    "_auth_header",
)


def _invalid() -> RerankError:
    return RerankError("model server returned an invalid rerank response")


def sigmoid(x: float) -> float:
    # two branches so that exp() never overflows for a large logit of either sign
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


def _clamp(x: float) -> float:
    return min(1.0, max(0.0, x))


def _auth_headers(api_key: str | None, header: str) -> dict[str, str]:
    if not api_key:
        return {}
    if header.lower() == "authorization":
        return {header: f"Bearer {api_key}"}
    return {header: api_key}


class HttpReranker:
    def __init__(
        self,
        base_url: str,
        *,
        style: str,
        model: str,
        api_key: str | None = None,
        timeout_s: float = 15.0,
        batch_size: int = 32,
        max_text_chars: int = 6_000,
        options: dict[str, Any] | None = None,
        breaker: CircuitBreaker | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        spec = STYLES.get(style)
        if spec is None:
            raise ProviderError(f"unknown rerank style {style!r}: choose one of {', '.join(STYLES)}")
        options = dict(options or {})
        unknown = sorted(k for k in options if k.startswith("_") and k not in _RESERVED)
        if unknown:
            raise ProviderError(
                f"unknown {ENV_PREFIX}RERANK_OPTIONS key(s) {', '.join(unknown)}; the reserved keys are "
                f"{', '.join(_RESERVED)}"
            )
        self.model = model
        self._path = "/" + self._text(options, "_path", spec.path).lstrip("/")
        self._query_field = self._text(options, "_query_field", spec.query_field)
        self._documents_field = self._text(options, "_documents_field", spec.documents_field)
        self._results_field = self._text(options, "_results_field", spec.results_field, allow_empty=True)
        self._index_field = self._text(options, "_index_field", spec.index_field)
        self._score_field = self._text(options, "_score_field", spec.score_field)
        self._top_key = spec.top_key
        self._normalize = self._text(options, "_normalize", "none")
        if self._normalize not in _NORMALIZERS:
            raise ProviderError(
                f"{ENV_PREFIX}RERANK_OPTIONS _normalize must be one of {', '.join(_NORMALIZERS)}"
            )
        # what is left is the provider's own request parameters
        self._extra = {k: v for k, v in options.items() if not k.startswith("_")}
        self._api_key = api_key or None
        # sent with each request rather than set on the client, so an injected client is authenticated too
        self._headers = _auth_headers(self._api_key, self._text(options, "_auth_header", "Authorization"))
        self._max = max_text_chars
        self._batch = batch_size
        self._http = ModelHttp(
            base_url,
            timeout_s=timeout_s,
            breaker=breaker or CircuitBreaker(),
            error_cls=RerankError,
            client=client,
            # a timeout means the reranker is overloaded: retrying doubles the wait for the user, and
            # search already degrades gracefully without it
            retries=0,
            sleep=sleep,
            secrets=(self._api_key,) if self._api_key else (),
        )

    @staticmethod
    def _text(options: dict[str, Any], key: str, default: str, *, allow_empty: bool = False) -> str:
        value = options.get(key, default)
        if not isinstance(value, str) or not (value or allow_empty):
            raise ProviderError(f"{ENV_PREFIX}RERANK_OPTIONS {key} must be a non-empty string")
        return value

    @property
    def breaker(self) -> CircuitBreaker:
        return self._http.breaker

    async def aclose(self) -> None:
        await self._http.aclose()

    async def health(self) -> bool:
        """Hosted rerank APIs have no free probe, and a paid call per health check is not acceptable, so this
        reports whether the circuit breaker lets requests through."""
        return self._http.breaker.state != "open"

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """Scores in input order, each in [0, 1]. Long candidate lists are split into ``batch_size`` requests."""
        if not texts:
            return []
        raw: list[float | None] = []
        for i in range(0, len(texts), self._batch):
            raw.extend(await self._rerank_batch(query, texts[i : i + self._batch]))
        return self._finish(raw)

    def _finish(self, raw: list[float | None]) -> list[float]:
        # normalised over the whole candidate list, not per batch, so batches stay comparable
        present = [s for s in raw if s is not None]
        if self._normalize == "sigmoid":
            present = [sigmoid(s) for s in present]
        elif self._normalize == "minmax" and present:
            lo, hi = min(present), max(present)
            present = [(s - lo) / (hi - lo) if hi > lo else 0.5 for s in present]  # all equal: no signal
        it = iter(present)
        return [0.0 if s is None else _clamp(next(it)) for s in raw]

    async def _rerank_batch(self, query: str, texts: list[str]) -> list[float | None]:
        body: dict[str, Any] = {}
        if self.model:
            body["model"] = self.model
        if self._top_key:
            body[self._top_key] = len(texts)
        body.update(self._extra)
        body[self._query_field] = query
        body[self._documents_field] = [t[: self._max] for t in texts]
        resp = await self._http.post(self._path, body, headers=self._headers)
        if resp.status_code == 413:
            raise RerankError("rerank request too large")
        return self._parse(resp, len(texts))

    def _parse(self, resp: httpx.Response, n: int) -> list[float | None]:
        try:
            data = resp.json()
        except ValueError as exc:
            raise _invalid() from exc
        rows = data
        if self._results_field:
            rows = data.get(self._results_field) if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _invalid()
        scores: list[float | None] = [None] * n  # a document the server dropped stays None
        for row in rows:
            if not isinstance(row, dict):
                raise _invalid()
            index, score = row.get(self._index_field), row.get(self._score_field)
            if type(index) is not int or not 0 <= index < n:
                raise _invalid()
            if isinstance(score, bool) or not isinstance(score, int | float) or not math.isfinite(score):
                raise _invalid()
            scores[index] = float(score)
        return scores


def _hosted(style: str, settings: Settings, ctx: BuildContext, *, model_example: str) -> HttpReranker:
    """Build a hosted-API reranker. The Settings defaults belong to TEI (a local URL, a BGE model), so whether
    the user chose a URL and a model is read from ``model_fields_set``; otherwise the style's own URL applies and
    the model must be named."""
    spec = STYLES[style]
    if spec.default_url is None:
        raise RuntimeError(f"rerank style {style!r} has no default URL")
    url = settings.rerank_url if "rerank_url" in settings.model_fields_set else spec.default_url
    if "rerank_model" not in settings.model_fields_set or not settings.rerank_model.strip():
        raise ProviderError(f"set {ENV_PREFIX}RERANK_MODEL (for example {model_example})")
    key = settings.rerank_api_key.get_secret_value() if settings.rerank_api_key else None
    # Jina is also served without a key by Infinity and vLLM, so only its own service demands one
    if style != "jina" or url.rstrip("/") == spec.default_url:
        require(settings, rerank_api_key=key)
    return _build(style, url, settings, ctx, key)


def _build(style: str, url: str, settings: Settings, ctx: BuildContext, key: str | None) -> HttpReranker:
    rr = HttpReranker(
        url,
        style=style,
        model=settings.rerank_model if "rerank_model" in settings.model_fields_set else "",
        api_key=key,
        timeout_s=settings.rerank_timeout_s,
        batch_size=settings.rerank_batch_size,
        options=settings.rerank_options,
    )
    ctx.on_close(rr.aclose)
    return rr


def cohere_reranker(settings: Settings, ctx: BuildContext) -> HttpReranker:
    return _hosted("cohere", settings, ctx, model_example="rerank-v3.5")


def jina_reranker(settings: Settings, ctx: BuildContext) -> HttpReranker:
    return _hosted("jina", settings, ctx, model_example="jina-reranker-v2-base-multilingual")


def voyage_reranker(settings: Settings, ctx: BuildContext) -> HttpReranker:
    return _hosted("voyage", settings, ctx, model_example="rerank-2")


def http_reranker(settings: Settings, ctx: BuildContext) -> HttpReranker:
    """A rerank endpoint described entirely by ``RERANK_OPTIONS``. The URL is required; the model is sent only
    when ``RERANK_MODEL`` is set, because many self-hosted servers serve one model and take no such field."""
    if "rerank_url" not in settings.model_fields_set:
        raise ProviderError(f"set {ENV_PREFIX}RERANK_URL (for example http://rerank.internal:8082)")
    key = settings.rerank_api_key.get_secret_value() if settings.rerank_api_key else None
    return _build("http", settings.rerank_url, settings, ctx, key)
