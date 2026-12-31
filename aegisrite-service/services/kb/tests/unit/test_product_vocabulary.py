"""Each product's own vocabulary (Aegis decision G37: Aegis monitors many applications)."""

from __future__ import annotations

import uuid

from aegis_kb.db.memory import MemoryMetadataRepo
from aegis_kb.domain import Source, SourceKind
from aegis_kb.retrieval import ProductVocabulary, QueryRewriter

RITESYNC = uuid.uuid4()
OTHER = uuid.uuid4()


async def repo_with_vocabularies() -> MemoryMetadataRepo:
    repo = MemoryMetadataRepo()
    await repo.create_source(
        Source(
            product_id=RITESYNC,
            name="ritesync-runbooks",
            kind=SourceKind.FILESYSTEM,
            config={"root": "/packs/ritesync/knowledge/runbooks", "vocabulary": {"bip": ["BI Publisher"]}},
        )
    )
    await repo.create_source(
        Source(
            product_id=OTHER,
            name="other-runbooks",
            kind=SourceKind.FILESYSTEM,
            config={
                "root": "/packs/other/knowledge/runbooks",
                "vocabulary": {"bip": ["Bank Import Process"]},
            },
        )
    )
    return repo


async def test_each_product_expands_with_its_own_terms() -> None:
    vocabulary = ProductVocabulary(await repo_with_vocabularies())
    rewriter = QueryRewriter({"bip": ["the default"]})

    ritesync = rewriter.rewrite("BIP 502", vocabulary=await vocabulary.get(RITESYNC))
    other = rewriter.rewrite("BIP 502", vocabulary=await vocabulary.get(OTHER))

    assert "BI Publisher" in ritesync and "Bank Import Process" not in ritesync
    assert "Bank Import Process" in other and "BI Publisher" not in other


async def test_a_product_without_a_vocabulary_falls_back_to_the_default() -> None:
    vocabulary = ProductVocabulary(await repo_with_vocabularies())
    terms = await vocabulary.get(uuid.uuid4())
    assert terms == {}
    assert "the default" in QueryRewriter({"bip": ["the default"]}).rewrite("BIP", vocabulary=terms or None)


async def test_the_vocabulary_is_cached_then_read_again() -> None:
    repo = await repo_with_vocabularies()
    now = [0.0]
    vocabulary = ProductVocabulary(repo, ttl_seconds=300, clock=lambda: now[0])
    assert await vocabulary.get(RITESYNC) == {"bip": ["BI Publisher"]}

    [source] = await repo.list_sources(RITESYNC)
    source.config["vocabulary"] = {"bip": ["BI Publisher", "BIP server"]}
    await repo.save_source(source)
    assert await vocabulary.get(RITESYNC) == {"bip": ["BI Publisher"]}  # still cached
    now[0] = 301
    assert await vocabulary.get(RITESYNC) == {"bip": ["BI Publisher", "BIP server"]}
