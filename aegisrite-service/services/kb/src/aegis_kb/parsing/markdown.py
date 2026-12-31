"""Structure-aware Markdown parser (also used for Confluence/SharePoint exports and READMEs)."""

from __future__ import annotations

import re
from typing import Any

import yaml
from markdown_it import MarkdownIt

from aegis_kb.domain import Block, BlockKind, ParsedDocument, RawDocument
from aegis_kb.errors import ParseError
from aegis_kb.parsing.base import decode_text

_FRONTMATTER = re.compile(r"\A---[ \t]*\n(.*?)\n---[ \t]*(?:\n|\Z)", re.DOTALL)
_TAG = re.compile(r"<[^>]+>")

# Front-matter keys that become document metadata (everything else is ignored, never trusted).
_META_KEYS = ("title", "component_ids", "entity_ids", "acl_groups", "sensitivity", "doc_type", "version")


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = _FRONTMATTER.match(text)
    if not m:
        return {}, text
    try:
        data = yaml.safe_load(m.group(1))
    except yaml.YAMLError as exc:
        raise ParseError(f"invalid front matter: {exc}") from exc
    if not isinstance(data, dict):
        return {}, text
    return {k: data[k] for k in _META_KEYS if k in data}, text[m.end() :]


class MarkdownParser:
    def __init__(self) -> None:
        self._md = MarkdownIt("commonmark").enable("table")

    def parse(self, raw: RawDocument) -> ParsedDocument:
        text = decode_text(raw.content)
        meta, body = split_frontmatter(text)
        return self.parse_text(body, title=meta.get("title") or raw.title, metadata=meta)

    def parse_text(
        self, text: str, *, title: str | None = None, metadata: dict[str, Any] | None = None
    ) -> ParsedDocument:
        lines = text.split("\n")
        tokens = self._md.parse(text)
        blocks: list[Block] = []
        first_h1: str | None = None
        i = 0
        while i < len(tokens):
            t = tokens[i]
            is_leaf = t.type in ("fence", "code_block", "html_block", "hr")
            if t.level != 0 or not (t.nesting == 1 or is_leaf):
                i += 1
                continue
            start, end = (t.map or (0, 0))[0], (t.map or (0, 0))[1]
            raw_text = "\n".join(lines[start:end]).strip("\n")
            if t.type == "heading_open":
                level = int(t.tag[1])
                content = tokens[i + 1].content.strip()
                if content:
                    blocks.append(Block(kind=BlockKind.HEADING, text=content, level=level))
                    if level == 1 and first_h1 is None:
                        first_h1 = content
            elif t.type == "paragraph_open":
                blocks.append(Block(kind=BlockKind.PARAGRAPH, text=_collapse(tokens[i + 1].content)))
            elif t.type in ("bullet_list_open", "ordered_list_open"):
                blocks.append(Block(kind=BlockKind.LIST, text=raw_text))
            elif t.type == "table_open":
                blocks.append(Block(kind=BlockKind.TABLE, text=raw_text))
            elif t.type == "blockquote_open":
                blocks.append(Block(kind=BlockKind.QUOTE, text=re.sub(r"(?m)^\s*>\s?", "", raw_text)))
            elif t.type in ("fence", "code_block"):
                blocks.append(
                    Block(
                        kind=BlockKind.CODE,
                        text=raw_text if t.type == "fence" else f"```\n{t.content.rstrip()}\n```",
                    )
                )
            elif t.type == "html_block":
                stripped = re.sub(r"\s+", " ", _TAG.sub(" ", t.content)).strip()
                if stripped:
                    blocks.append(Block(kind=BlockKind.PARAGRAPH, text=stripped))
            # skip to the matching close token for container blocks
            if t.nesting == 1:
                depth = 1
                i += 1
                while i < len(tokens) and depth:
                    depth += tokens[i].nesting
                    i += 1
            else:
                i += 1
        return ParsedDocument(title=title or first_h1, blocks=blocks, metadata=metadata or {})


def _collapse(text: str) -> str:
    return re.sub(r"[ \t]*\n[ \t]*", "\n", text.strip())
