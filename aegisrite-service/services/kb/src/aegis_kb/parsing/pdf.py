"""Layout-aware PDF parser (TRD 8.2: "PDF (layout-aware, tables kept)").

Uses pdfplumber (MIT) rather than PyMuPDF (AGPL). Heuristics, all driven by font geometry:

* headings: lines set larger than the body font (ranked into levels), or short all-bold lines;
* tables: ruled tables are extracted whole as Markdown and removed from the text flow;
* running headers and footers (a line repeating on most pages near the top or bottom) are dropped;
* hyphenated line breaks are re-joined, paragraphs split on vertical gaps, bullets kept as lists;
* a paragraph that continues across a page break is merged.

Scanned PDFs (no text layer) raise ParseError: OCR is deliberately out of scope.
"""

from __future__ import annotations

import io
import re
import statistics
from collections import Counter
from dataclasses import dataclass
from typing import Any

import pdfplumber

from aegis_kb.domain import Block, BlockKind, ParsedDocument, RawDocument
from aegis_kb.errors import ParseError
from aegis_kb.parsing.html import table_to_markdown

MAX_PAGES = 3_000
_BULLET = re.compile(r"^(?:[•●▪◦‣▸►\-–*·]|\d{1,2}[.)]|[a-z][.)])\s+")
_SENTENCE_END = re.compile(r"[.!?:;)\]]$")
_LEADING_CID = re.compile(r"^\(cid:\d+\)\s*")
_ANY_CID = re.compile(r"\(cid:\d+\)")


def _clean_glyphs(text: str) -> str:
    """pdfminer prints unmapped glyphs as (cid:N); a leading one is almost always a bullet."""
    text = _LEADING_CID.sub("• ", text)
    return re.sub(r"\s+", " ", _ANY_CID.sub("", text)).strip()


@dataclass
class _Line:
    text: str
    top: float
    bottom: float
    size: float
    bold: bool
    page: int
    page_height: float


@dataclass
class _Item:
    top: float
    kind: str  # line | table
    line: _Line | None = None
    table_md: str = ""


class PdfParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        try:
            pdf = pdfplumber.open(io.BytesIO(raw.content))
        except Exception as exc:
            raise ParseError(f"cannot open PDF: {type(exc).__name__}") from exc
        with pdf:
            if len(pdf.pages) > MAX_PAGES:
                raise ParseError(f"PDF has {len(pdf.pages)} pages (limit {MAX_PAGES})")
            pages: list[list[_Item]] = []
            for number, page in enumerate(pdf.pages, 1):
                pages.append(self._page_items(page, number))
            title = (pdf.metadata or {}).get("Title") if pdf.metadata else None
        all_lines = [it.line for items in pages for it in items if it.line is not None]
        if not all_lines:
            raise ParseError("PDF has no text layer (scanned?); OCR is not supported")
        self._drop_running_lines(pages)
        lines = [it.line for items in pages for it in items if it.line is not None]
        body_size = self._body_size(lines)
        levels = self._heading_levels(lines, body_size)
        blocks = self._blocks(pages, body_size, levels)
        if not any(b.kind is not BlockKind.HEADING for b in blocks):
            raise ParseError("PDF contains no extractable body text")
        return ParsedDocument(
            title=raw.title or (str(title).strip() if title else None) or None, blocks=blocks
        )

    # ------------------------------------------------------------------ extraction

    def _page_items(self, page: Any, number: int) -> list[_Item]:
        items: list[_Item] = []
        bboxes: list[tuple[float, float, float, float]] = []
        try:
            tables = page.find_tables()
        except Exception:
            tables = []
        for t in tables:
            rows = [
                [(c or "").replace("\n", " ").replace("|", "\\|").strip() for c in r] for r in t.extract()
            ]
            rows = [r for r in rows if any(r)]
            cells = [c for r in rows for c in r]
            if len(rows) < 2 or max((len(r) for r in rows), default=0) < 2:
                continue
            if sum(1 for c in cells if c) / max(1, len(cells)) < 0.3:
                continue
            bboxes.append(t.bbox)
            items.append(_Item(top=t.bbox[1], kind="table", table_md=table_to_markdown(rows)))

        def keep(obj: dict[str, Any]) -> bool:
            if obj.get("object_type") != "char":
                return True
            cx, cy = (obj["x0"] + obj["x1"]) / 2, (obj["top"] + obj["bottom"]) / 2
            return not any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in bboxes)

        target = page.filter(keep) if bboxes else page
        for ln in target.extract_text_lines(return_chars=True, strip=True):
            text = _clean_glyphs(ln["text"])
            chars = ln.get("chars") or []
            if not text or not chars:
                continue
            size = round(statistics.median(c["size"] for c in chars) * 2) / 2
            bold = all("bold" in str(c.get("fontname", "")).lower() for c in chars if c["text"].strip())
            items.append(
                _Item(
                    top=ln["top"],
                    kind="line",
                    line=_Line(text, ln["top"], ln["bottom"], size, bold, number, float(page.height)),
                )
            )
        items.sort(key=lambda it: it.top)
        return items

    # ------------------------------------------------------------------ heuristics

    @staticmethod
    def _drop_running_lines(pages: list[list[_Item]]) -> None:
        n = len(pages)
        if n < 3:
            return
        seen: Counter[str] = Counter()
        zone: dict[int, list[tuple[_Item, str]]] = {}
        for p, items in enumerate(pages):
            for it in items:
                ln = it.line
                if ln is None:
                    continue
                edge = ln.top < ln.page_height * 0.09 or ln.bottom > ln.page_height * 0.91
                if edge:
                    key = re.sub(r"\d+", "#", ln.text.lower())
                    zone.setdefault(p, []).append((it, key))
        for entries in zone.values():
            for key in {k for _, k in entries}:
                seen[key] += 1
        threshold = max(2, int(n * 0.4))
        for p, entries in zone.items():
            drop = {id(it) for it, key in entries if seen[key] >= threshold}
            pages[p] = [it for it in pages[p] if id(it) not in drop]

    @staticmethod
    def _body_size(lines: list[_Line]) -> float:
        weight: Counter[float] = Counter()
        for ln in lines:
            weight[ln.size] += len(ln.text)
        return weight.most_common(1)[0][0]

    @staticmethod
    def _heading_levels(lines: list[_Line], body: float) -> dict[float, int]:
        sizes = sorted(
            {ln.size for ln in lines if ln.size >= body * 1.12 and len(ln.text) <= 160}, reverse=True
        )
        return {s: min(i + 1, 4) for i, s in enumerate(sizes)}

    def _blocks(self, pages: list[list[_Item]], body: float, levels: dict[float, int]) -> list[Block]:
        blocks: list[Block] = []
        buf: list[str] = []
        buf_kind = BlockKind.PARAGRAPH
        prev: _Line | None = None
        deepest = max(levels.values(), default=0)

        def flush() -> None:
            nonlocal buf
            if buf:
                text = "\n".join(buf) if buf_kind is BlockKind.LIST else _join(buf)
                if text.strip():
                    blocks.append(Block(kind=buf_kind, text=text))
            buf = []

        for items in pages:
            first_of_page = True
            for it in items:
                if it.kind == "table":
                    flush()
                    blocks.append(Block(kind=BlockKind.TABLE, text=it.table_md))
                    prev = None
                    continue
                ln = it.line
                if ln is None:
                    raise RuntimeError("a text block has no line")
                level = levels.get(ln.size)
                if level is None and ln.bold and len(ln.text) <= 80 and not _SENTENCE_END.search(ln.text):
                    level = min(deepest + 1, 5) if deepest else 2
                if level is not None:
                    flush()
                    if (
                        blocks
                        and blocks[-1].kind is BlockKind.HEADING
                        and blocks[-1].level == level
                        and prev
                        and prev.page == ln.page
                        and ln.top - prev.bottom < 6
                    ):
                        blocks[-1] = Block(
                            kind=BlockKind.HEADING, text=f"{blocks[-1].text} {ln.text}", level=level
                        )
                    else:
                        blocks.append(Block(kind=BlockKind.HEADING, text=ln.text, level=level))
                    prev = ln
                    first_of_page = False
                    continue
                bullet = bool(_BULLET.match(ln.text))
                same_page = prev is not None and prev.page == ln.page
                gap_break = (
                    same_page
                    and prev is not None
                    and (ln.top - prev.bottom) > 0.55 * max(1.0, prev.bottom - prev.top)
                )
                carried = first_of_page and bool(buf)  # text continuing across a page break
                if bullet:
                    if buf_kind is not BlockKind.LIST:
                        flush()
                    buf_kind = BlockKind.LIST
                    buf.append(ln.text)
                elif buf_kind is BlockKind.LIST and buf and not gap_break and not carried:
                    buf[-1] = f"{buf[-1]} {ln.text}"  # hanging continuation of a list item
                else:
                    if buf_kind is BlockKind.LIST or gap_break or (carried and _SENTENCE_END.search(buf[-1])):
                        flush()
                    buf_kind = BlockKind.PARAGRAPH
                    buf.append(ln.text)
                prev = ln
                first_of_page = False
        flush()
        return blocks


def _join(lines: list[str]) -> str:
    out = ""
    for ln in lines:
        if out.endswith("-") and ln[:1].islower() and out[-2:-1].isalpha():
            out = out[:-1] + ln
        else:
            out = f"{out} {ln}" if out else ln
    return out
