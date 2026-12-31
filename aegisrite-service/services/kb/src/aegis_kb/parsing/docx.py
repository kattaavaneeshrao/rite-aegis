"""DOCX parser: body order is preserved (paragraphs and tables interleaved)."""

from __future__ import annotations

import io
import re
import zipfile
from typing import Any

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

from aegis_kb.domain import Block, BlockKind, ParsedDocument, RawDocument
from aegis_kb.errors import ParseError
from aegis_kb.parsing.html import table_to_markdown

MAX_UNCOMPRESSED_BYTES = 300 * 1024 * 1024  # zip-bomb guard
_HEADING = re.compile(r"^heading\s*(\d)$", re.IGNORECASE)
_LIST_STYLE = re.compile(r"list (bullet|number|paragraph)", re.IGNORECASE)


class DocxParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        try:
            with zipfile.ZipFile(io.BytesIO(raw.content)) as z:
                if sum(i.file_size for i in z.infolist()) > MAX_UNCOMPRESSED_BYTES:
                    raise ParseError("DOCX expands beyond the safety limit")
            doc = Document(io.BytesIO(raw.content))
        except ParseError:
            raise
        except Exception as exc:
            raise ParseError(f"cannot open DOCX: {type(exc).__name__}") from exc

        blocks: list[Block] = []
        list_items: list[str] = []

        def flush_list() -> None:
            if list_items:
                blocks.append(Block(kind=BlockKind.LIST, text="\n".join(list_items)))
                list_items.clear()

        for child in doc.element.body.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "tbl":
                flush_list()
                table = Table(child, doc)
                rows = [
                    [c.text.replace("\n", " ").replace("|", "\\|").strip() for c in row.cells]
                    for row in table.rows
                ]
                md = table_to_markdown(_dedupe_merged(rows))
                if md:
                    blocks.append(Block(kind=BlockKind.TABLE, text=md))
            elif tag == "p":
                para = Paragraph(child, doc)
                text = para.text.strip()
                if not text:
                    continue
                style = (para.style.name if para.style is not None else "") or ""
                m = _HEADING.match(style)
                if style.lower() == "title":
                    flush_list()
                    blocks.append(Block(kind=BlockKind.HEADING, text=text, level=1))
                elif m:
                    flush_list()
                    blocks.append(Block(kind=BlockKind.HEADING, text=text, level=int(m.group(1))))
                elif _is_list(para, style):
                    ppr: Any = para._p.pPr  # python-docx's typed stubs omit the numbering elements
                    ilvl = (
                        int(ppr.numPr.ilvl.val)
                        if ppr is not None and ppr.numPr is not None and ppr.numPr.ilvl is not None
                        else 0
                    )
                    list_items.append(f"{'  ' * ilvl}- {text}")
                else:
                    flush_list()
                    blocks.append(Block(kind=BlockKind.PARAGRAPH, text=text))
        flush_list()
        title = (doc.core_properties.title or "").strip() or None
        return ParsedDocument(title=raw.title or title, blocks=blocks)


def _is_list(para: Paragraph, style: str) -> bool:
    ppr = para._p.pPr
    return bool(_LIST_STYLE.search(style)) or (ppr is not None and ppr.numPr is not None)


def _dedupe_merged(rows: list[list[str]]) -> list[list[str]]:
    """python-docx repeats a merged cell's text once per grid column; keep only the first."""
    out = []
    for row in rows:
        cleaned: list[str] = []
        for i, cell in enumerate(row):
            cleaned.append("" if i and cell and cell == row[i - 1] else cell)
        out.append(cleaned)
    return out
