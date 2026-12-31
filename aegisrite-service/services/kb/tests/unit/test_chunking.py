from __future__ import annotations

import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aegis_kb.chunking import (
    ApproxTokenCounter,
    ChunkingConfig,
    CodeChunker,
    HeadingChunker,
    JiraChunker,
    RecordChunker,
    SectionChunker,
    chunker_for,
)
from aegis_kb.domain import Block, BlockKind, DocFormat, ParsedDocument

C = ApproxTokenCounter()
CFG = ChunkingConfig(min_tokens=400, max_tokens=800, overlap_ratio=0.15)


def h(text: str, level: int = 1) -> Block:
    return Block(kind=BlockKind.HEADING, text=text, level=level)


def p(text: str) -> Block:
    return Block(kind=BlockKind.PARAGRAPH, text=text)


def prose(n_sentences: int, seed: str = "alpha") -> str:
    return " ".join(
        f"Sentence {i} of the {seed} procedure explains how the extractor retries a table."
        for i in range(n_sentences)
    )


def words(text: str) -> set[str]:
    return set(re.findall(r"[A-Za-z0-9_]+", text.lower()))


# ---------------------------------------------------------------- token counter


def test_token_counter_is_monotonic_and_nonzero() -> None:
    assert C.count("") == 0
    assert C.count("hello") == 1
    assert C.count("ORA-12899") == C.count("ORA") + 1 + C.count("12899")
    assert C.count("a b c") < C.count("a b c d e")
    assert C.count("0" * 30) == 10


# ---------------------------------------------------------------- heading chunker


def test_small_document_is_one_chunk_with_heading_path() -> None:
    doc = ParsedDocument(blocks=[h("Runbook"), h("F01 502 Bad Gateway", 2), p("Re-queue the table.")])
    chunks = HeadingChunker(CFG).chunk(doc, title="RiteSync Runbook")
    assert len(chunks) == 1
    assert chunks[0].heading_path == "RiteSync Runbook > Runbook > F01 502 Bad Gateway"
    assert "Re-queue the table." in chunks[0].content


def test_title_not_duplicated_when_first_heading_equals_it() -> None:
    doc = ParsedDocument(blocks=[h("Guide"), p("text")])
    assert HeadingChunker(CFG).chunk(doc, title="Guide")[0].heading_path == "Guide"


def test_empty_and_heading_only_documents_yield_nothing() -> None:
    assert HeadingChunker(CFG).chunk(ParsedDocument(blocks=[]), title=None) == []
    assert HeadingChunker(CFG).chunk(ParsedDocument(blocks=[h("Only a heading")]), title=None) == []


def test_long_section_is_split_with_overlap_and_within_limits() -> None:
    doc = ParsedDocument(blocks=[h("Big"), p(prose(400))])
    chunks = HeadingChunker(CFG).chunk(doc, title=None)
    assert len(chunks) > 2
    for c in chunks:
        assert C.count(c.content) <= CFG.max_tokens
    # consecutive chunks of one section share trailing/leading sentences (15% overlap)
    for a, b in zip(chunks, chunks[1:], strict=False):
        assert b.extra.get("overlap_tokens", 0) > 0
        assert b.extra["overlap_tokens"] <= CFG.overlap_cap
        tail = a.content.split(". ")[-2]
        assert tail in b.content


def test_new_section_starts_new_chunk_once_minimum_reached() -> None:
    # ~19 tokens per sentence: 25 sentences is ~475 tokens, above the 400 minimum, below the 680 body cap
    doc = ParsedDocument(blocks=[h("A"), p(prose(25, "one")), h("B"), p(prose(25, "two"))])
    chunks = HeadingChunker(CFG).chunk(doc, title=None)
    assert [c.heading_path for c in chunks] == ["A", "B"]
    assert not chunks[1].extra  # no overlap across a section boundary


