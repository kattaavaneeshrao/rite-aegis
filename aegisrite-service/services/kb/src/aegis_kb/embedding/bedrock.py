"""Embeddings from Amazon Bedrock: Amazon Titan Text Embeddings and Cohere Embed. Select it with
``AEGIS_KB_EMBED_BACKEND=bedrock``. This module also holds the AWS plumbing the Bedrock reranker shares
(:mod:`aegis_kb.embedding.rerank_bedrock`): options, the boto3 client and the mapping of AWS errors.

Request and response shapes follow AWS documentation, read on 2026-10-14:

* https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-titan-embed-text.html
* https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-embed-v3.html
* https://docs.aws.amazon.com/bedrock/latest/userguide/model-parameters-embed-v4.html
* https://docs.aws.amazon.com/bedrock/latest/APIReference/API_runtime_InvokeModel.html (path, error codes)

Two model families are supported, told apart by the model id; any other id is refused at start-up with the list of
what works. An inference profile id (``us.cohere.embed-v4:0``) or an ARN that contains one of these ids is accepted
and passed to Bedrock unchanged, because ``InvokeModel`` takes both.

Amazon Titan Text Embeddings (``amazon.titan-embed-text-v2:0``, ``amazon.titan-embed-text-v1``)
    One ``inputText`` per ``InvokeModel`` call, so a batch is one call per text, run concurrently. The answer is
    ``{"embedding": [...]}``. V2 takes ``dimensions`` (256, 512 or 1024), sent from ``AEGIS_KB_EMBED_DIM`` when that
    is not 0, and ``normalize``; V1 takes the text only (1536 numbers).
Cohere Embed (``cohere.embed-english-v3``, ``cohere.embed-multilingual-v3``, ``cohere.embed-v4:0``)
    A batch of up to 96 ``texts`` per call, ``input_type`` ``search_document`` when indexing and ``search_query``
    when searching, ``embedding_types: ["float"]``. The answer holds ``embeddings`` as a list of vectors or as
    ``{"float": [...]}``; the documentation shows both for the same request, so both are read. Embed v4 takes
    ``output_dimension`` (256, 512, 1024 or 1536), sent from ``AEGIS_KB_EMBED_DIM`` when that is not 0.

Credentials and region come from the standard AWS chain and are never read, set or logged here: environment
variables, a shared profile, ECS/EKS (IRSA, Pod Identity) or an EC2 instance role. The region is ``_region``, else
the chain's (``AWS_DEFAULT_REGION``, the profile), else ``AWS_REGION``, which boto3 itself ignores but EKS and Lambda
set. ``AEGIS_KB_EMBED_URL`` and ``AEGIS_KB_EMBED_API_KEY`` are not used.

``AEGIS_KB_EMBED_MODEL`` is required. ``AEGIS_KB_EMBED_DIM`` may be 0 (learned from the first answer).
``AEGIS_KB_EMBED_OPTIONS`` is a JSON object. Keys without an underscore are merged into the model's request body
(``{"normalize": false}`` for Titan V2, ``{"truncate": "END"}`` for Cohere); ``AEGIS_KB_EMBED_QUERY_OPTIONS`` is
merged over them for queries. Keys that start with an underscore configure this client and are never sent:

``_region``, ``_profile``
    The AWS region and the shared-config profile to use.
``_endpoint_url``
    Another endpoint: a VPC interface endpoint, a proxy, or a local server in tests.
``_max_attempts``
    Total attempts per request, made by boto3 in its ``standard`` retry mode (backoff, throttling aware). Default 3.
``_timeout_s``
    Read timeout. Default ``AEGIS_KB_EMBED_TIMEOUT_S``. The connect timeout is at most 5 s.
``_concurrency``
    Most ``InvokeModel`` calls in flight at once (default 8), shared by ingestion and queries.

Failures are mapped to :class:`~aegis_kb.embedding.base.EmbeddingError`: throttling, timeouts and server errors are
transient and count towards the circuit breaker; access denied, a rejected request and missing credentials are
not retried, do not trip the breaker and say what to change. Messages never contain credentials.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    NoRegionError,
    PartialCredentialsError,
    ProfileNotFound,
)

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import CircuitBreaker, EmbeddingError, RerankError
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext

MAX_COHERE_TEXTS = 96  # Cohere Embed on Bedrock refuses a longer ``texts`` array
TITAN_V2_DIMS = (256, 512, 1024)
COHERE_V4_DIMS = (256, 512, 1024, 1536)

AWS_KEYS = ("_region", "_profile", "_endpoint_url", "_max_attempts", "_timeout_s")

# Error codes by what to do about them. The first two groups are worth another try later.
_THROTTLED = frozenset(
    {
        "ThrottlingException",
        "ThrottledException",
        "TooManyRequestsException",
        "ModelNotReadyException",
        "ServiceQuotaExceededException",  # HTTP 400, but the documentation says to resubmit later
    }
)
_UNAVAILABLE = frozenset(
    {
        "ModelTimeoutException",
        "ServiceUnavailableException",
        "InternalServerException",
        "ModelErrorException",
        "BadGatewayException",
        "DependencyFailedException",
    }
)
_DENIED = frozenset(
    {
        "AccessDeniedException",
        "UnrecognizedClientException",
        "ExpiredTokenException",
        "InvalidSignatureException",
    }
)
_TRANSIENT_STATUS = frozenset({408, 424, 429, 500, 502, 503, 504})
_ACCESS_KEY_ID = re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA)[A-Z0-9]{12,}\b")


@dataclass(frozen=True)
class AwsOptions:
    region: str | None
    profile: str | None
    endpoint_url: str | None
    max_attempts: int
    timeout_s: float


def parse_aws_options(
    options: dict[str, Any],
    *,
    setting: str,
    extra_keys: tuple[str, ...] = (),
    max_attempts: int,
    timeout_s: float,
) -> AwsOptions:
    """Validate the ``_`` keys every Bedrock client shares. ``setting`` names the variable in error messages."""
    label = f"{ENV_PREFIX}{setting}"
    allowed = (*AWS_KEYS, *extra_keys)
    unknown = sorted(k for k in options if k.startswith("_") and k not in allowed)
    if unknown:
        raise ProviderError(
            f"unknown {label} key(s) {', '.join(unknown)}; the reserved keys are {', '.join(allowed)}"
        )

    def text(key: str) -> str | None:
        value = options.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ProviderError(f"{label}: {key} must be a non-empty string")
        return value

    attempts = options.get("_max_attempts", max_attempts)
    if type(attempts) is not int or not 1 <= attempts <= 10:
        raise ProviderError(f"{label}: _max_attempts must be a whole number from 1 to 10")
    timeout = options.get("_timeout_s", timeout_s)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout <= 0:
        raise ProviderError(f"{label}: _timeout_s must be a positive number of seconds")
    return AwsOptions(text("_region"), text("_profile"), text("_endpoint_url"), attempts, float(timeout))


def make_client(service: str, opts: AwsOptions, *, pool: int = 10) -> Any:
    """A boto3 client for ``service``. It is typed ``Any`` because this project ships boto3 type stubs for S3 only.

    Nothing is sent and no credentials are looked up until the first request, so building one is cheap and offline.
    """
    import boto3
    from botocore.config import Config

    try:
        session = boto3.Session(profile_name=opts.profile, region_name=opts.region)
        # the stubs overload client() on literal service names only; ``service`` is one of two fixed strings
        client: Any = session.client(  # type: ignore[call-overload]
            service,
            region_name=session.region_name or os.environ.get("AWS_REGION") or None,
            endpoint_url=opts.endpoint_url,
            config=Config(
                retries={"total_max_attempts": opts.max_attempts, "mode": "standard"},
                connect_timeout=min(
                    5.0, opts.timeout_s
                ),  # a dead endpoint must not hold a request for boto's 60 s
                read_timeout=opts.timeout_s,
                max_pool_connections=pool,
                user_agent_extra="aegis-kb",
            ),
        )
    except ProfileNotFound as exc:
        raise ProviderError(
            f"AWS profile {opts.profile!r} not found: check _profile and ~/.aws/config"
        ) from exc
    except NoRegionError as exc:
        raise ProviderError(
            "no AWS region: set AWS_DEFAULT_REGION (or AWS_REGION), a region in the profile, or _region in the options"
        ) from exc
    except BotoCoreError as exc:
        raise ProviderError(f"cannot create the AWS client ({type(exc).__name__})") from exc
    return client


def _scrub(message: str) -> str:
    """A short AWS message without anything shaped like an access key id."""
    return _ACCESS_KEY_ID.sub("***", message).strip()[:200]


def translate_error[E: (EmbeddingError, RerankError)](
    exc: BotoCoreError | ClientError,
    error_cls: type[E],
    *,
    resource: str,
    region: str | None,
    throttle_hint: str,
) -> tuple[E, bool]:
    """The error to raise for a boto failure, and whether it is transient (worth counting for the breaker)."""
    where = f"{resource} in {region}" if region else resource
    if isinstance(exc, ClientError):
        info = exc.response.get("Error", {})
        code = str(info.get("Code") or "Unknown")
        detail = _scrub(str(info.get("Message") or ""))
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if code in _THROTTLED:
            return error_cls(f"Bedrock throttled the request ({code}): {throttle_hint}"), True
        if code in _DENIED:
            return (
                error_cls(
                    f"Bedrock denied access ({code}): the AWS identity needs bedrock:InvokeModel (or "
                    f"bedrock:Rerank) on {where}, and the model must be enabled for this account. {detail}"
                ),
                False,
            )
        if code in _UNAVAILABLE or status in _TRANSIENT_STATUS:
            return error_cls(f"Bedrock failed ({code}, HTTP {status}); it will be tried again later"), True
        if code == "ResourceNotFoundException":
            return (
                error_cls(
                    f"Bedrock does not know {where} ({code}): check the model id and the region. {detail}"
                ),
                False,
            )
        return (
            error_cls(
                f"Bedrock rejected the request ({code}, HTTP {status}): check the model id, the dimensions "
                f"and the input length. {detail}"
            ),
            False,
        )
    if isinstance(exc, NoCredentialsError | PartialCredentialsError):
        return (
            error_cls(
                "no usable AWS credentials: provide them through the standard chain (AWS_ACCESS_KEY_ID and "
                "AWS_SECRET_ACCESS_KEY, AWS_PROFILE, or an instance or IRSA role)"
            ),
            False,
        )
    return error_cls(f"could not reach Bedrock ({type(exc).__name__})"), True


class Family(StrEnum):
    TITAN_V1 = "titan_v1"
    TITAN_V2 = "titan_v2"
    COHERE_V3 = "cohere_v3"
    COHERE_V4 = "cohere_v4"


def family_of(model: str) -> Family:
    """The model family, from a model id, an inference profile id or an ARN that contains one."""
    m = model.lower()
    if "amazon.titan-embed-text-v2" in m:
        return Family.TITAN_V2
    if "amazon.titan-embed-text-v1" in m:
        return Family.TITAN_V1
    if "cohere.embed-v4" in m:
        return Family.COHERE_V4
    if "cohere.embed-english-v3" in m or "cohere.embed-multilingual-v3" in m:
        return Family.COHERE_V3
    raise ProviderError(
        f"Bedrock embedding model {model!r} is not supported: use amazon.titan-embed-text-v2:0, "
        "amazon.titan-embed-text-v1, cohere.embed-english-v3, cohere.embed-multilingual-v3 or "
        "cohere.embed-v4:0 (or an inference profile or ARN containing one of them)"
    )


def _fields(family: Family, body: dict[str, Any], dim: int) -> dict[str, Any]:
    """The request fields besides the text(s) and the input type, for one family."""
    fields = dict(body)
    if family is Family.TITAN_V1:
        if fields:
            raise ProviderError(
                f"{ENV_PREFIX}EMBED_OPTIONS: amazon.titan-embed-text-v1 takes no parameters besides the text"
            )
        return fields
    sizes: tuple[int, ...]
    if family is Family.TITAN_V2:
        if dim:
            fields.setdefault("dimensions", dim)
        sizes, key = TITAN_V2_DIMS, "dimensions"
    else:
        fields.setdefault("embedding_types", ["float"])
        if family is Family.COHERE_V4 and dim:
            fields.setdefault("output_dimension", dim)
        sizes, key = COHERE_V4_DIMS, "output_dimension"
    if key in fields and fields[key] not in sizes:
        raise ProviderError(
            f"{key} {fields[key]!r} is not one of the sizes this model produces: {', '.join(map(str, sizes))}"
        )
    return fields


class BedrockEmbedder(BatchingEmbedder):
    def __init__(
        self,
        *,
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
        client: Any = None,
    ) -> None:
        """``client`` is a ready ``bedrock-runtime`` client (tests, or an application that owns its boto3 session);
        without one, a client is built from the options and the standard AWS chain."""
        options = dict(options or {})
        query_options = dict(query_options or {})
        self._family = family_of(model)
        aws = parse_aws_options(
            options,
            setting="EMBED_OPTIONS",
            extra_keys=("_concurrency",),
            max_attempts=3,
            timeout_s=timeout_s,
        )
        unknown = sorted(k for k in query_options if k.startswith("_"))
        if unknown:
            raise ProviderError(
                f"{ENV_PREFIX}EMBED_QUERY_OPTIONS: {', '.join(unknown)} cannot be set per query; put it in "
                f"{ENV_PREFIX}EMBED_OPTIONS"
            )
        concurrency = options.get("_concurrency", 8)
        if type(concurrency) is not int or concurrency < 1:
            raise ProviderError(f"{ENV_PREFIX}EMBED_OPTIONS: _concurrency must be a positive integer")
        body = {k: v for k, v in options.items() if not k.startswith("_")}
        self._doc_fields = _fields(self._family, body, dim)
        self._query_fields = _fields(self._family, {**body, **query_options}, dim)
        cohere = self._family in (Family.COHERE_V3, Family.COHERE_V4)
        super().__init__(
            model=model,
            version=version,
            dim=dim,
            batch_size=min(batch_size, MAX_COHERE_TEXTS) if cohere else batch_size,
            query_template=query_template,
            ingest_concurrency=ingest_concurrency,
            interactive_concurrency=interactive_concurrency,
        )
        self._client: Any = client or make_client("bedrock-runtime", aws, pool=concurrency)
        self._owns_client = client is None
        self._region: str | None = getattr(getattr(self._client, "meta", None), "region_name", None)
        self._breaker = breaker or CircuitBreaker()
        # boto3 is synchronous and one client is safe to share between threads; this bounds the threads in use
        self._slots = asyncio.Semaphore(concurrency)
        self._closed = False

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> BedrockEmbedder:
        if "embed_model" not in settings.model_fields_set or not settings.embed_model.strip():
            raise ProviderError(f"set {ENV_PREFIX}EMBED_MODEL (for example amazon.titan-embed-text-v2:0)")
        emb = cls(
            model=settings.embed_model.strip(),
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
        return self._breaker

    async def aclose(self) -> None:
        if self._owns_client and not self._closed:
            self._closed = True
            self._client.close()

    # health() is the inherited one: Bedrock has no call that checks the model and the permission together except
    # embedding a short text, which costs a few tokens.

    def _invoke_sync(self, body: dict[str, Any]) -> bytes:
        resp = self._client.invoke_model(
            modelId=self.model,
            body=json.dumps(body),
            contentType="application/json",
            accept="application/json",
        )
        return bytes(resp["body"].read())

    async def _invoke(self, body: dict[str, Any]) -> Any:
        if not self._breaker.allow():
            raise EmbeddingError("Bedrock circuit is open")
        try:
            async with self._slots:
                try:
                    raw = await asyncio.to_thread(self._invoke_sync, body)
                except (ClientError, BotoCoreError) as exc:
                    err, transient = translate_error(
                        exc,
                        EmbeddingError,
                        resource=self.model,
                        region=self._region,
                        throttle_hint=f"lower {ENV_PREFIX}EMBED_INGEST_CONCURRENCY or ask AWS for a higher quota",
                    )
                    if transient:
                        self._breaker.failure()
                    elif isinstance(exc, ClientError):
                        self._breaker.success()  # Bedrock answered: a request we built wrongly says nothing about it
                    raise err from exc
            self._breaker.success()
        except BaseException:
            # a half-open probe that ends without a verdict (no credentials, cancelled by a timeout above us) must not
            # leave the breaker waiting for it
            self._breaker.release()
            raise
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise EmbeddingError("Bedrock returned a body that is not JSON") from exc

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        fields = self._query_fields if is_query else self._doc_fields
        if self._family in (Family.TITAN_V1, Family.TITAN_V2):
            answers = await asyncio.gather(
                *(self._invoke({"inputText": t, **fields}) for t in batch), return_exceptions=True
            )
            for answer in answers:
                if isinstance(answer, BaseException):
                    raise answer
            return self._finish(self._titan_vectors(answers), len(batch))
        data = await self._invoke(
            {
                "texts": batch,
                "input_type": "search_query" if is_query else "search_document",
                **fields,
            }
        )
        return self._finish(self._cohere_vectors(data), len(batch))

    @staticmethod
    def _titan_vectors(answers: list[Any]) -> list[Any]:
        try:
            return [a["embedding"] for a in answers]
        except (KeyError, TypeError) as exc:
            raise EmbeddingError(
                "Bedrock returned an unexpected response: want {'embedding': [...]} (Titan V2 omits it when "
                "embeddingTypes asks for binary only)"
            ) from exc

    @staticmethod
    def _cohere_vectors(data: Any) -> Any:
        try:
            vectors = data["embeddings"]
            # a plain list for the default float type, an object keyed by type when embedding_types is given
            return vectors["float"] if isinstance(vectors, dict) else vectors
        except (KeyError, TypeError) as exc:
            raise EmbeddingError(
                "Bedrock returned an unexpected response: want {'embeddings': [[...]]} or "
                "{'embeddings': {'float': [[...]]}} (embedding_types must include float)"
            ) from exc
