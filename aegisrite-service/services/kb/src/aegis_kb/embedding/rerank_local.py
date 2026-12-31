"""A cross-encoder reranker that runs inside this process (``AEGIS_KB_RERANK_BACKEND=local``).

It uses ``sentence_transformers.CrossEncoder``, which brings PyTorch, so it is an optional extra
(``pip install 'aegis-kb[local]'``) and is imported when the reranker is built, never at module import. Use it
where running a second model server is not worth it; expect CPU inference to cost one to two seconds per passage
for a large multilingual model, so keep ``RERANK_BATCH_SIZE`` and the candidate count modest.

``RERANK_OPTIONS`` (JSON):

* ``device``: ``cpu``, ``cuda``, ``cuda:1``, ``mps``; unset lets sentence-transformers pick;
* ``max_length``: tokens per (query, text) pair before truncation; unset keeps the model's own limit;
* ``trust_remote_code``: default ``false``. Some models ship Python code that is downloaded from the model hub and
  executed in this process with this service's credentials. Enable it only for a model you have reviewed and,
  ideally, pinned to a revision.

Scoring is blocking, so it runs in a worker thread (the event loop keeps serving requests), one batch at a time:
a ``CrossEncoder`` is not safe to call from two threads at once. Most cross-encoders end in a sigmoid and answer in
[0, 1] already; for a model that returns raw logits, the scores of the call are squashed with a sigmoid, which
keeps their order and fits the range the retriever's relevance bar expects.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import RerankError
from aegis_kb.embedding.rerank_http import sigmoid
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext

_OPTIONS = ("device", "max_length", "trust_remote_code")


class LocalReranker:
    def __init__(
        self,
        model: str,
        *,
        device: str | None = None,
        max_length: int | None = None,
        trust_remote_code: bool = False,
        batch_size: int = 32,
        max_text_chars: int = 6_000,
    ) -> None:
        try:
            from sentence_transformers import CrossEncoder
        except ImportError as exc:
            raise ProviderError(
                "the local reranker needs the sentence-transformers package. Install it with: "
                "pip install 'aegis-kb[local]'"
            ) from exc
        kwargs: dict[str, Any] = {"trust_remote_code": trust_remote_code}
        if device:
            kwargs["device"] = device
        if max_length:
            kwargs["max_length"] = max_length
        try:
            self._model: Any | None = CrossEncoder(model, **kwargs)
        except Exception as exc:  # the library raises whatever the model hub or torch raised
            raise ProviderError(
                f"cannot load reranker model {model!r} ({type(exc).__name__}: {exc})"
            ) from exc
        self.model = model
        self._batch = batch_size
        self._max = max_text_chars
        self._lock = asyncio.Lock()

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> LocalReranker:
        options = dict(settings.rerank_options)
        unknown = sorted(set(options) - set(_OPTIONS))
        if unknown:
            raise ProviderError(
                f"unknown {ENV_PREFIX}RERANK_OPTIONS key(s) for the local reranker: {', '.join(unknown)}; "
                f"it takes {', '.join(_OPTIONS)}"
            )
        device, max_length, trust = (
            options.get("device"),
            options.get("max_length"),
            options.get("trust_remote_code", False),
        )
        if device is not None and not isinstance(device, str):
            raise ProviderError(f"{ENV_PREFIX}RERANK_OPTIONS device must be a string such as cpu or cuda")
        if max_length is not None and (type(max_length) is not int or max_length < 1):
            raise ProviderError(f"{ENV_PREFIX}RERANK_OPTIONS max_length must be a positive integer")
        if not isinstance(trust, bool):
            raise ProviderError(f"{ENV_PREFIX}RERANK_OPTIONS trust_remote_code must be true or false")
        rr = cls(
            settings.rerank_model,
            device=device,
            max_length=max_length,
            trust_remote_code=trust,
            batch_size=settings.rerank_batch_size,
        )
        ctx.on_close(rr.aclose)
        return rr

    async def aclose(self) -> None:
        self._model = None  # releases the weights (hundreds of MB) at shutdown

    async def health(self) -> bool:
        return self._model is not None

    async def rerank(self, query: str, texts: list[str]) -> list[float]:
        """Scores in input order, each in [0, 1]."""
        if not texts:
            return []
        raw: list[float] = []
        for i in range(0, len(texts), self._batch):
            raw.extend(await self._score(query, texts[i : i + self._batch]))
        if any(not 0.0 <= s <= 1.0 for s in raw):
            raw = [sigmoid(s) for s in raw]  # the whole call, so that the order of the scores is kept
        return raw

    async def _score(self, query: str, texts: list[str]) -> list[float]:
        model = self._model
        if model is None:
            raise RerankError("local reranker is closed")
        pairs = [[query, t[: self._max]] for t in texts]
        async with self._lock:
            try:
                out = await asyncio.to_thread(model.predict, pairs, show_progress_bar=False)
                scores = [float(s) for s in out]
            except Exception as exc:  # torch, tokenizer and shape errors all mean this call cannot be scored
                raise RerankError(f"local reranker failed ({type(exc).__name__})") from exc
        if len(scores) != len(texts) or not all(math.isfinite(s) for s in scores):
            raise RerankError("local reranker returned an invalid result")
        return scores
