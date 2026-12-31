"""Use the pipeline as a library inside another application: ingest a document, then search it.

Run it with the in-memory stack (no containers, no model server):

    cd services/kb
    AEGIS_KB_VECTOR_BACKEND=memory AEGIS_KB_METADATA_BACKEND=memory AEGIS_KB_OBJECT_BACKEND=memory \\
    AEGIS_KB_EMBED_BACKEND=fake AEGIS_KB_EMBED_DIM=64 AEGIS_KB_AUTH_DISABLED=true \\
    uv run python examples/library_quickstart.py

To run it for real, change only the environment: AEGIS_KB_VECTOR_BACKEND=pgvector, AEGIS_KB_EMBED_BACKEND=openai
and so on. The code below does not change. See docs/guides/choosing-providers.md.

The same calls are behind the REST API (`aegis-kb serve`): use that when the other application is not Python or
should not hold the models and stores itself.
"""

from __future__ import annotations

import asyncio
import uuid

from aegis_kb.config import get_settings
from aegis_kb.domain import (
    CallerContext,
    DocFormat,
    DocType,
    RawDocument,
    SearchRequest,
    Source,
    SourceKind,
)
from aegis_kb.services import build_services

PRODUCT = (
    uuid.uuid4()
)  # one tenant of your application; every read is scoped to the products the caller holds

RUNBOOK = b"""# Staging disk full

When the staging filesystem passes 80 percent, purge staging files older than two days,
then confirm the loader resumed. Do not delete files younger than a day.

# Table extract returns 502

Fusion BI Publisher answered HTTP 502 Bad Gateway for one table extract. Re-queue the table.
"""


async def main() -> None:
    svc = await build_services(get_settings())  # creates the vector collection/tables and bucket if missing
    try:
        # 1. a source: where documents come from, and who may see them by default
        source = Source(
            product_id=PRODUCT, name="runbooks", kind=SourceKind.UPLOAD, default_acl_groups=["ops"]
        )
        await svc.repo.create_source(source)

        # 2. ingest: parse, redact secrets and personal data, chunk, embed, index. Re-ingesting unchanged
        #    content costs nothing; changed content replaces the old chunks atomically.
        raw = RawDocument(
            external_ref="runbooks/staging.md",
            content=RUNBOOK,
            format=DocFormat.MARKDOWN,
            doc_type=DocType.RUNBOOK,
            title="Staging runbook",
        )
        result = await svc.pipeline.ingest(source, raw, actor="quickstart")
        print(f"ingest: {result.outcome.value}, {result.chunks} chunks")

        # 3. search as a caller: the product and groups are filters applied before ranking, never after
        caller = CallerContext(subject="alice", product_ids=frozenset({PRODUCT}), groups=frozenset({"ops"}))
        question = "the staging disk is almost full"
        answer = await svc.retriever.search(
            caller, SearchRequest(product_id=PRODUCT, query=question, top_k=3)
        )
        # Answer generation gets passages only when enough of them clear the relevance bar; otherwise the honest
        # result is "insufficient evidence" and the caller should say so instead of guessing. (This tiny demo
        # corpus and the fake embedder usually land here.)
        print("insufficient evidence:", answer.insufficient_evidence, "| passages:", len(answer.passages))

        # A search screen may want the weak matches too:
        weak = await svc.retriever.search(
            caller, SearchRequest(product_id=PRODUCT, query=question, top_k=3, include_low_relevance=True)
        )
        for p in weak.passages:
            print(f"[{p.citation_id}] {p.score:.2f} {p.heading_path}: {p.content[:70]!r}")

        # someone outside the ACL gets nothing, whatever they ask
        outsider = CallerContext(subject="eve", product_ids=frozenset({PRODUCT}), groups=frozenset({"sales"}))
        hidden = await svc.retriever.search(
            outsider, SearchRequest(product_id=PRODUCT, query=question, include_low_relevance=True)
        )
        print("outsider sees", len(hidden.passages), "passages")
    finally:
        await svc.aclose()


if __name__ == "__main__":
    asyncio.run(main())
