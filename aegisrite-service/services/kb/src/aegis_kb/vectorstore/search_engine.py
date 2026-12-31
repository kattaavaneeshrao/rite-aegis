"""Elasticsearch and OpenSearch implementations of VectorStore, over the engines' REST API.

Layout
------
* One index per *generation*, ``<vector_index>__<model>_v<n>`` (the Qdrant collection name), holding every
  product's chunks. The filter fields are ``keyword`` (``sensitivity`` an integer, ``updated_at`` a ``date_nanos``);
  the full payload is kept in ``_source`` only (a non-indexed object), so a hit looks exactly like one from the
  other stores. ``dense`` is the embedding (Elasticsearch ``dense_vector`` / OpenSearch ``knn_vector``, cosine, HNSW
  with m and ef_construction from the settings) and ``sparse`` is a ``rank_features`` field whose sub-fields are the
  term indexes (``t<index>``) holding the BM25 term weights.
* ``<vector_index>`` itself is an *alias* naming the active generation; reads and writes go through it. Activating
  a generation is one ``POST _aliases`` request that removes the alias from the old index and adds it to the new
  one atomically: the Qdrant alias swap, so a reader sees the old generation or the new one, never a mix.
* The security filter runs *inside* the kNN clause (a pre-filter), not after it. Post-filtering a kNN result would
  return fewer hits than asked for as soon as a filter is selective (one product among many, a narrow ACL).

Differences from Qdrant and pgvector worth knowing
--------------------------------------------------
* Scores. The engines score cosine similarity as ``(1 + cos) / 2``; the store converts it back to the cosine, so
  dense scores are on the same scale as the other stores (verified against both engines in the integration tests).
  The keyword score is the sum of ``query weight * stored term weight`` (an inner product, like pgvector's): no IDF,
  so rare and common terms weigh the same; the retriever fuses the lists by rank, which absorbs most of it. The
  engines keep ``rank_features`` weights with about three significant digits.
* A query is limited to its 1,000 heaviest terms (a bool query is capped at 1,024 clauses).
* ``ef`` (``hnsw_ef_search``) becomes Elasticsearch's ``num_candidates``; the OpenSearch Lucene engine has no
  query-time ef_search, so there it is the ``k`` of the kNN clause. Either way it is raised to the limit and capped at
  10,000 (the engines' window). The graph is built per segment and searched segment by segment, so the recall
  at a given ef also depends on how many segments the index has.
* Visibility. Documents become searchable at the next *refresh*. ``refresh`` (``vector_options``) decides what a
  write waits for: ``wait_for`` (default) returns once the write is searchable, so a search after an upsert sees it,
  at the price of up to one refresh interval (1 s) per call; ``true`` forces a refresh (the same guarantee, more
  load on a busy index); ``false`` returns at once and the data appears within the refresh interval, which is the
  fastest bulk load but breaks read-after-write (and the document count ``aegis-kb reindex`` checks right after
  copying). Deletes and ACL changes use ``_delete_by_query`` / ``_update_by_query``, which only know true/false: they
  refresh unless ``refresh`` is ``false``. A by-query request works on the last refreshed view, so right after a
  write that was not refreshed yet it skips the documents that write replaced; it repeats (about 6 s in all) until
  none is skipped, then fails with :class:`DependencyUnavailable` rather than leave an old ACL behind. With
  ``refresh: false`` keep the index's ``refresh_interval`` at its 1 s default.
* The vectors are also kept in ``_source``: an ACL change is an update, and an update re-reads the whole document
  from it. The index is therefore larger than the HNSW graph alone. ``set_acl`` re-indexes the affected chunks
  (an update always rewrites the document) but never re-embeds them.
* ``_bulk`` with ``index`` actions keyed by chunk id is idempotent and last-write-wins, so concurrent writers of
  overlapping ids never conflict. A re-ingested document is replaced chunk by chunk, not atomically (like Qdrant).
  ``drop_generation`` checks that the generation is not the active one, but the engines cannot make the check and
  the delete one step: do not activate and drop the same generation at the same moment.

Authentication
--------------
``vector_api_key`` is sent as ``Authorization: ApiKey <key>`` to Elasticsearch (the *encoded* key Kibana and Elastic
Cloud show) and as ``Authorization: Bearer <key>`` to OpenSearch (a token its security plugin accepts, for example
a JWT). ``vector_username`` and ``vector_password`` are HTTP basic authentication (Amazon OpenSearch Service with
fine-grained access control, self-managed clusters). Set one kind, not both. AWS Signature V4 signing (IAM-only
domains) is not supported. A credential is never put in a message or a log line.

Configuration (``vector_options``, JSON): ``verify`` (TLS: ``true``, ``false``, or the path of a CA bundle file),
``timeout_s`` (30), ``refresh`` (``wait_for`` | ``true`` | ``false``), ``shards`` and ``replicas`` for new indexes
(the engine's defaults when absent) and, for Elasticsearch, ``index_type`` (``hnsw`` | ``int8_hnsw``).

Failures: no connection, a timeout or a 5xx answer is :class:`DependencyUnavailable`; a 429 or a connection that broke
mid-request is retried with backoff first (every request is idempotent except creating an
index). Any other 4xx is a real error (:class:`ProviderError`) that carries the engine's own reason.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import ssl
import uuid
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self
from urllib.parse import urlsplit, urlunsplit

import httpx

from aegis_kb.domain import EmbeddedChunk
from aegis_kb.errors import AegisError, DependencyUnavailable, ProviderError
from aegis_kb.vectorstore import search_engine_dsl as dsl
from aegis_kb.vectorstore.base import Hit, SearchFilter, StoredPoint, VectorStore
from aegis_kb.vectorstore.search_engine_dsl import Dialect, ElasticDialect, Json, OpenSearchDialect

if TYPE_CHECKING:
    from aegis_kb.config import Settings
    from aegis_kb.providers.registry import BuildContext

log = logging.getLogger(__name__)

_BULK_BATCH = 128
# 429 means the engine's write/search queue is full: retry after 0.2 s, 0.4 s, 0.8 s, 1.6 s
_MAX_ATTEMPTS = 5
_BACKOFF_S = 0.2
# a by-query request skips the documents a concurrent writer touched, so it is repeated for them (0.2 s ... 3.2 s)
_BY_QUERY_ATTEMPTS = 6
_BY_QUERY_MIN_TIMEOUT_S = 120.0  # deleting a whole product can take a while
_REFRESH_MODES = ("wait_for", "true", "false")
_COMMON_OPTION_KEYS = ("verify", "timeout_s", "refresh", "shards", "replicas")
_NDJSON = {"Content-Type": "application/x-ndjson"}
_DROPPED = (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError)
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


@dataclass(frozen=True)
class EngineOptions:
    verify: bool | str = True
    timeout_s: float = 30.0
    refresh: str = "wait_for"
    shards: int | None = None
    replicas: int | None = None


def _int_option(options: Mapping[str, Any], key: str, minimum: int) -> int | None:
    if key not in options:
        return None
    value = options[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ProviderError(f"vector_options {key} must be an integer of at least {minimum}")
    return value


def parse_options(options: Mapping[str, Any], dialect: type[Dialect]) -> EngineOptions:
    known = (*_COMMON_OPTION_KEYS, *dialect.option_keys)
    unknown = sorted(set(options) - set(known))
    if unknown:
        raise ProviderError(
            f"vector_options for {dialect.backend} has unknown key(s) {', '.join(unknown)}; known: {', '.join(known)}"
        )
    verify = options.get("verify", True)
    if not isinstance(verify, bool | str):
        raise ProviderError("vector_options verify must be true, false or the path of a CA bundle file")
    refresh = options.get("refresh", "wait_for")
    refresh = str(refresh).lower() if isinstance(refresh, bool) else refresh
    if refresh not in _REFRESH_MODES:
        raise ProviderError(f"vector_options refresh {refresh!r} must be one of {', '.join(_REFRESH_MODES)}")
    timeout = options.get("timeout_s", 30.0)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise ProviderError("vector_options timeout_s must be a positive number")
    return EngineOptions(
        verify=verify,
        timeout_s=float(timeout),
        refresh=refresh,
        shards=_int_option(options, "shards", 1),
        replicas=_int_option(options, "replicas", 0),
    )


def _base_url(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ProviderError(
            "AEGIS_KB_VECTOR_URL must be an http(s) URL such as https://search.example.com:9200"
        )
    if parts.username or parts.password:
        raise ProviderError(
            "AEGIS_KB_VECTOR_URL must not carry credentials: use AEGIS_KB_VECTOR_API_KEY, or "
            "AEGIS_KB_VECTOR_USERNAME and AEGIS_KB_VECTOR_PASSWORD"
        )
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/") + "/", "", ""))


def _tls(verify: bool | str) -> bool | ssl.SSLContext:
    if isinstance(verify, bool):
        return verify
    if not Path(verify).is_file():
        raise ProviderError(f"vector_options verify: the CA bundle {verify!r} does not exist")
    try:
        return ssl.create_default_context(cafile=verify)
    except (ssl.SSLError, OSError) as exc:
        raise ProviderError(f"vector_options verify: cannot load the CA bundle {verify!r}: {exc}") from exc


@dataclass
class _Reply:
    status: int
    body: object  # parsed JSON; None for an empty body (HEAD)


class SearchEngineStore:
    """The shared implementation; ``ElasticsearchStore`` and ``OpenSearchStore`` only choose the dialect."""

    dialect_class: ClassVar[type[Dialect]]

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        dialect: Dialect,
        base_url: str,
        alias: str,
        model: str,
        version: int,
        dim: int,
        hnsw_m: int = 16,
        hnsw_ef_construct: int = 128,
        options: EngineOptions | None = None,
        secrets: tuple[str, ...] = (),
        owns_client: bool = False,
        index: str | None = None,
        pinned: bool = False,
    ) -> None:
        if dim <= 0:
            raise ProviderError(f"the embedding size must be positive; it is {dim}")
        self._client = client
        self._dialect = dialect
        self._base = base_url
        self._alias = dsl.check_index_prefix(alias, "AEGIS_KB_VECTOR_INDEX")
        self._index = index or dsl.physical_name(alias, model, version)  # what this handle writes to
        self._dim = dim
        self._m = hnsw_m
        self._efc = hnsw_ef_construct
        self._opts = options or EngineOptions()
        self._secrets = tuple(s for s in secrets if s)
        self._owns_client = owns_client
        self._pinned = pinned  # a generation handle reads its own index until it is activated

    # ------------------------------------------------------------------ construction

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> Self:
        if not settings.vector_url:
            raise ProviderError(
                f"AEGIS_KB_VECTOR_URL is not set: the {cls.dialect_class.backend} vector store needs the "
                "engine's base URL, for example https://search.example.com:9200"
            )
        store = cls.from_url(
            settings.vector_url,
            index=settings.vector_index,
            model=settings.embed_model,
            version=settings.embed_version,
            dim=settings.embed_dim,
            hnsw_m=settings.hnsw_m,
            hnsw_ef_construct=settings.hnsw_ef_construct,
            api_key=settings.vector_api_key.get_secret_value() if settings.vector_api_key else None,
            username=settings.vector_username,
            password=settings.vector_password.get_secret_value() if settings.vector_password else None,
            options=settings.vector_options,
        )
        ctx.on_close(store.aclose)
        return store

    @classmethod
    def from_url(
        cls,
        url: str,
        *,
        index: str = "kb_chunks",
        model: str,
        version: int,
        dim: int,
        hnsw_m: int = 16,
        hnsw_ef_construct: int = 128,
        api_key: str | None = None,
        username: str | None = None,
        password: str | None = None,
        options: Mapping[str, Any] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> Self:
        base = _base_url(url)
        opts = parse_options(options or {}, cls.dialect_class)
        dialect = cls.dialect_class(options)
        if api_key and (username or password):
            raise ProviderError(
                "set either AEGIS_KB_VECTOR_API_KEY or AEGIS_KB_VECTOR_USERNAME with AEGIS_KB_VECTOR_PASSWORD, not both"
            )
        if bool(username) != bool(password):
            missing = "AEGIS_KB_VECTOR_PASSWORD" if username else "AEGIS_KB_VECTOR_USERNAME"
            present = "AEGIS_KB_VECTOR_USERNAME" if username else "AEGIS_KB_VECTOR_PASSWORD"
            raise ProviderError(f"{present} is set without {missing}: HTTP basic authentication needs both")
        headers = {"Accept": "application/json", "User-Agent": "aegis-kb"}
        auth: httpx.Auth | None = None
        if api_key:
            headers["Authorization"] = dialect.authorization(api_key)
        elif username and password:
            auth = httpx.BasicAuth(username, password)
        host = urlsplit(base).hostname or ""
        if (api_key or auth) and base.startswith("http://") and host not in _LOCAL_HOSTS:
            log.warning("the vector store sign-in is sent over plain http to %s: use https", host)
        client = httpx.AsyncClient(
            base_url=base,
            headers=headers,
            auth=auth,
            timeout=httpx.Timeout(opts.timeout_s),
            verify=_tls(opts.verify),
            transport=transport,
        )
        return cls(
            client,
            dialect=dialect,
            base_url=base,
            alias=index,
            model=model,
            version=version,
            dim=dim,
            hnsw_m=hnsw_m,
            hnsw_ef_construct=hnsw_ef_construct,
            options=opts,
            secrets=(api_key or "", password or ""),
            owns_client=True,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @property
    def generation(self) -> str:
        return self._index

    @property
    def _target(self) -> str:
        """What reads and writes go to: the alias (follows activations), or a pinned generation's own index."""
        return self._index if self._pinned else self._alias

    # ------------------------------------------------------------------ transport

    def _scrub(self, message: str) -> str:
        for secret in self._secrets:
            message = message.replace(secret, "***")
        return message

    def _error(self, kind: type[AegisError], message: str) -> AegisError:
        return kind(self._scrub(message))

    async def _call(
        self,
        action: str,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        body: object = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        accept: Collection[int] = (),
        request_timeout_s: float | None = None,
        dim_hint: bool = False,
        retry_dropped: bool = True,
    ) -> _Reply:
        """One request; 2xx and the statuses in ``accept`` come back, everything else is raised as a typed error.

        A connection that breaks mid-request (a keep-alive connection the server just closed, a node restarting) is
        retried like a 429: every request the store sends is idempotent except creating an index."""
        data = dsl.encode(body) if body is not None else content
        request_headers = dict(headers or {})
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                response = await self._client.request(
                    method,
                    path,
                    params=params,
                    content=data,
                    headers=request_headers,
                    timeout=request_timeout_s if request_timeout_s is not None else httpx.USE_CLIENT_DEFAULT,
                )
            except httpx.HTTPError as exc:
                if retry_dropped and attempt < _MAX_ATTEMPTS and isinstance(exc, _DROPPED):
                    await asyncio.sleep(_BACKOFF_S * 2 ** (attempt - 1))
                    continue
                detail = f"{type(exc).__name__}: {exc}".rstrip(": ")
                raise self._error(
                    DependencyUnavailable,
                    f"vector store {action} failed: cannot reach {self._dialect.label} at {self._base} ({detail})",
                ) from exc
            parsed: object = None
            if response.content:
                try:
                    parsed = response.json()
                except ValueError:
                    parsed = None
            if response.status_code < 300 or response.status_code in accept:
                return _Reply(response.status_code, parsed)
            if response.status_code == 429 and attempt < _MAX_ATTEMPTS:
                await asyncio.sleep(_BACKOFF_S * 2 ** (attempt - 1))
                continue
            raise self._http_error(action, response.status_code, parsed, dim_hint=dim_hint)
        raise AssertionError("unreachable")  # pragma: no cover - the loop always returns or raises

    def _http_error(self, action: str, status: int, body: object, *, dim_hint: bool = False) -> AegisError:
        label = self._dialect.label
        reason = dsl.error_summary(body)
        if status == 401:
            return self._error(
                ProviderError,
                f"{label} rejected the credentials (HTTP 401) during vector store {action}: {reason}. Check "
                "AEGIS_KB_VECTOR_API_KEY, or AEGIS_KB_VECTOR_USERNAME and AEGIS_KB_VECTOR_PASSWORD",
            )
        if status == 403:
            return self._error(
                ProviderError,
                f"{label} refused vector store {action} (HTTP 403): {reason}. The credentials are valid but lack a "
                "privilege: the service needs to create indexes and aliases named "
                f"{self._alias}* and to read and write them",
            )
        message = f"vector store {action} failed: {label} returned HTTP {status}: {reason}"
        if status >= 500 or status == 429:
            return self._error(DependencyUnavailable, message)
        if dim_hint and re.search(r"dimension", reason, re.IGNORECASE):
            message += "; the generation was built for another embedding size: run `aegis-kb reindex`"
        return self._error(ProviderError, message)

    def _refresh_params(self, *, by_query: bool = False) -> dict[str, str]:
        mode = self._opts.refresh
        if by_query:  # these endpoints only know true/false
            return {} if mode == "false" else {"refresh": "true"}
        return {"refresh": mode}

    # ------------------------------------------------------------------ lifecycle

    async def ensure_ready(self) -> None:
        """Check the server, then create the first index and the alias if they are missing; verify the dimension."""
        await self._check_server()
        target = await self._alias_target("start-up")
        if target is None:
            await self._adopt_or_create()
            return
        self._index = target
        await self._check_dimension(target)

    async def _check_server(self) -> None:
        # a key without the `monitor` privilege may not read the root document: then there is nothing to check
        reply = await self._call("start-up", "GET", "", accept=(403,))
        if reply.status == 403:
            log.info("the credentials may not read the server's version: skipping the version check")
            return
        self._dialect.check_server(dsl.parse_server_info(reply.body))

    async def _alias_target(self, action: str) -> str | None:
        reply = await self._call(action, "GET", f"_alias/{self._alias}", accept=(404,))
        if reply.status == 404:
            return None
        names = dsl.alias_targets(reply.body)
        if len(names) != 1:
            raise self._error(
                ProviderError,
                f"the alias {self._alias!r} points at {len(names)} indexes ({', '.join(names)}); it must name exactly "
                "the active generation: remove it from all but one with POST _aliases",
            )
        return names[0]

    async def _adopt_or_create(self) -> None:
        exists = (await self._call("start-up", "HEAD", self._alias, accept=(404,))).status != 404
        if exists:
            raise self._error(
                ProviderError,
                f"{self._alias!r} is an index, not an alias: the store needs that name for the alias of the active "
                "generation. Choose another AEGIS_KB_VECTOR_INDEX, or reindex that index and delete it",
            )
        if not await self._index_exists(self._index):
            await self._create_index(self._index, self._dim)
        await self._check_dimension(self._index)
        await self._call(
            "start-up",
            "POST",
            "_aliases",
            body={"actions": [{"add": {"index": self._index, "alias": self._alias}}]},
        )

    async def _index_exists(self, name: str) -> bool:
        return (await self._call("start-up", "HEAD", name, accept=(404,))).status != 404

    async def _create_index(self, name: str, dim: int) -> bool:
        """Create an index; False when it already exists (another worker started at the same time)."""
        body = dsl.index_body(
            self._dialect,
            dim=dim,
            m=self._m,
            ef_construction=self._efc,
            shards=self._opts.shards,
            replicas=self._opts.replicas,
        )
        reply = await self._call(
            "create generation", "PUT", name, body=body, accept=(400,), retry_dropped=False
        )
        if reply.status == 200:
            return True
        if dsl.error_type(reply.body) == "resource_already_exists_exception":
            return False
        error = self._http_error("create generation", reply.status, reply.body)
        if self._dialect.backend == "opensearch" and re.search(r"knn", str(error), re.IGNORECASE):
            raise self._error(
                ProviderError,
                f"{error} (the k-NN plugin must be installed and enabled on the OpenSearch cluster)",
            )
        raise error

    async def _check_dimension(self, index: str) -> None:
        reply = await self._call("start-up", "GET", f"{index}/_mapping")
        actual = dsl.mapped_dim(reply.body, index, self._dialect)
        if actual is None:
            raise self._error(
                ProviderError,
                f"index {index} has no dense vector field: it was not created by aegis-kb. Choose another "
                "AEGIS_KB_VECTOR_INDEX",
            )
        if actual != self._dim:
            raise self._error(
                DependencyUnavailable,
                f"index {index} holds {actual}-dim vectors but the service is configured for {self._dim}; "
                "run `aegis-kb reindex` to build a new generation",
            )

    # ------------------------------------------------------------------ writes

    async def upsert(self, chunks: list[EmbeddedChunk]) -> None:
        docs = [dsl.document(ec) for ec in chunks]
        for start in range(0, len(docs), _BULK_BATCH):
            # one refresh at the end covers every earlier batch of the call
            last = start + _BULK_BATCH >= len(docs)
            await self._bulk(docs[start : start + _BULK_BATCH], refresh=last)

    async def _bulk(self, docs: list[dsl.Json], *, refresh: bool) -> None:
        pending = docs
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            reply = await self._call(
                "write",
                "POST",
                f"{self._target}/_bulk",
                params=self._refresh_params() if refresh else None,
                content=dsl.bulk_body(pending),
                headers=_NDJSON,
                dim_hint=True,
            )
            if not isinstance(reply.body, dict) or "items" not in reply.body:
                # a proxy or gateway can answer 200 with a login page or an empty body: that is not "written"
                raise DependencyUnavailable(
                    "the search engine's bulk reply is not a bulk reply (a proxy in the way?)"
                )
            failures = dsl.bulk_failures(reply.body)
            if not failures:
                return
            queue_full = {f.doc_id for f in failures if f.status == 429}  # es_rejected_execution_exception
            if len(queue_full) < len(failures) or attempt == _MAX_ATTEMPTS:
                raise self._bulk_error(failures, len(pending))
            pending = [d for d in pending if d["chunk_id"] in queue_full]
            await asyncio.sleep(_BACKOFF_S * 2 ** (attempt - 1))

    def _bulk_error(self, failures: list[dsl.BulkFailure], total: int) -> AegisError:
        shown = "; ".join(f"{f.doc_id}: {f.reason}" for f in failures[:3])
        more = f" (+{len(failures) - 3} more)" if len(failures) > 3 else ""
        message = f"vector store write failed: {self._dialect.label} rejected {len(failures)} of {total} chunks: {shown}{more}"
        if any(f.status >= 500 or f.status == 429 for f in failures):
            return self._error(DependencyUnavailable, message)
        if re.search(r"dimension", message, re.IGNORECASE):
            message += "; the generation was built for another embedding size: run `aegis-kb reindex`"
        return self._error(ProviderError, message)

    async def _by_query(self, action: str, endpoint: str, body: Json) -> None:
        """``_delete_by_query`` / ``_update_by_query``, repeated for documents a concurrent writer changed meanwhile."""
        timeout = max(self._opts.timeout_s, _BY_QUERY_MIN_TIMEOUT_S)
        for attempt in range(1, _BY_QUERY_ATTEMPTS + 1):
            reply = await self._call(
                action,
                "POST",
                f"{self._target}/{endpoint}",
                params={"conflicts": "proceed", **self._refresh_params(by_query=True)},
                body=body,
                request_timeout_s=timeout,
            )
            if not isinstance(reply.body, dict) or "total" not in reply.body:
                # an ACL change or a delete must never be assumed applied on the strength of a reply we cannot read
                raise DependencyUnavailable(
                    f"the search engine's {action} reply is not a by-query reply (a proxy in the way?)"
                )
            result = dsl.parse_by_query(reply.body)
            if result.failures:
                raise self._error(
                    ProviderError, f"vector store {action} failed: {'; '.join(result.failures[:3])}"
                )
            if result.conflicts == 0:
                return
            # a document written since the last refresh is invisible to the query's snapshot yet already newer
            # than it: wait for the refresh (1 s by default) before looking again
            await asyncio.sleep(_BACKOFF_S * 2 ** (attempt - 1))
        raise self._error(
            DependencyUnavailable,
            f"vector store {action} failed: documents kept changing under it; try again",
        )

    async def delete_stale(self, product_id: uuid.UUID, document_id: uuid.UUID, keep_version: str) -> None:
        query = dsl.document_query(product_id, document_id, not_version=keep_version)
        await self._by_query("write", "_delete_by_query", {"query": query})

    async def delete_document(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None:
        await self._by_query(
            "write", "_delete_by_query", {"query": dsl.document_query(product_id, document_id)}
        )

    async def delete_product(self, product_id: uuid.UUID) -> None:
        await self._by_query("write", "_delete_by_query", {"query": dsl.product_query(product_id)})

    async def set_acl(
        self, product_id: uuid.UUID, document_id: uuid.UUID, acl_groups: list[str], sensitivity: int
    ) -> None:
        await self._by_query(
            "write", "_update_by_query", dsl.acl_update(product_id, document_id, acl_groups, sensitivity)
        )

    # ------------------------------------------------------------------ reads

    async def search_dense(self, vector: list[float], flt: SearchFilter, limit: int, ef: int) -> list[Hit]:
        body = self._dialect.dense_search(vector, dsl.filter_query(flt), limit, ef)
        reply = await self._call("read", "POST", f"{self._target}/_search", body=body, dim_hint=True)
        return dsl.parse_hits(reply.body, dsl.cosine_from_score)

    async def search_sparse(
        self, indices: list[int], values: list[float], flt: SearchFilter, limit: int
    ) -> list[Hit]:
        body = dsl.sparse_search(indices, values, dsl.filter_query(flt), limit)
        if body is None:
            return []
        reply = await self._call("read", "POST", f"{self._target}/_search", body=body)
        return dsl.parse_hits(reply.body)

    async def find(self, flt: SearchFilter, limit: int) -> list[Hit]:
        reply = await self._call(
            "read", "POST", f"{self._target}/_search", body=dsl.find_search(dsl.filter_query(flt), limit)
        )
        return dsl.parse_hits(reply.body)

    async def count(self, product_id: uuid.UUID | None = None) -> int:
        body = {"query": dsl.product_query(product_id)} if product_id is not None else None
        reply = await self._call("read", "POST", f"{self._target}/_count", body=body)
        return dsl.parse_count(reply.body)

    async def health(self) -> bool:
        try:
            reply = await self._call("health check", "GET", "_cluster/health", accept=(401, 403, 404))
            if reply.status < 300:
                status = reply.body.get("status") if isinstance(reply.body, dict) else None
                return status != "red"
            # a key without the cluster `monitor` privilege: being able to look up our own alias is the signal left
            await self._alias_target("health check")
        except Exception:
            return False
        return True

    # ------------------------------------------------------------------ generations

    async def scan(self, batch: int = 256) -> AsyncIterator[list[StoredPoint]]:
        """Pages by ``search_after`` on the chunk id (a unique key), so a long re-embedding run holds no cursor.

        The concrete index is resolved once: an activation in between must not mix two generations. (A point in
        time would also freeze the view against concurrent writes, but it is not available on every managed service.)"""
        index = self._index if self._pinned else (await self._alias_target("read") or self._index)
        batch = max(
            1, min(batch, dsl.MAX_WINDOW)
        )  # a page is capped by the engine: a larger batch would end the scan early
        after: str | None = None
        while True:
            reply = await self._call("read", "POST", f"{index}/_search", body=dsl.scan_search(batch, after))
            hits = dsl.parse_hits(reply.body)
            if not hits:
                return
            yield [StoredPoint(h.chunk_id, h.payload) for h in hits]
            after = dsl.last_sort_value(reply.body)
            if after is None or len(hits) < batch:
                return

    async def create_generation(self, name: str, dim: int | None = None) -> Self:
        index = dsl.generation_index(self._alias, name)
        new_dim = dim or self._dim
        if not await self._create_index(index, new_dim):
            raise ValueError(f"generation {name} already exists")
        handle = copy.copy(self)  # same client and settings, its own index
        handle._index, handle._dim, handle._pinned, handle._owns_client = index, new_dim, True, False
        return handle

    async def activate_generation(self, generation: VectorStore) -> None:
        if not isinstance(generation, SearchEngineStore):
            raise ValueError("generation was not created by a search engine store")
        index = generation._index
        if not await self._index_exists(index):
            raise ValueError(f"generation {index} does not exist")
        # remove from every index of ours and add to the new one in a single request: atomic on the server
        actions: list[Json] = [
            {"remove": {"index": f"{self._alias}__*", "alias": self._alias, "must_exist": False}},
            {"add": {"index": index, "alias": self._alias}},
        ]
        await self._call("activate generation", "POST", "_aliases", body={"actions": actions})
        self._index = index
        self._dim = generation._dim

    async def drop_generation(self, name: str) -> None:
        index = dsl.generation_index(self._alias, name)
        if index == await self._alias_target("drop generation"):
            raise ValueError("cannot drop the active generation")
        await self._call("drop generation", "DELETE", index, accept=(404,))


class ElasticsearchStore(SearchEngineStore):
    """Elasticsearch 8.11+ (Elastic Cloud, self-managed): ``dense_vector`` kNN plus a ``rank_features`` field."""

    dialect_class = ElasticDialect


class OpenSearchStore(SearchEngineStore):
    """OpenSearch 2.11+ with the k-NN plugin (Amazon OpenSearch Service, self-managed): Lucene-engine kNN."""

    dialect_class = OpenSearchDialect
