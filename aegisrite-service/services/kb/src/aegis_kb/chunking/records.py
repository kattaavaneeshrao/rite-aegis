"""Chunkers for structured records: fix history, incidents, catalog items, log templates, Jira.

* fix / catalog / template: one chunk per record (structured header + free text). A record too
  long for one chunk is split by section with the header repeated in every piece, so each piece
  stays self-describing.
* incident: one chunk per section (summary, diagnosis, actions), each carrying the header.
* Jira: summary + description first, then comments grouped (TRD 10.1).
"""

from __future__ import annotations

from aegis_kb.chunking.base import ChunkDraft, ChunkingConfig, split_text
from aegis_kb.chunking.heading import HeadingChunker
from aegis_kb.chunking.tokens import DEFAULT_COUNTER, TokenCounter
from aegis_kb.domain import Block, BlockKind, ParsedDocument


def render_blocks(blocks: list[Block]) -> str:
    lines: list[str] = []
    for b in blocks:
        if b.kind is BlockKind.HEADING:
            lines.append(f"{'#' * max(1, b.level)} {b.text.strip()}")
        else:
            lines.append(b.text.strip("\n"))
    return "\n\n".join(x for x in lines if x.strip())


class RecordChunker:
    """One chunk per record; falls back to header-repeating splits for oversized records."""

    def __init__(self, cfg: ChunkingConfig | None = None, counter: TokenCounter = DEFAULT_COUNTER) -> None:
        self.cfg = cfg or ChunkingConfig()
        self.counter = counter

    def chunk(self, doc: ParsedDocument, *, title: str | None) -> list[ChunkDraft]:
        n_header = int(doc.metadata.get("header_blocks", 0))
        header_blocks, body_blocks = doc.blocks[:n_header], doc.blocks[n_header:]
        return self._chunks(
            render_blocks(header_blocks), body_blocks, title or doc.title or "", path_suffix=""
        )

    def _chunks(
        self, header: str, body_blocks: list[Block], title: str, *, path_suffix: str
    ) -> list[ChunkDraft]:
        path = f"{title} > {path_suffix}" if path_suffix and title else (path_suffix or title)
        body = render_blocks(body_blocks)
        whole = f"{header}\n\n{body}".strip() if header else body
        if not whole.strip():
            return []
        if self.counter.count(whole) <= self.cfg.max_tokens:
            return [ChunkDraft(content=whole, heading_path=path)]
        return self._split_with_header(header, body_blocks, path)

    def _split_with_header(self, header: str, body_blocks: list[Block], path: str) -> list[ChunkDraft]:
        header_budget = self.cfg.max_tokens // 3
        if self.counter.count(header) > header_budget:
            header = split_text(header, header_budget, self.counter)[0]
        header_tokens = self.counter.count(header)
        sub_max = max(64, self.cfg.max_tokens - header_tokens - 2)
        sub_cfg = ChunkingConfig(
            min_tokens=min(self.cfg.min_tokens, sub_max // 2),
            max_tokens=sub_max,
            overlap_ratio=self.cfg.overlap_ratio,
        )
        inner = HeadingChunker(sub_cfg, self.counter).chunk(ParsedDocument(blocks=body_blocks), title=path)
        out: list[ChunkDraft] = []
        for d in inner:
            content = f"{header}\n\n{d.content}" if header else d.content
            out.append(ChunkDraft(content=content, heading_path=d.heading_path or path, extra=d.extra))
        return out


class SectionChunker(RecordChunker):
    """One chunk per section at the shallowest heading level (incident stories)."""

    def chunk(self, doc: ParsedDocument, *, title: str | None) -> list[ChunkDraft]:
        title = title or doc.title or ""
        blocks = doc.blocks
        first_heading = next((i for i, b in enumerate(blocks) if b.kind is BlockKind.HEADING), len(blocks))
        header = render_blocks(blocks[:first_heading])
        rest = blocks[first_heading:]
        if not rest:
            return self._chunks(header, [], title, path_suffix="")
        level = min(b.level for b in rest if b.kind is BlockKind.HEADING)
        sections: list[tuple[str, list[Block]]] = []
        for b in rest:
            if b.kind is BlockKind.HEADING and b.level == level:
                sections.append((b.text.strip(), [b]))
            elif sections:
                sections[-1][1].append(b)
        out: list[ChunkDraft] = []
        for name, sec_blocks in sections:
            out.extend(self._chunks(header, sec_blocks, title, path_suffix=name))
        return out


class JiraChunker:
    """Summary + description together, comments grouped into their own chunks."""

    def __init__(self, cfg: ChunkingConfig | None = None, counter: TokenCounter = DEFAULT_COUNTER) -> None:
        self.cfg = cfg or ChunkingConfig()
        self.counter = counter

    def chunk(self, doc: ParsedDocument, *, title: str | None) -> list[ChunkDraft]:
        # comments start at the heading the Jira parser labels "Comments"
        split_at = next(
            (
                i
                for i, b in enumerate(doc.blocks)
                if b.kind is BlockKind.HEADING and b.text.strip().lower() == "comments"
            ),
            None,
        )
        head, comments = (
            (doc.blocks, []) if split_at is None else (doc.blocks[:split_at], doc.blocks[split_at:])
        )
        hc = HeadingChunker(self.cfg, self.counter)
        out = hc.chunk(ParsedDocument(blocks=head), title=title or doc.title)
        if comments:
            out.extend(hc.chunk(ParsedDocument(blocks=comments), title=title or doc.title))
        return out
