"""Embeddings from a sentence-transformers model run inside this process: no model server, CPU or GPU.

Select it with ``AEGIS_KB_EMBED_BACKEND=local`` and install the extra: ``pip install 'aegis-kb[local]'`` (it brings
PyTorch, which is large; the service image does not include it). ``AEGIS_KB_EMBED_MODEL`` is a Hugging Face model id
or a local directory and is loaded once, when the service starts.

``AEGIS_KB_EMBED_OPTIONS`` accepts these keys, and refuses any other so a typo cannot go unnoticed:

``device``
    ``cpu``, ``cuda``, ``cuda:1``, ``mps`` ... Default: sentence-transformers picks the best available.
``prompt_name``
    The name of one of the model's built-in prompts (``"query"`` for Qwen3-Embedding, e5 and many others), applied
    to queries only; documents are encoded without a prompt. For a model that has no such prompt use
    ``AEGIS_KB_EMBED_QUERY_TEMPLATE`` instead.
``trust_remote_code``
    Default ``false``. Some models ship Python code that sentence-transformers runs when it loads them; ``true``
    therefore executes whatever the model repository contains, with this service's permissions. Enable it only for a
    repository you trust, and pin the model to a reviewed revision or a local copy.

One model instance is not thread-safe, so encoding runs one batch at a time in a worker thread (the event loop keeps
serving requests meanwhile) and a bulk batch in progress delays a query by at most its own duration.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

from aegis_kb.config import ENV_PREFIX, Settings
from aegis_kb.embedding.base import EmbeddingError
from aegis_kb.embedding.batching import BatchingEmbedder
from aegis_kb.errors import ProviderError
from aegis_kb.providers.registry import BuildContext

_OPTIONS = frozenset({"device", "prompt_name", "trust_remote_code"})


class _Encoder(Protocol):
    def encode(self, sentences: list[str], **kwargs: Any) -> Any: ...


class LocalEmbedder(BatchingEmbedder):
    def __init__(
        self,
        model: str,
        *,
        version: int,
        dim: int,
        batch_size: int = 32,
        query_template: str = "{query}",
        options: dict[str, Any] | None = None,
    ) -> None:
        options = dict(options or {})
        unknown = sorted(set(options) - _OPTIONS)
        if unknown:
            raise ProviderError(
                f"{ENV_PREFIX}EMBED_OPTIONS for the local embedder: unknown {', '.join(unknown)}; "
                f"it accepts {', '.join(sorted(_OPTIONS))}"
            )
        try:
            from sentence_transformers import SentenceTransformer  # optional extra: heavy, so imported on use
        except ImportError as exc:
            raise ProviderError(
                "the local embedder needs the sentence-transformers package: pip install 'aegis-kb[local]'"
            ) from exc
        super().__init__(
            model=model, version=version, dim=dim, batch_size=batch_size, query_template=query_template
        )
        self._prompt_name: str | None = options.get("prompt_name")
        try:
            self._model: _Encoder | None = SentenceTransformer(
                model,
                device=options.get("device"),
                trust_remote_code=bool(options.get("trust_remote_code", False)),
            )
        except (
            Exception
        ) as exc:  # a missing model, no network, a bad device: all mean the same to the operator
            raise ProviderError(
                f"cannot load the local embedding model {model!r}: {type(exc).__name__}: {exc}"
            ) from exc
        self._lock = asyncio.Lock()  # one instance is not thread-safe

    @classmethod
    def from_settings(cls, settings: Settings, ctx: BuildContext) -> LocalEmbedder:
        emb = cls(
            settings.embed_model,
            version=settings.embed_version,
            dim=settings.embed_dim,
            batch_size=settings.embed_batch_size,
            query_template=settings.embed_query_template,
            options=settings.embed_options,
        )
        ctx.on_close(emb.aclose)
        return emb

    async def aclose(self) -> None:
        self._model = None  # lets the weights (and GPU memory) go

    async def health(self) -> bool:
        return self._model is not None

    async def _call(self, batch: list[str], *, is_query: bool = False) -> list[list[float]]:
        model = self._model
        if model is None:
            raise EmbeddingError("the local embedding model has been closed")
        kwargs: dict[str, Any] = {
            "normalize_embeddings": True,
            "show_progress_bar": False,
            "batch_size": len(batch),
        }
        if is_query and self._prompt_name:
            kwargs["prompt_name"] = self._prompt_name
        async with self._lock:
            try:
                vectors = (await asyncio.to_thread(model.encode, batch, **kwargs)).tolist()
            except (
                Exception
            ) as exc:  # whatever the model library raises, the pipeline sees an embedding failure
                raise EmbeddingError(
                    f"the local embedding model failed: {type(exc).__name__}: {exc}"
                ) from exc
        return self._finish(vectors, len(batch))