def test_small_sections_are_merged_and_keep_their_headings() -> None:
    doc = ParsedDocument(
        blocks=[h("Top"), h("F01", 2), p("fix one"), h("F02", 2), p("fix two"), h("F03", 2), p("fix three")]
    )
    chunks = HeadingChunker(CFG).chunk(doc, title=None)
    assert len(chunks) == 1
    assert "## F02" in chunks[0].content and "## F03" in chunks[0].content
    assert chunks[0].heading_path == "Top > F01"


def test_tiny_trailing_chunk_is_folded_into_previous() -> None:
    doc = ParsedDocument(blocks=[h("A"), p(prose(60, "x")), h("B"), p("a tiny closing note.")])
    chunks = HeadingChunker(CFG).chunk(doc, title=None)
    assert "a tiny closing note." in chunks[-1].content
    assert all(C.count(c.content) >= 20 for c in chunks)


def test_table_stays_whole_and_oversized_table_repeats_header() -> None:
    rows = "\n".join(f"| F{i:02d} | action {i} | tier auto |" for i in range(20))
    table = f"| Fault | Action | Tier |\n| --- | --- | --- |\n{rows}"
    doc = ParsedDocument(blocks=[h("Faults"), p(prose(30)), Block(kind=BlockKind.TABLE, text=table)])
    chunks = HeadingChunker(CFG).chunk(doc, title=None)
    holder = [c for c in chunks if "| F00 |" in c.content]
    assert len(holder) == 1 and "| F19 |" in holder[0].content  # never cut mid-table

    big = "| Fault | Action |\n| --- | --- |\n" + "\n".join(
        f"| F{i} | {prose(3, str(i))} |" for i in range(200)
    )
    chunks = HeadingChunker(CFG).chunk(
        ParsedDocument(blocks=[Block(kind=BlockKind.TABLE, text=big)]), title=None
    )
    assert len(chunks) > 1
    for c in chunks:
        assert c.content.startswith("| Fault | Action |\n| --- | --- |")
        assert C.count(c.content) <= CFG.max_tokens


def test_oversized_code_block_is_split_with_fence_preserved() -> None:
    code = "```sql\n" + "\n".join(f"SELECT col_{i} FROM t_{i} WHERE id = {i};" for i in range(400)) + "\n```"
    chunks = HeadingChunker(CFG).chunk(
        ParsedDocument(blocks=[Block(kind=BlockKind.CODE, text=code)]), title=None
    )
    assert len(chunks) > 1
    for c in chunks:
        assert c.content.startswith("```sql\n") and c.content.rstrip().endswith("```")
        assert C.count(c.content) <= CFG.max_tokens


def test_single_giant_token_is_hard_split() -> None:
    blob = "A" * 20_000
    chunks = HeadingChunker(CFG).chunk(ParsedDocument(blocks=[p(blob)]), title=None)
    assert len(chunks) > 1 and all(C.count(c.content) <= CFG.max_tokens for c in chunks)
    assert "".join(c.content.replace("\n", "") for c in chunks).count("A") >= 20_000


block_text = st.text(
    alphabet=st.sampled_from(list("abcdefgh ijklmnop.qrstuvwx!\n0123456789")), min_size=1, max_size=3000
)


@st.composite
def documents(draw: st.DrawFn) -> ParsedDocument:
    blocks: list[Block] = []
    for _ in range(draw(st.integers(1, 12))):
        kind = draw(st.sampled_from(["h", "p", "p", "list", "table", "code"]))
        text = draw(block_text)
        if kind == "h":
            blocks.append(h(text[:40].replace("\n", " ") or "x", draw(st.integers(1, 4))))
        elif kind == "p":
            blocks.append(p(text))
        elif kind == "list":
            blocks.append(Block(kind=BlockKind.LIST, text="\n".join(f"- {t}" for t in text.split("\n") if t)))
        elif kind == "table":
            body = "\n".join(f"| {t[:60]} | v |" for t in text.split("\n") if t.strip())
            blocks.append(Block(kind=BlockKind.TABLE, text=f"| a | b |\n| --- | --- |\n{body}"))
        else:
            blocks.append(Block(kind=BlockKind.CODE, text=f"```\n{text}\n```"))
    return ParsedDocument(blocks=blocks)


