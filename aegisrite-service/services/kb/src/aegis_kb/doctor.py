"""`aegis-kb doctor`: check that the configured parts work, one by one, before the service depends on them.

Each pluggable part (metadata repository, embedder, reranker, vector store, object store) is built from the
current settings through the provider registry and probed on its own, so one bad setting does not hide the others
and the message names the part and what failed. It creates nothing in the vector store and no bucket unless ``prepare`` is set (the local object store's directory is
created when it is opened).

Besides "does it answer", it checks the things that go wrong quietly when a model or store is swapped:

* the embedder's vectors have the dimension ``EMBED_DIM`` says (a mismatch fails every upsert later);
* the embedder is semantically sane: two sentences about the same thing score higher than two unrelated ones
  (catches a wrong model name, a missing query instruction or a model that returns garbage);
* the reranker orders a relevant text above an irrelevant one;
* the vector store answers and, with ``prepare``, accepts the embedder's dimension.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from aegis_kb import providers
from aegis_kb.config import Settings
from aegis_kb.errors import AegisError

Status = Literal["ok", "warn", "fail", "skip"]

_QUERY = "how do I restart the loader service"
_RELATED = "restarting the loader service after a crash"
_UNRELATED = "quarterly sales revenue by region"


@dataclass
class Check:
    part: str  # the kind, e.g. "embedder"
    provider: str  # the name in use, e.g. "openai"
    status: Status
    detail: str
    seconds: float = 0.0

    @property
    def failed(self) -> bool:
        return self.status == "fail"


def _cosine(a: list[float], b: list[float]) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb) if na and nb else 0.0


async def _close(ctx: providers.BuildContext) -> None:
    for fn in reversed(ctx.closers):
        try:
            await fn()
        except Exception:  # noqa: S110 - the check is over; a close error is not a finding
            pass


PROBE_TIMEOUT_S = (
    90.0  # a hung part must not hang the command: models alone can take four attempts of their own timeout
)


async def _timed(part: str, name: str, probe: Callable[[], Awaitable[tuple[Status, str]]]) -> Check:
    started = time.monotonic()
    try:
        status, detail = await asyncio.wait_for(probe(), PROBE_TIMEOUT_S)
    except TimeoutError:
        status, detail = "fail", f"did not answer within {PROBE_TIMEOUT_S:.0f} s"
    except AegisError as exc:
        status, detail = "fail", exc.detail
    except Exception as exc:
        status, detail = "fail", f"{type(exc).__name__}: {str(exc)[:300]}"
    return Check(part, name, status, detail, round(time.monotonic() - started, 2))


async def run_doctor(settings: Settings, *, prepare: bool = False) -> list[Check]:
    """Probe every configured part and return one :class:`Check` per part (never raises for a part's failure)."""
    providers.load_plugins(settings.plugins)
    chosen = settings.selected_providers()
    ctx = providers.BuildContext(prepare=prepare)
    checks: list[Check] = []
    embedder_dim = 0
    resolved = settings  # with the embedding model's real vector size once it is known (EMBED_DIM may be 0)

    async def metadata() -> tuple[Status, str]:
        repo: Any = await providers.build("metadata_repo", chosen["metadata_repo"], settings, ctx)
        return (
            ("ok", "answers") if await repo.health() else ("fail", "does not answer (check the database URL)")
        )

    async def embedder() -> tuple[Status, str]:
        nonlocal embedder_dim, resolved
        emb: Any = await providers.build("embedder", chosen["embedder"], settings, ctx)
        q, a, b = await emb.embed([_QUERY, _RELATED, _UNRELATED])
        embedder_dim = len(q)
        if settings.embed_dim == 0:
            resolved = settings.model_copy(update={"embed_dim": embedder_dim})
        if settings.embed_dim and settings.embed_dim != embedder_dim:
            return (
                "fail",
                f"{emb.model} produces {embedder_dim}-dimensional vectors but EMBED_DIM is {settings.embed_dim}; "
                f"set EMBED_DIM={embedder_dim} (or 0 to detect it)",
            )
        norm = math.sqrt(sum(x * x for x in q))
        if not math.isclose(norm, 1.0, rel_tol=1e-3):
            return "fail", f"vectors are not unit length (norm {norm:.3f})"
        related, unrelated = _cosine(q, a), _cosine(q, b)
        note = f"{emb.model}, {embedder_dim} dimensions, related {related:.2f} vs unrelated {unrelated:.2f}"
        if related <= unrelated:
            return (
                "warn",
                f"{note}: related text does not score higher; wrong model or missing query instruction?",
            )
        return "ok", note

    async def reranker() -> tuple[Status, str]:
        rr: Any = await providers.build("reranker", chosen["reranker"], settings, ctx)
        if rr is None:
            return "skip", "none: relevance is the dense similarity bar"
        good, bad = await rr.rerank(_QUERY, [_RELATED, _UNRELATED])
        note = f"{rr.model}, relevant {good:.2f} vs irrelevant {bad:.2f}"
        return ("ok", note) if good > bad else ("warn", f"{note}: ranks the irrelevant text higher")

    async def vector_store() -> tuple[Status, str]:
        if resolved.embed_dim == 0:
            return "skip", "the embedding model did not answer, so the vector size is unknown"
        store: Any = await providers.build("vector_store", chosen["vector_store"], resolved, ctx)
        if prepare:
            await store.ensure_ready()
        if not await store.health():
            return "fail", "does not answer"
        points = await store.count()
        return "ok", f"generation {store.generation}, {points} chunks" + (
            "" if prepare else " (read-only check)"
        )

    async def object_store() -> tuple[Status, str]:
        obj: Any = await providers.build("object_store", chosen["object_store"], settings, ctx)
        return ("ok", "answers") if await obj.health() else ("fail", "does not answer")

    steps: list[tuple[str, Callable[[], Awaitable[tuple[Status, str]]], bool]] = [
        ("metadata_repo", metadata, True),
        ("embedder", embedder, True),
        ("reranker", reranker, settings.rerank_enabled),
        ("vector_store", vector_store, True),
        ("object_store", object_store, True),
    ]
    try:
        for kind, probe, enabled in steps:
            name = chosen[kind]  # type: ignore[index]
            if not enabled:
                checks.append(Check(kind, name, "skip", "RERANK_ENABLED is false"))
                continue
            checks.append(await _timed(kind, name, probe))
    finally:
        await _close(ctx)
    return checks


def render(checks: list[Check]) -> str:
    tags = {"ok": "  OK  ", "warn": " WARN ", "fail": " FAIL ", "skip": " skip "}
    return "\n".join(
        f"[{tags[c.status]}] {c.part.replace('_', ' '):<14} {c.provider:<13} {c.detail}"
        + (f"  ({c.seconds}s)" if c.seconds >= 0.05 else "")
        for c in checks
    )
