"""The gateway: verifies each caller, applies Step 1 checks, and re-signs requests onward."""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
import redis.asyncio
from fastapi import FastAPI, Request, Response
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from redis.exceptions import RedisError
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sdlc_public_api import checks, docs, metrics
from sdlc_public_api.allowlist import AllowList, AllowListUnavailableError
from sdlc_public_api.jwks import JwksCache, JwksUnavailableError
from sdlc_public_api.jws import TokenError, check_body, make_token, peek_issuer, peek_kid, verify_signed
from sdlc_public_api.keys import LocalKeySigner, Signer, public_jwks, read_extra_jwks
from sdlc_public_api.logs import bound, log_context
from sdlc_public_api.settings import Settings

logger = logging.getLogger(__name__)

_FORWARDED_HEADERS = ("content-type", "idempotency-key", "accept")
# what an upstream's answer may tell the caller besides its body; nothing that names an internal host or sets state
_RETURNED_HEADERS = ("content-type", "retry-after", "cache-control", "etag", "last-modified")
_ALL_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
_DEFAULT_TIMEOUT = 30.0
_LLM_TIMEOUT = 120.0
_LLM_PATH_PREFIX = "/api/v1/internal/llm/"
# a caller's request id is kept only when it is short and plain (it goes into logs and headers)
_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")
# actions on a work item that start or continue work: its repository must still be allowed for the client
_WORKING_ACTIONS = frozenset({"answers", "changes-requested", "revert"})


class GatewayError(Exception):
    """An error that is returned to the caller in the standard envelope."""

    def __init__(self, status: int, code: str, message: str, *, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retry_after = retry_after


class _BodyTooLargeError(Exception):
    """Raised when a request body grows past the size limit while the app reads it."""


def _error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"success": False, "data": None, "error": {"code": code, "message": message}},
        headers=headers,
    )


def _too_large() -> JSONResponse:
    return _error(413, "body_too_large", "Request body is too large")


@dataclass(frozen=True)
class _Group:
    """One class of caller: who it must be and where its public keys are."""

    issuer: str
    jwks_url: str


def _bearer_token(request: Request) -> str:
    header = request.headers.get("authorization")
    if header is None:
        raise TokenError("malformed", "no Authorization header")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token or token != token.strip() or " " in token:
        raise TokenError("malformed", "Authorization must be `Bearer <token>`")
    return token


def _upstream_path(request: Request) -> str:
    """The request path as received (still percent-encoded), refusing dot segments."""
    raw = request.scope.get("raw_path")
    path = raw.decode("latin-1").split("?", 1)[0] if isinstance(raw, bytes) else request.url.path
    for segment in unquote(path).replace("\\", "/").split("/"):
        if segment in {".", ".."}:
            raise GatewayError(400, "invalid_path", "Path is not valid")
    return path


def _query_suffix(request: Request) -> str:
    query = request.scope.get("query_string", b"")
    return "?" + query.decode("latin-1") if query else ""


def _declared_length(scope: Scope) -> int | None:
    """The Content-Length the caller sent, or None if it is missing, repeated or not a plain number."""
    values = [value for name, value in scope["headers"] if name == b"content-length"]
    if len(values) != 1 or not values[0].isdigit():
        return None
    return int(values[0])


