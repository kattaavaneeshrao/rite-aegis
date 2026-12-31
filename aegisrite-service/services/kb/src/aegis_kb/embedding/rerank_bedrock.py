"""Reranking with the Amazon Bedrock ``Rerank`` API (Cohere Rerank 3.5, Amazon Rerank 1.0). Select it with
``AEGIS_KB_RERANK_BACKEND=bedrock``.

Request and response shapes follow AWS documentation, read on 2026-10-14:

* https://docs.aws.amazon.com/bedrock/latest/APIReference/API_agent-runtime_Rerank.html
* https://docs.aws.amazon.com/bedrock/latest/userguide/rerank-use.html (the ``rerank`` call, the model ARN form)
* https://docs.aws.amazon.com/bedrock/latest/userguide/rerank-supported.html (models and regions)

The client is ``bedrock-agent-runtime`` (not ``bedrock-runtime``). One call sends the query as
``queries=[{"type": "TEXT", "textQuery": {"text": ...}}]``, the candidates as inline text ``sources``, and
``rerankingConfiguration={"type": "BEDROCK_RERANKING_MODEL", "bedrockRerankingConfiguration": {"modelConfiguration":
{"modelArn": ...}, "numberOfResults": n}}``; the answer is ``results[]`` of ``{index, relevanceScore}`` sorted by
score, where ``index`` is the position of the source in the request.

``AEGIS_KB_RERANK_MODEL`` is required: a model id such as ``cohere.rerank-v3-5:0`` or ``amazon.rerank-v1:0``, from
which the ARN ``arn:aws:bedrock:<region>::foundation-model/<model id>`` is built with the client's region, or a full
ARN, which is used as given. The models exist only in some regions (Cohere Rerank 3.5: ap-northeast-1, ca-central-1,
eu-central-1, us-east-1, us-west-2; Amazon Rerank 1.0: ap-northeast-1, ca-central-1, eu-central-1, us-west-2, not
us-east-1), so a region without the model fails with a ``ResourceNotFoundException`` that names the model. AWS
allows 10 ``Rerank`` requests per second per region and cannot raise that.

Credentials and region come from the standard AWS chain exactly as for the Bedrock embedder (see
:mod:`aegis_kb.embedding.bedrock`); nothing here reads or logs a key. ``AEGIS_KB_RERANK_URL`` and
``AEGIS_KB_RERANK_API_KEY`` are not used.

``AEGIS_KB_RERANK_OPTIONS`` is a JSON object. Keys without an underscore go into ``additionalModelRequestFields``
(the model's own inference parameters, documented by Cohere). Keys that start with an underscore configure this
client and are never sent:

``_region``, ``_profile``, ``_endpoint_url``
    As for the embedder. ``_endpoint_url`` replaces the ``bedrock-agent-runtime`` endpoint.
``_max_attempts``
    Total attempts per request, made by boto3 (``standard`` retry mode). Default 1: like every reranker here this
    does not retry, because a slow reranker retried doubles the user's wait and search degrades gracefully without it.
``_timeout_s``
    Read timeout. Default ``AEGIS_KB_RERANK_TIMEOUT_S``.
``_max_text_chars``
    A candidate longer than this is cut (default 6,000 characters). The API documents no per-document limit in the
    pages read, only a limit of 1,000 sources per request, so this keeps requests small and fast.

``AEGIS_KB_RERANK_BATCH_SIZE`` candidates go in one request (at most 1,000, the API's limit); longer lists are split
and scored batch by batch. Relevance scores are documented as a number the model assigns; they are clamped to 0..1
here, and a candidate the API leaves out scores 0.0.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import CircuitBreaker, RerankError
from aegis_kb.embedding.bedrock import make_client, parse_aws_options, translate_error
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext

MAX_SOURCES = 1000  # Rerank accepts 1 to 1000 sources, and numberOfResults 1 to 1000
MAX_PAGES = (
    5  # follow a nextToken this many times at most: a paid call each, and the page size is not documented
)


def _invalid() -> RerankError:
    return RerankError("Bedrock returned an invalid rerank response")


def _partition(region: str) -> str:
    if region.startswith("us-gov-"):
        return "aws-us-gov"
    if region.startswith("cn-"):
        return "aws-cn"
    return "aws"


class BedrockReranker:
    def __init__(
        self,
        *,
        model: str,
        timeout_s: float = 15.0,
        batch_size: int = 32,
        options: dict[str, Any] | None = None,
        breaker: CircuitBreaker | None = None,
        client: Any = None,
    ) -> None:
        """``client`` is a ready ``bedrock-agent-runtime`` client (tests); without one it is built from the options
        and the standard AWS chain."""
        options = dict(options or {})
        aws = parse_aws_options(
            options,
            setting="RERANK_OPTIONS",
            extra_keys=("_max_text_chars",),
            max_attempts=1,  # no retry beyond what is configured: see the module docstring
            timeout_s=timeout_s,
        )
        max_chars = options.get("_max_text_chars", 6_000)
        if type(max_chars) is not int or max_chars < 1:
            raise ProviderError(f"{ENV_PREFIX}RERANK_OPTIONS: _max_text_chars must be a positive integer")
        if not model.strip():
            raise ProviderError(f"set {ENV_PREFIX}RERANK_MODEL (for example cohere.rerank-v3-5:0)")
        self._client: Any = client or make_client("bedrock-agent-runtime", aws)
        self._owns_client = client is None
        self._region: str | None = getattr(getattr(self._client, "meta", None), "region_name", None)
        self.model = model.strip()
        self._arn = self._model_arn(self.model, self._region)
        self._extra = {k: v for k, v in options.items() if not k.startswith("_")}
        self._max = max_chars
        self._batch = min(batch_size, MAX_SOURCES)
        self._breaker = breaker or CircuitBreaker()
        self._closed = False

    @staticmethod
    def _model_arn(model: str, region: str | None) -> str:
        if model.startswith("arn:"):
            return model
        if not region:
            raise ProviderError(
                "no AWS region to build the model ARN: set AWS_DEFAULT_REGION (or AWS_REGION), _region in "
                f"{ENV_PREFIX}RERANK_OPTIONS, or give {ENV_PREFIX}RERANK_MODEL as a full ARN"
            )
        return f"arn:{_partition(region)}:bedrock:{region}::foundation-model/{model}"

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> BedrockReranker:
        # The Settings default belongs to TEI (a BGE model); it only counts when the operator set it.
        if "rerank_model" not in settings.model_fields_set or not settings.rerank_model.strip():
            raise ProviderError(f"set {ENV_PREFIX}RERANK_MODEL (for example cohere.rerank-v3-5:0)")
        rr = cls(
            model=settings.rerank_model,
            timeout_s=settings.rerank_timeout_s,
            batch_size=settings.rerank_batch_size,
            options=settings.rerank_options,
        )
        ctx.on_close(rr.aclose)
        return rr

    @property
    def breaker(self) -> CircuitBreaker:
        return self._breaker

    async def aclose(self) -> None:
        if self._owns_client and not self._closed:
            self._closed = True
            self._client.close()

    async def health(self) -> bool:
        """The Rerank API has no free probe and a paid call per health check is not acceptable, so this reports
        whether the circuit breaker lets requests through."""
        return self._breaker.state != "open"

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """Scores in input order, each in [0, 1]. Long candidate lists are split into ``batch_size`` requests."""
        scores: list[float] = []
        for i in range(0, len(texts), self._batch):
            scores.extend(await self._rerank_batch(query, texts[i : i + self._batch]))
        return scores

    def _params(self, query: str, texts: list[str]) -> dict[str, Any]:
        model_config: dict[str, Any] = {"modelArn": self._arn}
        if self._extra:
            model_config["additionalModelRequestFields"] = self._extra
        return {
            "queries": [{"type": "TEXT", "textQuery": {"text": query}}],
            "sources": [
                {
                    "type": "INLINE",
                    "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": t[: self._max]}},
                }
                for t in texts
            ],
            "rerankingConfiguration": {
                "type": "BEDROCK_RERANKING_MODEL",
                "bedrockRerankingConfiguration": {
                    "modelConfiguration": model_config,
                    "numberOfResults": len(texts),  # every candidate: the caller applies its own cut-off
                },
            },
        }

    async def _rerank_batch(self, query: str, texts: list[str]) -> list[float]:
        params = self._params(query, texts)
        scores: list[float | None] = [None] * len(texts)  # a candidate the API dropped stays None
        token: str | None = None
        for _ in range(MAX_PAGES):
            page = await self._call({**params, "nextToken": token} if token else params)
            self._read(page, scores)
            token = page.get("nextToken") if isinstance(page, dict) else None
            if not token or all(s is not None for s in scores):
                break
        return [0.0 if s is None else min(1.0, max(0.0, s)) for s in scores]

    async def _call(self, params: dict[str, Any]) -> Any:
        if not self._breaker.allow():
            raise RerankError("Bedrock circuit is open")
        try:
            try:
                page = await asyncio.to_thread(self._client.rerank, **params)
            except (ClientError, BotoCoreError) as exc:
                err, transient = translate_error(
                    exc,
                    RerankError,
                    resource=self.model,
                    region=self._region,
                    throttle_hint="Rerank allows 10 requests per second per region: lower the number of concurrent searches",
                )
                if transient:
                    self._breaker.failure()
                elif isinstance(exc, ClientError):
                    self._breaker.success()  # Bedrock answered: a request we built wrongly says nothing about it
                raise err from exc
            self._breaker.success()
        except BaseException:
            # a half-open probe that ends without a verdict must not leave the breaker waiting for it
            self._breaker.release()
            raise
        return page

    @staticmethod
    def _read(page: Any, scores: list[float | None]) -> None:
        rows = page.get("results") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            raise _invalid()
        for row in rows:
            if not isinstance(row, dict):
                raise _invalid()
            index, score = row.get("index"), row.get("relevanceScore")
            if type(index) is not int or not 0 <= index < len(scores):
                raise _invalid()
            if isinstance(score, bool) or not isinstance(score, int | float) or not math.isfinite(score):
                raise _invalid()
            scores[index] = float(score)