@settings(max_examples=150, deadline=None)
@given(documents())
def test_properties_hold_for_arbitrary_documents(doc: ParsedDocument) -> None:
    chunks = HeadingChunker(CFG).chunk(doc, title="Doc")
    for c in chunks:
        assert c.content.strip()
        assert C.count(c.content) <= CFG.max_tokens
        assert c.heading_path.startswith("Doc")
    # nothing is lost: every word of every non-heading block survives somewhere
    body_words: set[str] = set()
    for b in doc.blocks:
        if b.kind is not BlockKind.HEADING:
            body_words |= words(b.text)
    out_words: set[str] = set()
    for c in chunks:
        out_words |= words(c.content)
    assert body_words <= out_words


# ---------------------------------------------------------------- records


def test_fix_record_is_one_chunk_with_header() -> None:
    doc = ParsedDocument(
        blocks=[p("rule: F01\nresolution: action"), h("Root cause", 2), p("BIP returned 502.")],
        metadata={"header_blocks": 1},
    )
    chunks = RecordChunker(CFG).chunk(doc, title="Fix SEN-1")
    assert len(chunks) == 1 and chunks[0].content.startswith("rule: F01")
    assert chunks[0].heading_path == "Fix SEN-1"


def test_oversized_record_repeats_header_in_every_piece() -> None:
    doc = ParsedDocument(
        blocks=[p("rule: F23\ncomponent: target"), h("Diagnosis", 2), p(prose(300))],
        metadata={"header_blocks": 1},
    )
    chunks = RecordChunker(CFG).chunk(doc, title="Fix SEN-9")
    assert len(chunks) > 1
    for c in chunks:
        assert c.content.startswith("rule: F23\ncomponent: target")
        assert C.count(c.content) <= CFG.max_tokens


def test_incident_is_chunked_per_section_with_header() -> None:
    doc = ParsedDocument(
        blocks=[
            p("incident: SEN-7"),
            h("Summary", 2),
            p("short"),
            h("Diagnosis", 2),
            p("found it"),
            h("Actions", 2),
            p("did it"),
        ]
    )
    chunks = SectionChunker(CFG).chunk(doc, title="SEN-7")
    assert [c.heading_path for c in chunks] == ["SEN-7 > Summary", "SEN-7 > Diagnosis", "SEN-7 > Actions"]
    assert all(c.content.startswith("incident: SEN-7") for c in chunks)


def test_jira_description_and_comments_are_separate_chunks() -> None:
    doc = ParsedDocument(
        blocks=[
            h("SEN-5: Loader fails", 1),
            p("Description text"),
            h("Comments", 2),
            p("alice: first"),
            p("bob: second"),
        ]
    )
    chunks = JiraChunker(CFG).chunk(doc, title="SEN-5")
    assert len(chunks) == 2
    assert "Description text" in chunks[0].content and "alice: first" in chunks[1].content
    assert "bob: second" in chunks[1].content  # comments grouped together


def test_registry_maps_formats_to_chunkers() -> None:
    assert isinstance(chunker_for(DocFormat.CODE, CFG), CodeChunker)
    assert isinstance(chunker_for(DocFormat.FIX_RECORD, CFG), RecordChunker)
    assert isinstance(chunker_for(DocFormat.INCIDENT_RECORD, CFG), SectionChunker)
    assert isinstance(chunker_for(DocFormat.JIRA, CFG), JiraChunker)
    assert isinstance(chunker_for(DocFormat.MARKDOWN, CFG), HeadingChunker)


# ---------------------------------------------------------------- code

PY = '''import os
import json

LIMIT = 10

# retries a table
def requeue(table, attempts=3):
    """Re-queue one table."""
    return table


@decorator
def helper(x):
    return x + 1


class Extractor(Base):
    """Pulls data."""

    retries = 3

    # runs one extraction
    def run(self, table):
        return requeue(table)

    def stop(self):
        return None
'''


