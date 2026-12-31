"""Format parsers (TRD 8.2 step 3) and the registry that dispatches on `RawDocument.format`."""

from __future__ import annotations

from aegis_kb.domain import Block, BlockKind, DocFormat, ParsedDocument, RawDocument
from aegis_kb.errors import UnsupportedFormat
from aegis_kb.parsing.base import Parser, TextParser, decode_text, detect_format, ensure_blocks, language_for
from aegis_kb.parsing.docx import DocxParser
from aegis_kb.parsing.html import HtmlParser
from aegis_kb.parsing.latex import LatexParser
from aegis_kb.parsing.markdown import MarkdownParser
from aegis_kb.parsing.pdf import PdfParser
from aegis_kb.parsing.records import (
    CatalogItemParser,
    FixRecordParser,
    IncidentRecordParser,
    JiraParser,
    LogTemplateParser,
)


class CodeParser:
    """Code stays raw; the tree-sitter based CodeChunker does the structural work."""

    def parse(self, raw: RawDocument) -> ParsedDocument:
        text = decode_text(raw.content)
        path = raw.external_ref
        return ParsedDocument(
            title=raw.title or path,
            blocks=[Block(kind=BlockKind.CODE, text=text)],
            metadata={"path": path, "language": language_for(path)},
        )


PARSER_VERSION = "p1"  # bump when parser output changes; part of the pipeline fingerprint

_PARSERS: dict[DocFormat, Parser] = {
    DocFormat.MARKDOWN: MarkdownParser(),
    DocFormat.HTML: HtmlParser(),
    DocFormat.PDF: PdfParser(),
    DocFormat.DOCX: DocxParser(),
    DocFormat.LATEX: LatexParser(),
    DocFormat.TEXT: TextParser(),
    DocFormat.CODE: CodeParser(),
    DocFormat.JIRA: JiraParser(),
    DocFormat.FIX_RECORD: FixRecordParser(),
    DocFormat.INCIDENT_RECORD: IncidentRecordParser(),
    DocFormat.CATALOG_ITEM: CatalogItemParser(),
    DocFormat.LOG_TEMPLATE: LogTemplateParser(),
}

_REQUIRE_TEXT = {
    DocFormat.PDF,
    DocFormat.DOCX,
    DocFormat.HTML,
    DocFormat.MARKDOWN,
    DocFormat.LATEX,
    DocFormat.TEXT,
}


def parse_document(raw: RawDocument) -> ParsedDocument:
    parser = _PARSERS.get(raw.format)
    if parser is None:
        raise UnsupportedFormat(f"no parser for format {raw.format}")
    doc = parser.parse(raw)
    return ensure_blocks(doc, raw.external_ref) if raw.format in _REQUIRE_TEXT else doc


__all__ = ["PARSER_VERSION", "CodeParser", "Parser", "detect_format", "parse_document"]
