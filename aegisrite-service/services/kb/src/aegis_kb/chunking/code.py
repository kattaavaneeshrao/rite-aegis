"""Code chunker: one chunk per function or class, via tree-sitter (TRD 10.1).

* every function / method is a chunk, with its file path and signature as metadata;
* a class that fits in one chunk stays whole; a larger one becomes a header chunk (signature,
  docstring, fields) plus one chunk per member, tiled so that no source byte is lost;
* leftover module-level code (imports, constants) becomes one ``<module>`` chunk;
* a symbol still too large is split on line boundaries into numbered parts;
* files in a language without a grammar fall back to line windows.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from typing import Any

from tree_sitter import Language, Node, Parser

from aegis_kb.chunking.base import ChunkDraft, ChunkingConfig, pack_pieces, split_words
from aegis_kb.chunking.tokens import DEFAULT_COUNTER, TokenCounter
from aegis_kb.domain import ParsedDocument
from aegis_kb.parsing.base import language_for


@dataclass(frozen=True)
class _Lang:
    loader: Callable[[], Any]
    class_types: frozenset[str]
    function_types: frozenset[str]
    member_types: frozenset[str]
    wrappers: frozenset[str] = frozenset({"decorated_definition", "export_statement"})


def _py() -> Any:
    import tree_sitter_python as m

    return m.language()


def _java() -> Any:
    import tree_sitter_java as m

    return m.language()


def _js() -> Any:
    import tree_sitter_javascript as m

    return m.language()


def _ts() -> Any:
    import tree_sitter_typescript as m

    return m.language_typescript()


def _tsx() -> Any:
    import tree_sitter_typescript as m

    return m.language_tsx()


_JS_FUNCS = frozenset({"function_declaration", "generator_function_declaration"})
_JS_MEMBERS = frozenset({"method_definition", "abstract_method_signature"})
_LANGS: dict[str, _Lang] = {
    "python": _Lang(
        _py,
        frozenset({"class_definition"}),
        frozenset({"function_definition"}),
        frozenset({"function_definition"}),
    ),
    "java": _Lang(
        _java,
        frozenset({"class_declaration", "interface_declaration", "enum_declaration", "record_declaration"}),
        frozenset(),
        frozenset({"method_declaration", "constructor_declaration", "class_declaration"}),
    ),
    "javascript": _Lang(_js, frozenset({"class_declaration"}), _JS_FUNCS, _JS_MEMBERS),
    "typescript": _Lang(
        _ts,
        frozenset({"class_declaration", "interface_declaration", "enum_declaration"}),
        _JS_FUNCS,
        _JS_MEMBERS,
    ),
    "tsx": _Lang(
        _tsx,
        frozenset({"class_declaration", "interface_declaration", "enum_declaration"}),
        _JS_FUNCS,
        _JS_MEMBERS,
    ),
}
_FN_EXPR = {"arrow_function", "function_expression", "function", "generator_function"}


@cache
def _parser(lang: str) -> Parser:
    return Parser(Language(_LANGS[lang].loader()))


@dataclass
class _Sym:
    kind: str  # function | class | variable_function
    name: str
    node: Node  # the node that carries the definition (unwrapped)
    start: int  # byte range including wrappers and leading comments
    end: int
    members: list[Node] = field(default_factory=list)


class CodeChunker:
    def __init__(self, cfg: ChunkingConfig | None = None, counter: TokenCounter = DEFAULT_COUNTER) -> None:
        self.cfg = cfg or ChunkingConfig()
        self.counter = counter

    # ------------------------------------------------------------------ public

    def chunk(self, doc: ParsedDocument, *, title: str | None) -> list[ChunkDraft]:
        source = "\n\n".join(b.text for b in doc.blocks)
        if not source.strip():
            return []
        path = str(doc.metadata.get("path") or title or "file")
        lang = doc.metadata.get("language") or language_for(path)
        if lang not in _LANGS:
            return self._line_windows(source, path, str(lang or "text"), "<file>")
        data = source.encode("utf-8")
        root = _parser(lang).parse(data).root_node
        drafts = self._from_tree(root, data, lang, path)
        return drafts or self._line_windows(source, path, lang, "<file>")

    # ------------------------------------------------------------------ symbols

    def _from_tree(self, root: Node, data: bytes, lang: str, path: str) -> list[ChunkDraft]:
        spec = _LANGS[lang]
        children = list(root.children)
        drafts: list[ChunkDraft] = []
        module_parts: list[str] = []
        consumed_comment_idx: set[int] = set()
        for i, node in enumerate(children):
            sym = self._classify(node, spec, data)
            if sym is None:
                continue
            start = node.start_byte
            j = i - 1
            while j >= 0 and children[j].type in ("comment", "line_comment", "block_comment"):
                gap = data[children[j].end_byte : start]
                if gap.count(b"\n") > 1:
                    break
                start = children[j].start_byte
                consumed_comment_idx.add(j)
                j -= 1
            sym.start, sym.end = start, node.end_byte
            drafts.extend(self._emit(sym, data, lang, path, spec))
        for i, node in enumerate(children):
            if i in consumed_comment_idx or self._classify(node, spec, data) is not None:
                continue
            text = data[node.start_byte : node.end_byte].decode("utf-8", "replace")
            if text.strip():
                module_parts.append(text)
        if module_parts:
            drafts = [
                *self._split_symbol("\n".join(module_parts), path, lang, "<module>", "module", 1, ""),
                *drafts,
            ]
        return drafts

    def _classify(self, node: Node, spec: _Lang, data: bytes) -> _Sym | None:
        inner = node
        if node.type in spec.wrappers:
            decl = node.child_by_field_name("declaration") or node.child_by_field_name("definition")
            if decl is None:
                return None
            inner = decl
        name_node = inner.child_by_field_name("name")
        name = name_node.text.decode("utf-8", "replace") if name_node and name_node.text else "<anonymous>"
        if inner.type in spec.class_types:
            return _Sym("class", name, inner, node.start_byte, node.end_byte)
        if inner.type in spec.function_types:
            return _Sym("function", name, inner, node.start_byte, node.end_byte)
        if inner.type in ("lexical_declaration", "variable_declaration"):
            for d in inner.children:
                value = d.child_by_field_name("value") if d.type == "variable_declarator" else None
                if value is not None and value.type in _FN_EXPR:
                    nm = d.child_by_field_name("name")
                    label = nm.text.decode("utf-8", "replace") if nm and nm.text else "<anonymous>"
                    return _Sym("function", label, inner, node.start_byte, node.end_byte)
        return None

    # ------------------------------------------------------------------ emitting

    def _emit(self, sym: _Sym, data: bytes, lang: str, path: str, spec: _Lang) -> list[ChunkDraft]:
        text = data[sym.start : sym.end].decode("utf-8", "replace")
        line0 = data[: sym.start].count(b"\n") + 1
        if sym.kind != "class" or self.counter.count(text) <= self.cfg.max_tokens:
            return self._split_symbol(text, path, lang, sym.name, sym.kind, line0, _signature(text))
        body = sym.node.child_by_field_name("body")
        members = [
            c
            for c in (body.children if body else [])
            if c.type in spec.member_types or c.type in spec.wrappers
        ]
        members = [m for m in members if self._is_member(m, spec)]
        if not members:
            return self._split_symbol(text, path, lang, sym.name, "class", line0, _signature(text))
        drafts: list[ChunkDraft] = []
        first_start = self._lead_start(members[0], body, data)
        header = data[sym.start : first_start].decode("utf-8", "replace")
        drafts.extend(
            self._split_symbol(header, path, lang, f"{sym.name} (header)", "class", line0, _signature(text))
        )
        cursor = first_start
        for k, m in enumerate(members):
            end = sym.end if k == len(members) - 1 else m.end_byte
            seg = data[cursor:end].decode("utf-8", "replace")
            nm = _member_name(m)
            drafts.extend(
                self._split_symbol(
                    seg,
                    path,
                    lang,
                    f"{sym.name}.{nm}",
                    "method",
                    data[:cursor].count(b"\n") + 1,
                    _signature(seg),
                )
            )
            cursor = end
        return drafts

    @staticmethod
    def _is_member(node: Node, spec: _Lang) -> bool:
        if node.type in spec.member_types:
            return True
        if node.type in spec.wrappers:
            inner = node.child_by_field_name("definition") or node.child_by_field_name("declaration")
            return inner is not None and inner.type in spec.member_types
        return False

    @staticmethod
    def _lead_start(member: Node, body: Node | None, data: bytes) -> int:
        start = member.start_byte
        if body is None:
            return start
        sibs = list(body.children)
        idx = next((i for i, c in enumerate(sibs) if c.start_byte == member.start_byte), None)
        while idx:
            prev = sibs[idx - 1]
            if prev.type not in ("comment", "line_comment", "block_comment"):
                break
            if data[prev.end_byte : start].count(b"\n") > 1:
                break
            start = prev.start_byte
            idx -= 1
        return start

    def _split_symbol(
        self, text: str, path: str, lang: str, symbol: str, kind: str, line0: int, signature: str
    ) -> list[ChunkDraft]:
        meta = {"language": lang, "symbol": symbol, "symbol_kind": kind, "path": path, "start_line": line0}
        if signature:
            meta["signature"] = signature
        base = f"{path}::{symbol}"
        if self.counter.count(text) <= self.cfg.max_tokens:
            return [ChunkDraft(content=text.strip("\n"), heading_path=base, extra=meta)]
        parts = self._windows(text.split("\n"))
        out = []
        offset = 0
        for i, part in enumerate(parts, 1):
            out.append(
                ChunkDraft(
                    content=part,
                    heading_path=f"{base} (part {i}/{len(parts)})",
                    extra={**meta, "start_line": line0 + offset, "part": i, "parts": len(parts)},
                )
            )
            offset += part.count("\n") + 1
        return out

    def _windows(self, lines: list[str]) -> list[str]:
        limit = self.cfg.max_tokens
        fixed: list[str] = []
        for ln in lines:
            fixed.extend([ln] if self.counter.count(ln) <= limit else split_words(ln, limit, self.counter))
        return pack_pieces(fixed, limit, self.counter, "\n")

    def _line_windows(self, source: str, path: str, lang: str, symbol: str) -> list[ChunkDraft]:
        return self._split_symbol(source, path, lang, symbol, "file", 1, "")


def _signature(text: str) -> str:
    for line in text.split("\n"):
        s = line.strip()
        if s and not s.startswith(("@", "#", "//", "/*", "*", "'''", '"""')):
            return s[:240]
    return ""


def _member_name(node: Node) -> str:
    n = node.child_by_field_name("name")
    if n is None:
        inner = node.child_by_field_name("definition") or node.child_by_field_name("declaration")
        n = inner.child_by_field_name("name") if inner is not None else None
    return n.text.decode("utf-8", "replace") if n is not None and n.text else "<member>"