def code_doc(src: str, path: str, lang: str | None = None) -> ParsedDocument:
    meta = {"path": path}
    if lang:
        meta["language"] = lang
    return ParsedDocument(blocks=[Block(kind=BlockKind.CODE, text=src)], metadata=meta)


def test_python_is_chunked_per_function_and_class_with_signatures() -> None:
    chunks = CodeChunker(CFG).chunk(code_doc(PY, "extractor/run.py"), title=None)
    paths = [c.heading_path for c in chunks]
    assert "extractor/run.py::<module>" in paths
    assert "extractor/run.py::requeue" in paths
    assert "extractor/run.py::helper" in paths
    assert "extractor/run.py::Extractor" in paths  # small class stays whole
    by = {c.heading_path: c for c in chunks}
    assert by["extractor/run.py::requeue"].extra["signature"] == "def requeue(table, attempts=3):"
    assert by["extractor/run.py::requeue"].content.startswith("# retries a table")  # leading comment kept
    assert "@decorator" in by["extractor/run.py::helper"].content
    assert "import os" in by["extractor/run.py::<module>"].content
    assert "def stop" in by["extractor/run.py::Extractor"].content


def test_large_class_splits_into_header_and_methods_without_losing_bytes() -> None:
    methods = "\n".join(f"    def m{i}(self):\n        return {i}  # " + "x " * 200 + "\n" for i in range(12))
    src = f'class Big:\n    """Doc."""\n    A = 1\n\n{methods}'
    cfg = ChunkingConfig(min_tokens=100, max_tokens=400, overlap_ratio=0.1)
    chunks = CodeChunker(cfg).chunk(code_doc(src, "big.py"), title=None)
    names = [c.heading_path for c in chunks]
    assert "big.py::Big (header)" in names and "big.py::Big.m0" in names and "big.py::Big.m11" in names
    for c in chunks:
        assert C.count(c.content) <= cfg.max_tokens
    rejoined = "".join(c.content for c in chunks)
    for i in range(12):
        assert f"return {i}" in rejoined


def test_java_and_typescript_symbols() -> None:
    java = "package a;\npublic class Svc {\n  int x;\n  public void go() { }\n  Svc() { }\n}\n"
    ch = CodeChunker(CFG).chunk(code_doc(java, "Svc.java"), title=None)
    assert any(c.heading_path == "Svc.java::Svc" for c in ch)
    assert any(c.heading_path == "Svc.java::<module>" and "package a;" in c.content for c in ch)

    ts = "export interface I { a: number }\nexport function f(a: number) { return a }\nconst g = () => 1;\n"
    ch = CodeChunker(CFG).chunk(code_doc(ts, "x.ts"), title=None)
    names = {c.heading_path for c in ch}
    assert {"x.ts::I", "x.ts::f", "x.ts::g"} <= names


def test_unknown_language_and_syntax_errors_fall_back_safely() -> None:
    ch = CodeChunker(CFG).chunk(code_doc("key: value\nother: 2\n", "conf.yaml"), title=None)
    assert len(ch) == 1 and ch[0].heading_path == "conf.yaml::<file>"
    broken = "def ok():\n    return 1\n\ndef bad(:\n    ???\n"
    ch = CodeChunker(CFG).chunk(code_doc(broken, "b.py"), title=None)
    assert ch and "def ok" in "".join(c.content for c in ch)


def test_huge_function_is_split_into_numbered_parts() -> None:
    body = "\n".join(f"    value_{i} = compute({i})" for i in range(600))
    ch = CodeChunker(CFG).chunk(code_doc(f"def big():\n{body}\n", "g.py"), title=None)
    parts = [c for c in ch if c.heading_path.startswith("g.py::big (part")]
    assert len(parts) > 1 and parts[0].extra["parts"] == len(parts)
    assert all(C.count(c.content) <= CFG.max_tokens for c in ch)


@pytest.mark.parametrize("src", ["", "   \n"])
def test_empty_code_yields_no_chunks(src: str) -> None:
    assert CodeChunker(CFG).chunk(code_doc(src, "e.py"), title=None) == []
