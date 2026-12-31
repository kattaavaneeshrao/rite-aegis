"""Heading-aware chunker for runbooks, manuals, Jira text and any structured prose (TRD 10.1).

Rules (all enforced by property tests):

* a chunk is 400-800 tokens, *including* overlap; bodies are capped at ``max - overlap_cap`` so
  the 15% overlap can never push a chunk past the hard limit;
* chunks end at section boundaries when they have reached the minimum size; they are never
  cut inside a table or a code block unless that block alone exceeds the cap, and then it is
  split on rows / lines with the table header / code fence repeated;
* the heading path is carried as chunk metadata (and prepended for embedding) and a heading
  line is re-inserted when a chunk spans several sections;
* the last chunk is merged into its predecessor when it would otherwise be a tiny orphan;
* overlap is only added between chunks that continue the same section, and only from prose.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from aegis_kb.chunking.base import (
    ChunkDraft,
    ChunkingConfig,
    pack_pieces,
    split_text,
    split_words,
    tail_for_overlap,
)
from aegis_kb.chunking.tokens import DEFAULT_COUNTER, TokenCounter
from aegis_kb.domain import Block, BlockKind, ParsedDocument

_FENCE = re.compile(r"^(`{3,}|~{3,})([^\n]*)\n(.*?)\n?\1\s*$", re.DOTALL)
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_PROSE = {BlockKind.PARAGRAPH, BlockKind.LIST, BlockKind.QUOTE}


@dataclass
class _Unit:
    kind: BlockKind
    text: str
    path: str
    section: int
    tokens: int
    heading_line: str  # rendered when this unit opens a section inside a multi-section chunk
    heading_tokens: int


class HeadingChunker:
    def __init__(self, cfg: ChunkingConfig | None = None, counter: TokenCounter = DEFAULT_COUNTER) -> None:
        self.cfg = cfg or ChunkingConfig()
        self.counter = counter

    # ---------------------------------------------------------------- public

    def chunk(self, doc: ParsedDocument, *, title: str | None) -> list[ChunkDraft]:
        units = self._units(doc.blocks, title or doc.title)
        if not units:
            return []
        groups = self._pack(units)
        return self._render(groups)

    # ----------------------------------------------------------------- units

    def _units(self, blocks: list[Block], title: str | None) -> list[_Unit]:
        stack: list[tuple[int, str]] = []
        section = 0
        pending_heading = ""
        units: list[_Unit] = []
        for b in blocks:
            text = b.text.strip("\n")
            if b.kind is BlockKind.HEADING:
                level = max(1, min(6, b.level or 1))
                label = text.strip()
                if not label:
                    continue
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, label))
                section += 1
                pending_heading = f"{'#' * level} {label}"
                continue
            if not text.strip():
                continue
            path = self._path(stack, title)
            for piece in self._split_block(b.kind, text):
                units.append(
                    _Unit(
                        kind=b.kind,
                        text=piece,
                        path=path,
                        section=section,
                        tokens=self.counter.count(piece),
                        heading_line=pending_heading,
                        heading_tokens=self.counter.count(pending_heading),
                    )
                )
                pending_heading = ""  # only the first unit of a section carries the heading line
        return units

    @staticmethod
    def _path(stack: list[tuple[int, str]], title: str | None) -> str:
        parts = [t for _, t in stack]
        if title and (not parts or parts[0].strip().lower() != title.strip().lower()):
            parts.insert(0, title.strip())
        return " > ".join(parts)

    def _split_block(self, kind: BlockKind, text: str) -> list[str]:
        cap = self.cfg.body_cap
        if self.counter.count(text) <= cap:
            return [text]
        if kind is BlockKind.CODE:
            return self._split_code(text, cap)
        if kind is BlockKind.TABLE:
            return self._split_table(text, cap)
        if kind is BlockKind.LIST:
            return pack_pieces(
                [piece for line in text.split("\n") for piece in split_text(line, cap, self.counter)],
                cap,
                self.counter,
                "\n",
            )
        return split_text(text, cap, self.counter)

    def _split_code(self, text: str, cap: int) -> list[str]:
        m = _FENCE.match(text)
        fence, info, body = (m.group(1), m.group(2), m.group(3)) if m else ("```", "", text)
        limit = max(16, cap - 8)
        lines: list[str] = []
        for line in body.split("\n"):
            lines.extend(
                [line] if self.counter.count(line) <= limit else split_words(line, limit, self.counter)
            )
        return [f"{fence}{info}\n{g}\n{fence}" for g in pack_pieces(lines, limit, self.counter, "\n")]

    def _split_table(self, text: str, cap: int) -> list[str]:
        rows = text.split("\n")
        header: list[str] = []
        if len(rows) >= 2 and _TABLE_SEP.match(rows[1]):
            header, rows = rows[:2], rows[2:]
        head_text = "\n".join(header)
        limit = max(16, cap - self.counter.count(head_text) - 2)
        fixed: list[str] = []
        for r in rows:
            fixed.extend([r] if self.counter.count(r) <= limit else split_words(r, limit, self.counter))
        out = []
        for g in pack_pieces(fixed, limit, self.counter, "\n"):
            out.append(f"{head_text}\n{g}" if head_text else g)
        return out

    # ------------------------------------------------------------------ pack

    def _pack(self, units: list[_Unit]) -> list[list[_Unit]]:
        cfg = self.cfg
        groups: list[list[_Unit]] = []
        cur: list[_Unit] = []
        cur_t = 0
        for u in units:
            if cur:
                boundary = u.section != cur[-1].section
                add = u.tokens + (u.heading_tokens if boundary else 0)
                if cur_t + add > cfg.body_cap or (boundary and cur_t >= cfg.min_tokens):
                    groups.append(cur)
                    cur, cur_t = [], 0
            if cur and u.section != cur[-1].section:
                cur_t += u.heading_tokens
            cur.append(u)
            cur_t += u.tokens
        if cur:
            groups.append(cur)
        # fold a tiny trailing group into its predecessor when it fits
        if len(groups) > 1:
            last_t = self._group_tokens(groups[-1])
            prev_t = self._group_tokens(groups[-2])
            if last_t < cfg.min_tokens and prev_t + last_t + groups[-1][0].heading_tokens <= cfg.body_cap:
                groups[-2].extend(groups.pop())
        return groups

    def _group_tokens(self, group: list[_Unit]) -> int:
        total = 0
        for i, u in enumerate(group):
            total += u.tokens
            if i and u.section != group[i - 1].section:
                total += u.heading_tokens
        return total

    # ---------------------------------------------------------------- render

    def _render(self, groups: list[list[_Unit]]) -> list[ChunkDraft]:
        drafts: list[ChunkDraft] = []
        prev: list[_Unit] | None = None
        for group in groups:
            lines: list[str] = []
            for j, u in enumerate(group):
                if j and u.section != group[j - 1].section and u.heading_line:
                    lines.append(u.heading_line)
                lines.append(u.text)
            body = "\n\n".join(lines)
            overlap = ""
            if prev is not None and prev[-1].section == group[0].section and prev[-1].kind in _PROSE:
                prev_tokens = self._group_tokens(prev)
                budget = min(self.cfg.overlap_cap, int(prev_tokens * self.cfg.overlap_ratio))
                overlap = tail_for_overlap(prev[-1].text, budget, self.counter)
            content = f"{overlap}\n\n{body}" if overlap else body
            extra = {"overlap_tokens": self.counter.count(overlap)} if overlap else {}
            drafts.append(ChunkDraft(content=content, heading_path=group[0].path, extra=extra))
            prev = group
        return drafts
