"""Parser contract, text decoding and format detection."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Protocol

from aegis_kb.domain import Block, BlockKind, DocFormat, ParsedDocument, RawDocument
from aegis_kb.errors import ParseError


class Parser(Protocol):
    def parse(self, raw: RawDocument) -> ParsedDocument: ...


def decode_text(data: bytes) -> str:
    """UTF-8 (with or without BOM), UTF-16 with BOM, then Windows-1252 as a last resort."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


_EXT_FORMAT: dict[str, DocFormat] = {
    ".md": DocFormat.MARKDOWN,
    ".markdown": DocFormat.MARKDOWN,
    ".html": DocFormat.HTML,
    ".htm": DocFormat.HTML,
    ".pdf": DocFormat.PDF,
    ".docx": DocFormat.DOCX,
    ".tex": DocFormat.LATEX,
    ".txt": DocFormat.TEXT,
    ".log": DocFormat.TEXT,
    ".rst": DocFormat.TEXT,
    ".py": DocFormat.CODE,
    ".java": DocFormat.CODE,
    ".js": DocFormat.CODE,
    ".mjs": DocFormat.CODE,
    ".cjs": DocFormat.CODE,
    ".jsx": DocFormat.CODE,
    ".ts": DocFormat.CODE,
    ".tsx": DocFormat.CODE,
    ".sql": DocFormat.CODE,
    ".sh": DocFormat.CODE,
    ".yaml": DocFormat.CODE,
    ".yml": DocFormat.CODE,
    ".xml": DocFormat.CODE,
    ".json": DocFormat.CODE,
    ".properties": DocFormat.CODE,
}

_MIME_FORMAT: dict[str, DocFormat] = {
    "text/markdown": DocFormat.MARKDOWN,
    "text/html": DocFormat.HTML,
    "application/xhtml+xml": DocFormat.HTML,
    "application/pdf": DocFormat.PDF,
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": DocFormat.DOCX,
    "application/x-tex": DocFormat.LATEX,
    "text/x-tex": DocFormat.LATEX,
    "text/plain": DocFormat.TEXT,
}


LANGUAGE_BY_EXTENSION = {
    ".py": "python",
    ".java": "java",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
}


def language_for(path: str) -> str | None:
    """Tree-sitter grammar name for a file path, or None when we have no grammar."""
    return LANGUAGE_BY_EXTENSION.get(PurePosixPath(path.lower()).suffix)


def detect_format(filename: str, content_type: str | None, head: bytes) -> DocFormat | None:
    """Magic bytes win over the extension, the extension over the declared content type."""
    if head.startswith(b"%PDF-"):
        return DocFormat.PDF
    ext = PurePosixPath(filename.lower()).suffix
    if head.startswith(b"PK\x03\x04") and ext == ".docx":
        return DocFormat.DOCX
    if ext in _EXT_FORMAT:
        return _EXT_FORMAT[ext]
    if ext:
        return None  # a file name with an unknown extension is not vouched for by a client-declared type
    if content_type:
        return _MIME_FORMAT.get(content_type.split(";")[0].strip().lower())
    return None


def paragraphs(text: str) -> list[Block]:
    """Blank-line separated paragraphs."""
    return [
        Block(kind=BlockKind.PARAGRAPH, text=re.sub(r"[ \t]*\n[ \t]*", "\n", chunk.strip()))
        for chunk in re.split(r"\n\s*\n", text)
        if chunk.strip()
    ]


class TextParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        text = decode_text(raw.content)
        return ParsedDocument(title=raw.title, blocks=paragraphs(text))


def ensure_blocks(doc: ParsedDocument, what: str) -> ParsedDocument:
    if not any(b.text.strip() for b in doc.blocks if b.kind is not BlockKind.HEADING):
        raise ParseError(f"{what} contains no extractable text")
    return doc
