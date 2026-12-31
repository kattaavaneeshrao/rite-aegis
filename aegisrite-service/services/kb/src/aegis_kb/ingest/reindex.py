"""Moving an index: to another embedding model (TRD 10.2), or to another vector database.

Embedding-model migration: build a new generation, evaluate it, switch reads.

    1. create a new generation (own index, possibly another vector size)       <- create_generation
    2. re-embed every stored chunk from its stored (redacted) text into it     <- this module
    3. evaluate on the golden set against the new generation, still unactivated <- evaluation.runner
    4. flip reads atomically                                                    <- activate_generation
    5. drop the old generation once nothing needs a rollback                    <- drop_generation

Chunk text is read back from the store itself, so no source is touched and redaction is not
re-run; embeddings go through the content-hash cache, so the documents' next sync costs only
parsing, not another round of model calls.

Switching vector database (``copy_store``) is the same copy with a different target: the new database starts empty,
and the metadata database still remembers every document as indexed, so a normal sync would skip them all.
Copying from the old store fills the new one without touching any source and without re-running redaction.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from aegis_kb.domain import EmbeddedChunk
from aegis_kb.embedding import Embedder, Priority, encode_document
from aegis_kb.errors import ValidationFailed
from aegis_kb.vectorstore import VectorStore
from aegis_kb.vectorstore.base import chunk_from_payload


@dataclass
class ReindexResult:
    generation: VectorStore
    name: str
    points: int
    seconds: float


@dataclass
class CopyDifferences:
    """How a copy differs from its source, by chunk id."""

    missing: list[uuid.UUID] = field(default_factory=list)  # in the source, not in the target
    changed: list[uuid.UUID] = field(
        default_factory=list
    )  # in both, but the text, ACL, sensitivity or version differ
    extra: list[uuid.UUID] = field(default_factory=list)  # in the target only

    def describe(self, *, ignore_extra: bool = False) -> str:
        parts = [f"{len(self.missing)} missing", f"{len(self.changed)} changed"]
        if not ignore_extra:
            parts.append(f"{len(self.extra)} only in the target")
        return ", ".join(parts)

    def clean(self, *, ignore_extra: bool = False) -> bool:
        return not self.missing and not self.changed and (ignore_extra or not self.extra)


async def _fingerprints(store: VectorStore, batch: int = 256) -> dict[uuid.UUID, bytes]:
    """A short digest per chunk of what a reader would see: its text, who may see it, how sensitive it is, its version.
    Memory is about 150 bytes per chunk."""
    out: dict[uuid.UUID, bytes] = {}
    async for points in store.scan(batch):
        for p in points:
            pl = p.payload
            seen = [
                pl.get("content"),
                sorted(pl.get("acl_groups") or []),
                pl.get("sensitivity"),
                pl.get("doc_version"),
            ]
            out[p.chunk_id] = hashlib.blake2b(
                json.dumps(seen, sort_keys=True).encode(), digest_size=8
            ).digest()
    return out


async def compare_stores(source: VectorStore, target: VectorStore) -> CopyDifferences:
    """Scan both stores again and report every chunk that differs. A count alone cannot see a document whose access
    list was changed after it was copied, one deleted from the source meanwhile, or one added while the copy ran."""
    src, dst = await _fingerprints(source), await _fingerprints(target)
    return CopyDifferences(
        missing=[c for c in src if c not in dst],
        changed=[c for c, fp in src.items() if c in dst and dst[c] != fp],
        extra=[c for c in dst if c not in src],
    )


async def copy_points(
    source: VectorStore,
    target: VectorStore,
    embedder: Embedder,
    *,
    batch: int = 64,
    progress: Callable[[int], None] | None = None,
) -> int:
    """Re-embed every point of ``source`` (through the embedder, hence its cache) into ``target``; returns the count."""
    done = 0
    async for points in source.scan(batch):
        chunks = [chunk_from_payload(p.payload) for p in points]
        vectors = await embedder.embed([c.embed_text for c in chunks], priority=Priority.INGEST)
        out: list[EmbeddedChunk] = []
        for p, c, vec in zip(points, chunks, vectors, strict=True):
            idx, vals = encode_document(c.embed_text)
            out.append(
                EmbeddedChunk(
                    chunk=c,
                    dense=vec,
                    sparse_indices=idx,
                    sparse_values=vals,
                    embed_model=embedder.model,
                    embed_version=embedder.version,
                    redaction_version=p.payload.get("redaction_version", ""),
                    document_version=p.payload.get("doc_version", ""),
                )
            )
        await target.upsert(out)
        done += len(out)
        if progress:
            progress(done)
    return done


async def build_generation(
    store: VectorStore,
    embedder: Embedder,
    *,
    name: str,
    batch: int = 64,
    progress: Callable[[int], None] | None = None,
) -> ReindexResult:
    """Fill a fresh generation with every chunk of the active one, embedded by `embedder`.

    Writers (sync workers, uploads) should be stopped while it runs. The result is checked by comparing the two
    generations chunk by chunk afterwards, not by counting: it refuses to hand back a generation that is missing a chunk
    written during the copy, still holds one deleted meanwhile, or carries an access list that has since changed."""
    started = time.monotonic()
    gen = await store.create_generation(name, dim=embedder.dim)
    done = await copy_points(store, gen, embedder, batch=batch, progress=progress)
    diff = await compare_stores(store, gen)
    if not diff.clean():
        raise ValidationFailed(
            f"the new generation does not match the active one ({diff.describe()}): something was written while it was "
            "being built. Stop the sync workers and uploads and run it again"
        )
    return ReindexResult(generation=gen, name=name, points=done, seconds=round(time.monotonic() - started, 2))


async def copy_store(
    source: VectorStore,
    target: VectorStore,
    embedder: Embedder,
    *,
    batch: int = 64,
    progress: Callable[[int], None] | None = None,
    require_empty: bool = True,
) -> ReindexResult:
    """Copy a whole index into another vector database (which must already be ready) and verify it chunk by chunk.

    The target must be empty unless ``require_empty`` is false: a half-filled target hides lost writes from any check.
    Writers should be stopped while it runs; if the source changes during the copy the verification fails, and nothing
    is switched. Run it again after stopping them."""
    started = time.monotonic()
    existing = await target.count()
    if existing and require_empty:
        raise ValidationFailed(
            f"the target already holds {existing} chunks. copy-store expects an empty one (a partial earlier copy cannot "
            "be told from good data); empty it, or pass --allow-non-empty to copy into it anyway"
        )
    done = await copy_points(source, target, embedder, batch=batch, progress=progress)
    diff = await compare_stores(source, target)
    if not diff.clean(ignore_extra=not require_empty):
        raise ValidationFailed(
            f"the copy does not match the source ({diff.describe(ignore_extra=not require_empty)}): something was written "
            "to the source while it was being copied. Stop the sync workers and uploads and run it again"
        )
    return ReindexResult(
        generation=target, name=target.generation, points=done, seconds=round(time.monotonic() - started, 2)
    )