class _BodyLimit:
    """ASGI middleware that refuses request bodies over the limit before routing, auth or forwarding.

    Model calls (paths under `/api/v1/internal/llm/`) get `llm_max_bytes`; every other path gets `max_bytes`.
    A declared Content-Length over the limit is refused at once. Otherwise the bytes are counted as the app
    reads them, which also catches a body that has no Content-Length or is longer than it declares.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int, llm_max_bytes: int) -> None:
        self._app = app
        self._max_bytes = max_bytes
        self._llm_max_bytes = llm_max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        path: str = scope["path"]
        limit = self._llm_max_bytes if path.startswith(_LLM_PATH_PREFIX) else self._max_bytes
        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await _too_large()(scope, receive, send)
            return
        received = 0

        async def counting_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLargeError()
            return message

        await self._app(scope, counting_receive, send)


class _RequestContext:
    """ASGI middleware around everything: a request id (the caller's `X-Request-ID` when it is plain, else a new one)
    on every log line and on the answer, safe answer headers, one access log line and the request counters."""

    def __init__(self, app: ASGIApp, *, store: redis.asyncio.Redis) -> None:
        self._app = app
        self._store = store

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        given = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"x-request-id"), "")
        request_id = given if _REQUEST_ID.fullmatch(given) else uuid.uuid4().hex
        status = 500
        started = time.perf_counter()

        async def send_with_headers(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["x-request-id"] = request_id
                headers["x-content-type-options"] = "nosniff"
            await send(message)

        group = metrics.route_group(scope["path"])
        with log_context(request_id=request_id):
            try:
                await self._app(scope, receive, send_with_headers)
            finally:
                await metrics.count_request(self._store, group, status)
                logger.info(
                    "request",
                    extra={
                        "context": {
                            "method": scope["method"],
                            "path": scope["path"],
                            "route": group,
                            "status": status,
                            "ms": round((time.perf_counter() - started) * 1000, 1),
                        }
                    },
                )


def create_app(
    settings: Settings,
    *,
    http: httpx.AsyncClient | None = None,
    redis: redis.asyncio.Redis | None = None,
    signer: Signer | None = None,
) -> FastAPI:
    """Build the gateway.

    Args:
        settings: Gateway configuration.
        http: Shared client for JWKS fetches and forwarding; created (and closed on shutdown) if omitted.
        redis: Replay and counter store; created from `settings.redis_url` if omitted.
        signer: Gateway signing key; loaded from `settings.signing_key_file` if omitted.
    """
    owns_http = http is None
    owns_redis = redis is None
    client = http or httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT)
    store = redis or redis_from_url(settings.redis_url)
    gateway_signer: Signer = signer or LocalKeySigner.from_file(settings.signing_key_file, settings.signing_key_id)
    published = public_jwks(gateway_signer, read_extra_jwks(settings.extra_jwks_file))
    jwks = JwksCache(
        client,
        settings.jwks_cache_seconds,
        refetch_seconds=settings.jwks_refetch_seconds,
        stale_seconds=settings.jwks_stale_seconds,
    )
    allow_list = AllowList(store, lambda: settings.repositories_file)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if owns_http:
            await client.aclose()
        if owns_redis:
            await store.aclose()

    app = FastAPI(title="SDLC Public API", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_BodyLimit, max_bytes=settings.max_body_bytes, llm_max_bytes=settings.max_llm_body_bytes)
    # added last, so it is the outermost: a body refused as too large still gets its request id and is counted
    app.add_middleware(_RequestContext, store=store)

    from_aegis = _Group(settings.aegis_client_id, settings.aegis_jwks_url)
    from_sdlc = _Group(settings.sdlc_service_id, settings.sdlc_jwks_url)

    @app.exception_handler(GatewayError)
    async def _gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        await metrics.count_refusal(store, exc.code)
        headers = {"retry-after": str(exc.retry_after)} if exc.retry_after is not None else None
        return _error(exc.status, exc.code, exc.message, headers)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
        return _error(exc.status_code, code, "Not found" if exc.status_code == 404 else "Request refused")

    @app.exception_handler(_BodyTooLargeError)
    async def _body_too_large(_: Request, exc: _BodyTooLargeError) -> JSONResponse:
        await metrics.count_refusal(store, "body_too_large")
        return _too_large()

    def _auth_failed(code: str) -> GatewayError:
        return GatewayError(401, code, "Authentication failed")

    def _refused(failure: checks.CheckFailure) -> GatewayError:
        seconds = 60 - int(time.time()) % 60 if failure.code == "rate_limited" else None
        return GatewayError(failure.status, failure.code, failure.message, retry_after=seconds)

    async def authenticate(request: Request, group: _Group) -> tuple[dict[str, Any], bytes]:
        """Verify the caller's token for this route, then read the body and check it, and burn the token's `jti`.

        The token (signature, issuer, audience, times, method and path) and the caller's rate are checked before the
        body is read, so an unknown caller cannot make the gateway take in a body. Returns the claims and the body.
        """
        try:
            token = _bearer_token(request)
            if peek_issuer(token) != group.issuer:
                raise TokenError("wrong_issuer", "token is from another caller group")
            try:
                key_set = await jwks.get(group.jwks_url, peek_kid(token))
            except JwksUnavailableError as exc:
                logger.error("caller key set unavailable", extra={"context": {"error": str(exc)}})
                raise GatewayError(503, "jwks_unavailable", "Authentication unavailable") from exc
            claims = verify_signed(
                token,
                key_set,
                expected_iss=group.issuer,
                expected_aud=settings.service_id,
                max_lifetime=settings.token_lifetime_seconds,
                skew=settings.clock_skew_seconds,
                method=request.method,
                path=_upstream_path(request),
                require_binding=settings.require_request_binding,
            )
        except TokenError as exc:
            raise _auth_failed(exc.code) from exc
        try:
            await checks.check_rate(store, claims["iss"], settings.rate_limit_per_minute)
        except checks.CheckFailure as failure:
            raise _refused(failure) from failure
        body = await request.body()
        try:
            check_body(claims, body)
        except TokenError as exc:
            raise _auth_failed(exc.code) from exc
        ttl = max(1, int(claims["exp"] - time.time()) + settings.clock_skew_seconds)
        try:
            fresh = await store.set(f"jti:{claims['iss']}:{claims['jti']}", "1", nx=True, ex=ttl)
        except Exception as exc:
            logger.error("replay store unavailable", extra={"context": {"error": type(exc).__name__}})
            raise GatewayError(503, "store_unavailable", "Authentication unavailable") from exc
        if not fresh:
            raise _auth_failed("replayed")
        return claims, body

    def _gateway_token(*, audience: str, body: bytes, method: str, url: str, jti: str | None = None) -> str:
        token, _ = make_token(
            gateway_signer,
            iss=settings.service_id,
            aud=audience,
            body=body,
            lifetime=settings.token_lifetime_seconds,
            jti=jti,
            method=method,
            path=urlsplit(url).path,
        )
        return token

    def _trace_headers() -> dict[str, str]:
        request_id = bound().get("request_id")
        return {"x-request-id": request_id} if request_id else {}

    async def forward(
        request: Request,
        body: bytes,
        *,
        url: str,
        audience: str,
        timeout: float,
        jti: str | None = None,
    ) -> Response:
        token = _gateway_token(audience=audience, body=body, method=request.method, url=url, jti=jti)
        headers = {name: value for name, value in request.headers.items() if name.lower() in _FORWARDED_HEADERS}
        headers["authorization"] = f"Bearer {token}"
        headers.update(_trace_headers())
        outgoing = client.build_request(request.method, url, content=body, headers=headers, timeout=timeout)
        try:
            upstream = await client.send(outgoing, stream=True)
        except httpx.HTTPError as exc:
            logger.error("upstream unreachable", extra={"context": {"error": type(exc).__name__}})
            raise GatewayError(502, "upstream_unavailable", "Upstream service unavailable") from exc
        try:
            content = bytearray()
            async for chunk in upstream.aiter_bytes():
                content.extend(chunk)
                if len(content) > settings.max_response_bytes:
                    logger.error("upstream answer too large", extra={"context": {"limit": settings.max_response_bytes}})
                    raise GatewayError(502, "upstream_response_too_large", "Upstream answer is too large")
        except httpx.HTTPError as exc:
            logger.error("upstream answer broken off", extra={"context": {"error": type(exc).__name__}})
            raise GatewayError(502, "upstream_unavailable", "Upstream service unavailable") from exc
        finally:
            await upstream.aclose()
        returned = {name: upstream.headers[name] for name in _RETURNED_HEADERS if name in upstream.headers}
        return Response(content=bytes(content), status_code=upstream.status_code, headers=returned)

    async def proxy_to_sdlc(request: Request, body: bytes) -> Response:
        return await forward(
            request,
            body,
            url=settings.sdlc_base_url.rstrip("/") + _upstream_path(request) + _query_suffix(request),
            audience=settings.sdlc_service_id,
            timeout=_DEFAULT_TIMEOUT,
        )

    async def proxy_to_aegis(request: Request, body: bytes) -> Response:
        path = _upstream_path(request)
        return await forward(
            request,
            body,
            url=settings.aegis_base_url.rstrip("/") + path + _query_suffix(request),
            audience=settings.aegis_client_id,
            timeout=_LLM_TIMEOUT if path.startswith(_LLM_PATH_PREFIX) else _DEFAULT_TIMEOUT,
        )

    async def item_full_name(item_id: str) -> str | None:
        """The `owner/name` of a work item, asked of the SDLC service (None when it has no such item)."""
        url = f"{settings.sdlc_base_url.rstrip('/')}/v1/work-items/{quote(item_id, safe='')}"
        token = _gateway_token(audience=settings.sdlc_service_id, body=b"", method="GET", url=url)
        headers = {"authorization": f"Bearer {token}", "accept": "application/json", **_trace_headers()}
        try:
            response = await client.get(url, headers=headers, timeout=_DEFAULT_TIMEOUT)
        except httpx.HTTPError as exc:
            raise GatewayError(502, "upstream_unavailable", "Upstream service unavailable") from exc
        if response.status_code != 200:
            return None
        try:
            data: Any = response.json().get("data")
        except (ValueError, AttributeError):
            return None
        repository = data.get("repository") if isinstance(data, dict) else None
        return repository if isinstance(repository, str) else None

    async def check_item_allowed(client_id: str, item_id: str) -> None:
        """Refuse an action that starts or continues work on an item whose repository is no longer allowed."""
        try:
            key = await checks.remembered_repository(store, client_id, item_id)
            full_name = None if key is not None else await item_full_name(item_id)
            if key is None and full_name is None:
                return  # no such item: the SDLC service answers 404
            await checks.check_item_repository_allowed(allow_list, client_id, key, full_name)
        except checks.CheckFailure as failure:
            raise _refused(failure) from failure

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", response_model=None)
    async def readyz() -> JSONResponse:
        """Ready when Redis (replay store, counters, allow-list) answers."""
        try:
            await store.ping()
        except (RedisError, OSError):
            return _error(503, "not_ready", "Redis is not reachable")
        return JSONResponse({"status": "ready"})

    @app.get("/.well-known/jwks.json")
    async def jwks_document() -> dict[str, Any]:
        return published

    if settings.metrics_token is not None:
        expected = f"Bearer {settings.metrics_token.get_secret_value()}".encode()

        @app.get("/metrics", include_in_schema=False, response_model=None)
        async def metrics_document(request: Request) -> Response:
            given = request.headers.get("authorization", "").encode()
            if not hmac.compare_digest(given, expected):
                raise GatewayError(401, "unauthorized", "Authentication failed")
            try:
                text = await metrics.render(store)
            except Exception as exc:
                raise GatewayError(503, "store_unavailable", "Metrics unavailable") from exc
            return PlainTextResponse(text, media_type="text/plain; version=0.0.4")

    # The routes below forward raw bodies, so FastAPI's generated schema would say nothing; the docs page shows the
    # hand-written contract instead (as this gateway serves it), and only when PUBLIC_API_OPENAPI_FILE is set.
    if settings.openapi_file is not None:
        document = docs.gateway_document(settings.openapi_file)

        @app.get("/openapi.json", include_in_schema=False)
        async def openapi_document() -> dict[str, Any]:
            return document

        @app.get("/docs", include_in_schema=False)
        async def docs_page() -> HTMLResponse:
            return get_swagger_ui_html(
                openapi_url="/openapi.json",
                title=docs.TITLE,
                swagger_ui_parameters={"filter": True, "displayRequestDuration": True, "defaultModelsExpandDepth": 0},
            )

    # ---- from Aegis -------------------------------------------------------------------------

    @app.post("/v1/work-items", response_model=None)
    async def create_work_item(request: Request) -> Response:
        claims, body = await authenticate(request, from_aegis)
        client_id: str = claims["iss"]
        try:
            fields = checks.parse_work_item(body)
            await checks.check_repository_allowed(fields, allow_list, client_id)
            checks.check_distinct_people(fields)
            await checks.check_approval(
                fields,
                http=client,
                signer=gateway_signer,
                service_id=settings.service_id,
                aegis_client_id=settings.aegis_client_id,
                aegis_base_url=settings.aegis_base_url,
                lifetime=settings.token_lifetime_seconds,
            )
            idempotency_key = request.headers.get("idempotency-key", "")
            claim = await checks.claim_approval(store, client_id, fields.approval_id, idempotency_key)
            try:
                slot = await checks.reserve_daily_slot(store, client_id, fields.repository_key, settings.daily_pr_limit)
            except checks.CheckFailure:
                if claim is not None:
                    await checks.release_approval(store, claim, idempotency_key)
                raise
        except checks.CheckFailure as failure:
            raise _refused(failure) from failure
        try:
            response = await proxy_to_sdlc(request, body)
        except Exception:
            await checks.release_daily_slot(store, slot)
            if claim is not None:
                await checks.release_approval(store, claim, idempotency_key)
            raise
        if response.status_code != 202:
            # a repeat (200) or a refusal created nothing: the slot goes back
            await checks.release_daily_slot(store, slot)
        if claim is not None and response.status_code not in (200, 202):
            await checks.release_approval(store, claim, idempotency_key)
        item_id = _item_id(response) if response.status_code in (200, 202) else None
        if item_id is not None:
            await checks.remember_item(store, client_id, item_id, fields.repository_key)
        return response

    # Repository registration: the SDLC service validates and stores; the gateway keeps its allow-list in step.
    async def repository_call(request: Request) -> tuple[Response, str, checks.RepositoryFields | None]:
        claims, body = await authenticate(request, from_aegis)
        return await proxy_to_sdlc(request, body), claims["iss"], checks.parse_repository(body)

    async def allow_list_changed(
        change: Callable[[str, str], Awaitable[None]], client_id: str, repository: str
    ) -> None:
        try:
            await change(client_id, repository)
        except AllowListUnavailableError as exc:
            # registering and removing are idempotent: the caller can send the same request again
            raise GatewayError(503, "allow_list_unavailable", "Allowed repositories could not be updated") from exc

    @app.post("/v1/repositories/check", response_model=None)
    async def check_repository(request: Request) -> Response:
        response, _, _ = await repository_call(request)
        return response

    @app.post("/v1/repositories/register", response_model=None)
    async def register_repository(request: Request) -> Response:
        claims, body = await authenticate(request, from_aegis)
        client_id = claims["iss"]
        repository = checks.parse_repository(body)
        if repository is not None and not allow_list.operator_permits(client_id, repository.key):
            # the operator's file is the upper bound: the caller it restricts cannot extend it
            raise GatewayError(
                403,
                "repository_not_permitted_by_operator",
                "The operator's repository list does not include this repository",
            )
        response = await proxy_to_sdlc(request, body)
        if response.status_code == 200 and repository is not None:
            # the default daily pull request limit applies to it like to every repository
            await allow_list_changed(allow_list.add, client_id, repository.key)
        return response

    @app.post("/v1/repositories/remove", response_model=None)
    async def remove_repository(request: Request) -> Response:
        response, client_id, repository = await repository_call(request)
        if response.status_code in (200, 404) and repository is not None and repository.environment is None:
            await allow_list_changed(allow_list.remove, client_id, repository.key)
        return response

    async def aegis_route(request: Request, path: str) -> Response:
        if not path.strip("/"):
            # `/v1/work-items/` must not reach the SDLC service without the Step 1 checks.
            raise GatewayError(404, "not_found", "Not found")
        claims, body = await authenticate(request, from_aegis)
        parts = path.strip("/").split("/")
        if (
            request.method == "POST"
            and request.url.path.startswith("/v1/work-items/")
            and len(parts) == 2
            and parts[1] in _WORKING_ACTIONS
        ):
            await check_item_allowed(claims["iss"], parts[0])
        return await proxy_to_sdlc(request, body)

    @app.api_route("/v1/work-items/{path:path}", methods=_ALL_METHODS, response_model=None)
    async def work_item_paths(request: Request, path: str) -> Response:
        return await aegis_route(request, path)

    @app.api_route("/v1/incidents/{path:path}", methods=_ALL_METHODS, response_model=None)
    async def incident_paths(request: Request, path: str) -> Response:
        return await aegis_route(request, path)

    @app.get("/v1/events", response_model=None)
    async def events(request: Request) -> Response:
        _, body = await authenticate(request, from_aegis)
        return await proxy_to_sdlc(request, body)

    # ---- from the SDLC service ----------------------------------------------------------------

    async def sdlc_route(request: Request) -> Response:
        _, body = await authenticate(request, from_sdlc)
        return await proxy_to_aegis(request, body)

    @app.api_route("/api/v1/sdlc/{path:path}", methods=_ALL_METHODS, response_model=None)
    async def sdlc_calls(request: Request, path: str) -> Response:
        return await sdlc_route(request)

    @app.api_route("/api/v1/internal/llm/{path:path}", methods=_ALL_METHODS, response_model=None)
    async def llm_calls(request: Request, path: str) -> Response:
        return await sdlc_route(request)

    @app.post("/v1/client-events", response_model=None)
    async def client_events(request: Request) -> Response:
        claims, body = await authenticate(request, from_sdlc)
        # Aegis dedupes events on the token's jti, so the original id is kept.
        return await forward(
            request,
            body,
            url=settings.aegis_events_url,
            audience=settings.aegis_client_id,
            timeout=_DEFAULT_TIMEOUT,
            jti=claims["jti"],
        )

    return app


def _item_id(response: Response) -> str | None:
    """The id of the work item the SDLC service answered with, if its answer names one."""
    try:
        document: Any = json.loads(bytes(response.body))
    except ValueError:
        return None
    data = document.get("data") if isinstance(document, dict) else None
    item_id = data.get("id") if isinstance(data, dict) else None
    return item_id if isinstance(item_id, str) and item_id else None


def redis_from_url(url: str) -> redis.asyncio.Redis:
    """Create the Redis client used when none is injected."""
    return redis.asyncio.Redis.from_url(url)
