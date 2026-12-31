"""Chunker contracts and the text-splitting primitives all chunkers share."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from aegis_kb.chunking.tokens import TokenCounter
from aegis_kb.domain import ParsedDocument


@dataclass(frozen=True)
class ChunkingConfig:
    min_tokens: int = 400
    max_tokens: int = 800  # hard cap on a finished chunk, overlap included
    overlap_ratio: float = 0.15

    @property
    def overlap_cap(self) -> int:
        return int(self.max_tokens * self.overlap_ratio)

    @property
    def body_cap(self) -> int:
        """Largest body a chunk may have so that body + overlap never exceeds max_tokens."""
        return self.max_tokens - self.overlap_cap


@dataclass
class ChunkDraft:
    content: str
    heading_path: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class Chunker(Protocol):
    def chunk(self, doc: ParsedDocument, *, title: str | None) -> list[ChunkDraft]: ...


_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\[(\"'`])|\n+")


def split_sentences(text: str) -> list[str]:
    return [s for s in _SENTENCE_SPLIT.split(text) if s and s.strip()]


def split_words(text: str, limit: int, counter: TokenCounter) -> list[str]:
    """Last-resort split of a run of text with no sentence boundaries, on whitespace, then hard."""
    out: list[str] = []
    cur: list[str] = []
    cur_tokens = 0
    for word in text.split():
        t = counter.count(word)
        if t > limit:  # a single gigantic token (base64 blob, minified line): cut by characters
            if cur:
                out.append(" ".join(cur))
                cur, cur_tokens = [], 0
            step = max(1, limit * 3)
            out.extend(word[i : i + step] for i in range(0, len(word), step))
            continue
        if cur_tokens + t > limit and cur:
            out.append(" ".join(cur))
            cur, cur_tokens = [], 0
        cur.append(word)
        cur_tokens += t
    if cur:
        out.append(" ".join(cur))
    return out


def pack_pieces(pieces: list[str], limit: int, counter: TokenCounter, sep: str) -> list[str]:
    """Greedily join pieces with `sep` into groups of at most `limit` tokens."""
    groups: list[str] = []
    cur: list[str] = []
    cur_tokens = 0
    for p in pieces:
        t = counter.count(p) + (counter.count(sep) if cur else 0)
        if cur and cur_tokens + t > limit:
            groups.append(sep.join(cur))
            cur, cur_tokens = [], 0
            t = counter.count(p)
        cur.append(p)
        cur_tokens += t
    if cur:
        groups.append(sep.join(cur))
    return groups


def split_text(text: str, limit: int, counter: TokenCounter) -> list[str]:
    """Split prose into pieces of at most `limit` tokens, on sentence then word boundaries."""
    if counter.count(text) <= limit:
        return [text]
    pieces: list[str] = []
    for s in split_sentences(text):
        pieces.extend([s] if counter.count(s) <= limit else split_words(s, limit, counter))
    return pack_pieces(pieces, limit, counter, " ")


def tail_for_overlap(text: str, budget: int, counter: TokenCounter) -> str:
    """Trailing whole sentences of `text` totalling at most `budget` tokens (may be empty)."""
    if budget <= 0:
        return ""
    taken: list[str] = []
    used = 0
    for s in reversed(split_sentences(text)):
        t = counter.count(s)
        if used + t > budget:
            break
        taken.append(s)
        used += t
    return " ".join(reversed(taken))
