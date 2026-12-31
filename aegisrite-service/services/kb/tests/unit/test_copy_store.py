"""Switching vector database: the new one starts empty while the metadata database still remembers every document as
indexed, so a normal sync skips them all. `copy-store` fills the new index from the old one."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from typer.testing import CliRunner

from aegis_kb import providers
from aegis_kb.cli import app
from aegis_kb.config import get_settings
from aegis_kb.embedding import FakeEmbedder
from aegis_kb.errors import ValidationFailed
from aegis_kb.ingest.reindex import copy_store
from aegis_kb.providers import registry
from aegis_kb.vectorstore import MemoryVectorStore, SearchFilter
from tests.factories import DIM, PRODUCT_A, make_embedded

runner = CliRunner()
TEXTS = {
    "bip": "Fusion BI Publisher returned HTTP 502 Bad Gateway for one table extract; re-queue the table",
    "disk": "Staging filesystem is 80 percent full; purge staging files older than two days",
    "ddl": "ORA-12899 value too large for column: DBA widens the target column and re-syncs the window",
}
FLT = SearchFilter(product_ids=frozenset({PRODUCT_A}), groups=frozenset({"ops"}), max_sensitivity=2)


async def seeded() -> MemoryVectorStore:
    store = MemoryVectorStore()
    await store.upsert([make_embedded(t, ref=name) for name, t in TEXTS.items()])
    return store


async def test_copy_store_fills_an_empty_target_and_search_works_there() -> None:
    old, new = await seeded(), MemoryVectorStore()
    embedder = FakeEmbedder(dim=DIM)
    result = await copy_store(old, new, embedder)
    assert result.points == len(TEXTS) and await new.count() == len(TEXTS)
    hits = await new.search_dense(
        await embedder.embed_query("502 bad gateway on a table extract"), FLT, 3, 100
    )
    assert "502 Bad Gateway" in hits[0].payload["content"]
    assert await old.count() == len(TEXTS)  # the source is left as it was


async def test_copy_store_copies_payload_and_acl_faithfully() -> None:
    old, new = await seeded(), MemoryVectorStore()
    await old.set_acl(PRODUCT_A, make_embedded(TEXTS["disk"], ref="disk").chunk.document_id, ["finance"], 1)
    await copy_store(old, new, FakeEmbedder(dim=DIM))
    ops = await new.find(FLT, 10)
    assert {h.payload["external_ref"] for h in ops} == {
        "bip",
        "ddl",
    }  # the ACL change travelled with the copy
    assert all(h.payload["doc_version"] == "v1" and h.payload["redaction_version"] == "r1-test" for h in ops)


async def test_copy_store_refuses_a_target_that_silently_loses_writes() -> None:
    class Lossy(MemoryVectorStore):
        async def upsert(self, chunks: list[Any]) -> None:
            await super().upsert(chunks[:1])

    with pytest.raises(ValidationFailed, match=r"2 missing, 0 changed"):
        await copy_store(await seeded(), Lossy(), FakeEmbedder(dim=DIM))


async def test_copy_store_uses_the_embedding_cache_so_a_move_costs_no_model_calls_twice() -> None:
    from aegis_kb.embedding import CachedEmbedder, InMemoryEmbeddingCache

    inner = FakeEmbedder(dim=DIM)
    cached = CachedEmbedder(inner, InMemoryEmbeddingCache())
    await copy_store(await seeded(), MemoryVectorStore(), cached)
    first = inner.texts_embedded
    await copy_store(await seeded(), MemoryVectorStore(), cached)
    assert first == len(TEXTS) and inner.texts_embedded == first  # the second move embedded nothing new


# --------------------------------------------------------------------- the source changes while it is copied
# Found by review: a count cannot see these, and each one is a way for an operator to "succeed" into a worse index.


class ChangingSource(MemoryVectorStore):
    """A source store that is written to after its first page has been read, as a live sync worker would."""

    def __init__(self, change: Any) -> None:
        super().__init__()
        self._change = change
        self._fired = False

    async def scan(self, batch: int = 256) -> Any:
        async for page in super().scan(batch):
            yield page
            if not self._fired:
                self._fired = True
                await self._change(self)


async def test_an_access_revocation_made_during_the_copy_is_not_silently_lost() -> None:
    """The first chunk is copied with its old ACL; then the source revokes it. The copy must say so, not succeed."""
    doc = make_embedded(TEXTS["bip"], ref="bip").chunk.document_id

    async def revoke(src: MemoryVectorStore) -> None:
        await src.set_acl(PRODUCT_A, doc, ["nobody"], 3)

    old = ChangingSource(revoke)
    await old.upsert([make_embedded(t, ref=name) for name, t in TEXTS.items()])
    with pytest.raises(ValidationFailed, match=r"0 missing, 1 changed"):
        await copy_store(old, MemoryVectorStore(), FakeEmbedder(dim=DIM), batch=1)


async def test_a_document_deleted_from_the_source_during_the_copy_does_not_come_back() -> None:
    doc = make_embedded(TEXTS["bip"], ref="bip").chunk.document_id

    async def delete(src: MemoryVectorStore) -> None:
        await src.delete_document(PRODUCT_A, doc)

    old = ChangingSource(delete)
    await old.upsert([make_embedded(t, ref=name) for name, t in TEXTS.items()])
    with pytest.raises(ValidationFailed, match=r"1 only in the target"):
        await copy_store(old, MemoryVectorStore(), FakeEmbedder(dim=DIM), batch=1)


async def test_a_chunk_added_to_the_source_during_the_copy_is_reported_missing() -> None:
    async def add(src: MemoryVectorStore) -> None:
        await src.upsert([make_embedded("a brand new page about loader restarts", ref="new")])

    old = ChangingSource(add)
    await old.upsert([make_embedded(t, ref=name) for name, t in TEXTS.items()])
    with pytest.raises(ValidationFailed, match=r"1 missing"):
        await copy_store(old, MemoryVectorStore(), FakeEmbedder(dim=DIM), batch=1)


async def test_a_target_that_already_holds_chunks_is_refused_unless_asked() -> None:
    """A partial earlier copy cannot be told from good data, so by default the target must be empty."""
    target = MemoryVectorStore()
    await target.upsert([make_embedded("leftover from an interrupted copy", ref="old")])
    with pytest.raises(ValidationFailed, match=r"already holds 1 chunks"):
        await copy_store(await seeded(), target, FakeEmbedder(dim=DIM))
    result = await copy_store(await seeded(), target, FakeEmbedder(dim=DIM), require_empty=False)
    assert (
        result.points == len(TEXTS) and await target.count() == len(TEXTS) + 1
    )  # chunks only in the target are kept


async def test_a_non_empty_target_that_drops_writes_is_still_caught_when_allowed() -> None:
    class Lossy(MemoryVectorStore):
        async def upsert(self, chunks: list[Any]) -> None:
            await super().upsert(chunks[:1])

    target = Lossy()
    await target.upsert([make_embedded("pre-existing", ref="old")])
    with pytest.raises(ValidationFailed, match=r"2 missing"):
        await copy_store(await seeded(), target, FakeEmbedder(dim=DIM), require_empty=False)


async def test_build_generation_refuses_a_generation_that_missed_a_write() -> None:
    from aegis_kb.ingest.reindex import build_generation

    async def add(src: MemoryVectorStore) -> None:
        await src.upsert([make_embedded("written while the new generation was being built", ref="late")])

    old = ChangingSource(add)
    await old.upsert([make_embedded(t, ref=name) for name, t in TEXTS.items()])
    with pytest.raises(ValidationFailed, match="does not match the active one"):
        await build_generation(old, FakeEmbedder(dim=DIM), name="gen-next", batch=1)


# ----------------------------------------------------------------------------------------- the command


@pytest.fixture
def memory_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for k, v in {
        "ENV": "local",
        "VECTOR_BACKEND": "memory",
        "METADATA_BACKEND": "memory",
        "OBJECT_BACKEND": "memory",
        "EMBED_BACKEND": "fake",
        "EMBED_DIM": str(DIM),
        "AUTH_DISABLED": "true",
    }.items():
        monkeypatch.setenv(f"AEGIS_KB_{k}", v)
    get_settings.cache_clear()
    before = dict(registry._added)
    yield
    registry._added.clear()
    registry._added.update(before)
    get_settings.cache_clear()


def test_copy_store_command_moves_the_index_into_the_configured_store(memory_env: None) -> None:
    old = MemoryVectorStore()

    async def fill() -> None:
        await old.upsert([make_embedded(t, ref=name) for name, t in TEXTS.items()])

    import asyncio

    asyncio.run(fill())
    providers.register("vector_store", "old-store", lambda s, c: old, summary="the database being left")
    out = runner.invoke(app, ["copy-store", "--from", "old-store"])
    assert out.exit_code == 0, out.output
    assert f"copying {len(TEXTS)} chunks from old-store" in out.output and f"holds {len(TEXTS)}" in out.output


def test_copy_store_command_refuses_to_copy_a_store_onto_itself(memory_env: None) -> None:
    out = runner.invoke(app, ["copy-store", "--from", "memory"])
    assert out.exit_code != 0 and "already configured" in out.output


def test_copy_store_command_names_an_unknown_source(memory_env: None) -> None:
    out = runner.invoke(app, ["copy-store", "--from", "milvus"])
    assert out.exit_code != 0 and "milvus" in str(out.exception or out.output)


@pytest.mark.parametrize("flag", [[], ["--force"]])
def test_load_pack_passes_force_down_to_every_sync_and_ingest(
    memory_env: None, monkeypatch: pytest.MonkeyPatch, flag: list[str]
) -> None:
    """--force is what makes a document that looks unchanged to the metadata database get indexed again."""
    from pathlib import Path

    import aegis_kb.ingest as ingest_pkg
    from aegis_kb.ingest import IngestPipeline

    seen: dict[str, set[bool]] = {"sync full": set(), "ingest force": set()}
    real_sync, real_ingest = ingest_pkg.sync_source, IngestPipeline.ingest

    async def spy_sync(*args: Any, **kw: Any) -> Any:
        seen["sync full"].add(bool(kw.get("full", False)))
        return await real_sync(*args, **kw)

    async def spy_ingest(self: IngestPipeline, *args: Any, **kw: Any) -> Any:
        seen["ingest force"].add(bool(kw.get("force", False)))
        return await real_ingest(self, *args, **kw)

    monkeypatch.setattr(ingest_pkg, "sync_source", spy_sync)
    monkeypatch.setattr(IngestPipeline, "ingest", spy_ingest)
    pack = Path(__file__).resolve().parents[4] / "packs" / "ritesync"
    out = runner.invoke(
        app, ["load-pack", str(pack), "--product-id", "00000000-0000-7000-8000-0000000000c1", *flag]
    )
    assert out.exit_code == 0, out.output
    expected = bool(flag)
    assert seen["sync full"] == {expected}
    assert seen["ingest force"] == {expected}
