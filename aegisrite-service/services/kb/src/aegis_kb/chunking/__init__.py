"""Per-type chunking (TRD 10.1)."""

from __future__ import annotations

from aegis_kb.chunking.base import ChunkDraft, Chunker, ChunkingConfig
from aegis_kb.chunking.code import CodeChunker
from aegis_kb.chunking.heading import HeadingChunker
from aegis_kb.chunking.records import JiraChunker, RecordChunker, SectionChunker
from aegis_kb.chunking.tokens import DEFAULT_COUNTER, ApproxTokenCounter, TokenCounter
from aegis_kb.domain import DocFormat

CHUNKER_VERSION = "c1"  # bump when chunk boundaries change; it is part of the pipeline fingerprint


def chunker_for(fmt: DocFormat, cfg: ChunkingConfig, counter: TokenCounter = DEFAULT_COUNTER) -> Chunker:
    if fmt is DocFormat.CODE:
        return CodeChunker(cfg, counter)
    if fmt in (DocFormat.FIX_RECORD, DocFormat.LOG_TEMPLATE, DocFormat.CATALOG_ITEM):
        return RecordChunker(cfg, counter)
    if fmt is DocFormat.INCIDENT_RECORD:
        return SectionChunker(cfg, counter)
    if fmt is DocFormat.JIRA:
        return JiraChunker(cfg, counter)
    return HeadingChunker(cfg, counter)


__all__ = [
    "CHUNKER_VERSION",
    "ApproxTokenCounter",
    "ChunkDraft",
    "Chunker",
    "ChunkingConfig",
    "CodeChunker",
    "HeadingChunker",
    "JiraChunker",
    "RecordChunker",
    "SectionChunker",
    "TokenCounter",
    "chunker_for",
]
