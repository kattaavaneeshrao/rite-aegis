"""HTML parser (Confluence / SharePoint exports, product manuals).

Navigation, scripts, styles and forms are dropped; headings, paragraphs, lists, tables and
``<pre>`` blocks become typed blocks. Nothing from the page is executed or fetched.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Comment, Tag
from bs4.element import NavigableString

from aegis_kb.domain import Block, BlockKind, ParsedDocument, RawDocument
from aegis_kb.parsing.base import decode_text

_DROP = {
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "nav",
    "footer",
    "aside",
    "form",
    "iframe",
    "button",
    "head",
}
_HEADINGS = {f"h{i}": i for i in range(1, 7)}
_CONTAINERS = {
    "div",
    "section",
    "article",
    "main",
    "body",
    "details",
    "summary",
    "figure",
    "html",
    "dl",
    "dd",
    "dt",
}


def _text(node: Tag) -> str:
    for br in node.find_all("br"):
        br.replace_with("\n")
    s = node.get_text(" ", strip=False)
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    return re.sub(r" ?\n ?", "\n", s).strip()


def _cell(node: Tag) -> str:
    return _text(node).replace("\n", " ").replace("|", "\\|").strip()


def table_to_markdown(rows: list[list[str]]) -> str:
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join("---" for _ in range(width)) + " |"]
    out.extend("| " + " | ".join(r) + " |" for r in rows[1:])
    return "\n".join(out)


class HtmlParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        soup = BeautifulSoup(decode_text(raw.content), "html.parser")
        title_tag = soup.find("title")
        title = _text(title_tag) if isinstance(title_tag, Tag) else None
        for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
            c.extract()
        for t in soup.find_all(_DROP):
            t.decompose()
        root = soup.find("main") or soup.find("article") or soup.body or soup
        blocks: list[Block] = []
        self._walk(root, blocks)
        first_h1 = next((b.text for b in blocks if b.kind is BlockKind.HEADING and b.level == 1), None)
        return ParsedDocument(title=raw.title or first_h1 or title or None, blocks=blocks)

    def _walk(self, node: Tag, out: list[Block]) -> None:
        loose: list[str] = []

        def flush() -> None:
            text = re.sub(r"\s+", " ", " ".join(loose)).strip()
            if text:
                out.append(Block(kind=BlockKind.PARAGRAPH, text=text))
            loose.clear()

        for child in node.children:
            if isinstance(child, NavigableString):
                if child.strip():
                    loose.append(str(child))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name
            if name in _HEADINGS:
                flush()
                text = _text(child).replace("\n", " ")
                if text:
                    out.append(Block(kind=BlockKind.HEADING, text=text, level=_HEADINGS[name]))
            elif name == "p":
                flush()
                text = _text(child)
                if text:
                    out.append(Block(kind=BlockKind.PARAGRAPH, text=text))
            elif name in ("ul", "ol"):
                flush()
                items = self._list_items(child, 0, ordered=name == "ol")
                if items:
                    out.append(Block(kind=BlockKind.LIST, text="\n".join(items)))
            elif name == "pre":
                flush()
                code = child.get_text().strip("\n")
                if code.strip():
                    out.append(Block(kind=BlockKind.CODE, text=f"```\n{code}\n```"))
            elif name == "table":
                flush()
                rows = [[_cell(c) for c in tr.find_all(["th", "td"])] for tr in child.find_all("tr")]
                md = table_to_markdown(rows)
                if md:
                    out.append(Block(kind=BlockKind.TABLE, text=md))
            elif name == "blockquote":
                flush()
                text = _text(child)
                if text:
                    out.append(Block(kind=BlockKind.QUOTE, text=text))
            elif name in _CONTAINERS:
                flush()
                self._walk(child, out)
            else:  # inline element (a, b, i, code, ...) sitting directly in a container
                loose.append(_text(child))
        flush()

    def _list_items(self, lst: Tag, depth: int, *, ordered: bool) -> list[str]:
        items: list[str] = []
        for n, li in enumerate(lst.find_all("li", recursive=False), start=1):
            nested = li.find_all(["ul", "ol"], recursive=False)
            for nl in nested:
                nl.extract()
            marker = f"{n}." if ordered else "-"
            text = _text(li).replace("\n", " ")
            if text:
                items.append(f"{'  ' * depth}{marker} {text}")
            for nl in nested:
                items.extend(self._list_items(nl, depth + 1, ordered=nl.name == "ol"))
        return items
