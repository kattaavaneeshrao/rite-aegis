from __future__ import annotations

import io
import json
from typing import Any

import pytest
from docx import Document as DocxDocument
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from aegis_kb.domain import BlockKind, DocFormat, DocType, ParsedDocument, RawDocument
from aegis_kb.errors import ParseError, UnsupportedFormat
from aegis_kb.parsing import detect_format, parse_document


def raw(
    content: bytes | str, fmt: DocFormat, ref: str = "doc", doc_type: DocType = DocType.RUNBOOK, **kw: Any
) -> RawDocument:
    data = content.encode() if isinstance(content, str) else content
    return RawDocument(external_ref=ref, content=data, format=fmt, doc_type=doc_type, **kw)


def kinds(doc: ParsedDocument) -> list[tuple[str, str]]:
    return [(b.kind.value, b.text) for b in doc.blocks]


# ------------------------------------------------------------------------------- detection


def test_detect_format_prefers_magic_then_extension_then_mime() -> None:
    assert detect_format("x.txt", None, b"%PDF-1.7 ...") is DocFormat.PDF
    assert detect_format("a.docx", None, b"PK\x03\x04") is DocFormat.DOCX
    assert detect_format("RUNBOOK.MD", None, b"# t") is DocFormat.MARKDOWN
    assert detect_format("noext", "text/html; charset=utf-8", b"<html>") is DocFormat.HTML
    assert detect_format("noext", None, b"???") is None
    assert detect_format("svc.py", None, b"") is DocFormat.CODE


# ------------------------------------------------------------------------------- markdown

MD = """---
title: Fusion runbook
component_ids: [fusion-bip]
acl_groups: [ops]
evil_key: ignored
---
# Fusion runbook

Intro paragraph
with a soft wrap.

## F01 - 502 Bad Gateway

1. Re-queue the table
2. Wait

| Fault | Action |
| --- | --- |
| F01 | A01 |

```sql
select 1;
```

> Careful with large tables.

<div>raw <b>html</b> block</div>
"""


def test_markdown_structure_frontmatter_and_whitelist() -> None:
    doc = parse_document(raw(MD, DocFormat.MARKDOWN))
    assert doc.title == "Fusion runbook"
    assert doc.metadata == {"title": "Fusion runbook", "component_ids": ["fusion-bip"], "acl_groups": ["ops"]}
    k = kinds(doc)
    assert ("heading", "Fusion runbook") in k and ("heading", "F01 - 502 Bad Gateway") in k
    assert ("paragraph", "Intro paragraph\nwith a soft wrap.") in k
    assert any(kind == "list" and "1. Re-queue the table" in t for kind, t in k)
    assert any(kind == "table" and t.startswith("| Fault | Action |") for kind, t in k)
    assert any(kind == "code" and t.startswith("```sql") for kind, t in k)
    assert any(kind == "quote" and t == "Careful with large tables." for kind, t in k)
    assert any(kind == "paragraph" and t == "raw html block" for kind, t in k)
    levels = {b.text: b.level for b in doc.blocks if b.kind is BlockKind.HEADING}
    assert levels["Fusion runbook"] == 1 and levels["F01 - 502 Bad Gateway"] == 2


def test_markdown_bad_frontmatter_is_a_parse_error() -> None:
    with pytest.raises(ParseError):
        parse_document(raw("---\n: [unclosed\n---\ntext", DocFormat.MARKDOWN))


def test_markdown_empty_document_rejected() -> None:
    with pytest.raises(ParseError):
        parse_document(raw("# only a heading\n", DocFormat.MARKDOWN))


# ------------------------------------------------------------------------------- html

HTML = """<html><head><title>Tab title</title><script>alert(1)</script><style>p{}</style></head>
<body><nav>menu menu</nav><main>
<h1>Loader guide</h1><p>Loads <b>CSV</b> files.<br>Second line.</p>
<h2>Steps</h2><ul><li>one<ul><li>nested</li></ul></li><li>two</li></ul>
<table><tr><th>A</th><th>B | pipe</th></tr><tr><td>1</td><td>2</td></tr></table>
<pre>select *
from t;</pre><!-- hidden comment --><div>loose text<span> more</span></div>
</main><footer>footer junk</footer></body></html>"""


def test_html_drops_chrome_and_keeps_structure() -> None:
    doc = parse_document(raw(HTML, DocFormat.HTML))
    text = "\n".join(t for _, t in kinds(doc))
    assert doc.title == "Loader guide"
    for junk in ("alert", "menu", "footer junk", "hidden comment", "p{}"):
        assert junk not in text
    assert ("paragraph", "Loads CSV files.\nSecond line.") in kinds(doc)
    assert ("list", "- one\n  - nested\n- two") in kinds(doc)
    assert any(k == "table" and "B \\| pipe" in t for k, t in kinds(doc))
    assert ("code", "```\nselect *\nfrom t;\n```") in kinds(doc)
    assert ("paragraph", "loose text more") in kinds(doc)


# ------------------------------------------------------------------------------- docx


def make_docx() -> bytes:
    d = DocxDocument()
    d.core_properties.title = "Sentinel plan"
    d.add_heading("Sentinel plan", 1)
    d.add_paragraph("Intro text.")
    d.add_heading("Faults", 2)
    d.add_paragraph("first", style="List Bullet")
    d.add_paragraph("second", style="List Bullet")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Fault", "Tier"
    t.cell(1, 0).text, t.cell(1, 1).text = "F01", "auto"
    d.add_paragraph("After the table.")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def test_docx_preserves_body_order() -> None:
    doc = parse_document(raw(make_docx(), DocFormat.DOCX))
    assert doc.title == "Sentinel plan"
    assert [k for k, _ in kinds(doc)] == ["heading", "paragraph", "heading", "list", "table", "paragraph"]
    assert kinds(doc)[3][1] == "- first\n- second"
    assert kinds(doc)[4][1].splitlines()[0] == "| Fault | Tier |"


def test_corrupt_docx_is_a_parse_error() -> None:
    with pytest.raises(ParseError):
        parse_document(raw(b"PK\x03\x04 not really", DocFormat.DOCX))


# ------------------------------------------------------------------------------- pdf


def make_pdf(pages: int = 4, *, with_text: bool = True) -> bytes:
    buf = io.BytesIO()
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle(
        "h1", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=20, leading=26, spaceAfter=8
    )
    h2 = ParagraphStyle(
        "h2", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=15, leading=20, spaceAfter=6
    )
    body = ParagraphStyle(
        "body", parent=styles["Normal"], fontName="Helvetica", fontSize=10, leading=13, spaceAfter=8
    )

    def decorate(canvas: Any, doc: Any) -> None:
        canvas.setFont("Helvetica", 8)
        canvas.drawString(2 * cm, A4[1] - 1.2 * cm, "Aegis - Test Document")
        canvas.drawString(A4[0] - 4 * cm, 1.0 * cm, f"Page {doc.page} of {pages}")

    story: list[Any] = []
    if with_text:
        story += [Paragraph("Aegis Handbook", h1)]
        for i in range(pages):
            story += [Paragraph(f"Section {i + 1} overview", h2)]
            story += [Paragraph("The extractor retries a failed table after a short wait. " * 6, body)]
            story += [
                Paragraph("• first bullet that explains the retry", body),
                Paragraph("• second bullet", body),
            ]
            if i == 1:
                tbl = Table(
                    [
                        ["Fault", "Action", "Tier"],
                        ["F01", "Re-queue", "auto"],
                        ["F16", "Purge staging", "approve"],
                    ]
                )
                tbl.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.black)]))
                story += [tbl, Spacer(1, 12)]
            if i < pages - 1:
                story.append(PageBreak())
    else:
        story = [Spacer(1, 1)]
    hook = decorate if with_text else (lambda _c, _d: None)  # a page with no text at all
    SimpleDocTemplate(buf, pagesize=A4).build(story, onFirstPage=hook, onLaterPages=hook)
    return buf.getvalue()


def test_pdf_headings_tables_lists_and_running_lines() -> None:
    doc = parse_document(raw(make_pdf(), DocFormat.PDF))
    k = kinds(doc)
    headings = [(b.text, b.level) for b in doc.blocks if b.kind is BlockKind.HEADING]
    assert ("Aegis Handbook", 1) in headings
    assert ("Section 1 overview", 2) in headings and ("Section 4 overview", 2) in headings
    text = "\n".join(t for _, t in k)
    assert "Aegis - Test Document" not in text and "Page 2 of 4" not in text  # running header/footer dropped
    tables = [t for kind, t in k if kind == "table"]
    assert len(tables) == 1 and "| F16 | Purge staging | approve |" in tables[0]
    assert "Purge staging" not in "\n".join(t for kind, t in k if kind != "table")  # not duplicated in text
    lists = [t for kind, t in k if kind == "list"]
    assert lists and lists[0].startswith("• first bullet")
    assert any(kind == "paragraph" and "The extractor retries" in t for kind, t in k)


def test_pdf_without_text_layer_is_rejected() -> None:
    with pytest.raises(ParseError, match="no text layer|no extractable"):
        parse_document(raw(make_pdf(with_text=False), DocFormat.PDF))


def test_garbage_pdf_is_a_parse_error() -> None:
    with pytest.raises(ParseError):
        parse_document(raw(b"%PDF-1.4 garbage", DocFormat.PDF))


# ------------------------------------------------------------------------------- latex

TEX = r"""\documentclass{article}
\title{Coding Agent Manual \texttt{v2}}
\begin{document}
\maketitle
% a comment that must go
\section{Overview}\label{sec:o}
The agent opens \textbf{merge requests} only; see \cite{rfc1} and \href{http://x.io}{the site}.
50\% of faults need a human.\footnote{Per Q3 data}

\subsection{Modes}
\begin{itemize}
  \item Level 1: propose
  \item Level 2: \emph{block}
\end{itemize}
\begin{tabular}{ll}
\hline Fault & Action \\ \hline F01 & Re-queue \\ F16 & Purge \\
\end{tabular}
\begin{lstlisting}[language=Python]
def run(): return 1
\end{lstlisting}
\end{document}"""


def test_latex_sections_lists_tables_code_and_inline_markup() -> None:
    doc = parse_document(raw(TEX, DocFormat.LATEX))
    assert doc.title == "Coding Agent Manual v2"
    k = kinds(doc)
    assert ("heading", "Overview") in k and ("heading", "Modes") in k
    levels = {b.text: b.level for b in doc.blocks if b.kind is BlockKind.HEADING}
    assert levels == {"Overview": 1, "Modes": 2}
    text = "\n".join(t for _, t in k)
    assert "a comment" not in text and "maketitle" not in text and "\\" not in text.replace("\\|", "")
    assert "merge requests only; see [rfc1] and the site (http://x.io)" in text
    assert "50% of faults need a human. (Per Q3 data)" in text
    assert ("list", "- Level 1: propose\n- Level 2: block") in k
    assert any(kind == "table" and "| F16 | Purge |" in t for kind, t in k)
    assert ("code", "```\ndef run(): return 1\n```") in k


def test_latex_chapters_shift_levels() -> None:
    doc = parse_document(
        raw(r"\chapter{One}\section{Two}text here\subsection{Three}more text", DocFormat.LATEX)
    )
    assert [(b.text, b.level) for b in doc.blocks if b.kind is BlockKind.HEADING] == [
        ("One", 1),
        ("Two", 2),
        ("Three", 3),
    ]


# ------------------------------------------------------------------------------- text / code


def test_text_decoding_variants() -> None:
    assert kinds(parse_document(raw("café ok".encode("utf-16"), DocFormat.TEXT)))[0][1] == "café ok"
    assert kinds(parse_document(raw("café".encode("cp1252"), DocFormat.TEXT)))[0][1] == "café"
    assert kinds(parse_document(raw(b"\xef\xbb\xbfhello\n\nworld", DocFormat.TEXT))) == [
        ("paragraph", "hello"),
        ("paragraph", "world"),
    ]


def test_code_parser_passes_source_through_with_language() -> None:
    doc = parse_document(raw("def f(): pass\n", DocFormat.CODE, ref="a/b.py", doc_type=DocType.CODE))
    assert doc.metadata == {"path": "a/b.py", "language": "python"}
    assert doc.blocks[0].text == "def f(): pass\n"


def test_unsupported_format() -> None:
    class Weird(str):
        pass

    r = raw("x", DocFormat.TEXT).model_copy(update={"format": Weird("weird")})
    with pytest.raises(UnsupportedFormat):
        parse_document(r)


# ------------------------------------------------------------------------------- records

FIX = {
    "fix_id": "FIX-1",
    "title": "BIP 502 on AP_INVOICES_ALL",
    "product": "RITESYNC",
    "rule_id": "F01",
    "log_template_id": "T-0007",
    "entity_id": "AP_INVOICES_ALL",
    "component": "fusion-bip",
    "error_text": "HTTP 502 Bad Gateway from BIP",
    "root_cause": "Fusion was being patched.",
    "resolution": "Re-queued after the window.",
    "resolution_type": "action",
    "files_changed": ["a.py", "b.py"],
    "verification_outcome": "verified",
    "resolved_at": "2026-10-01T10:00:00Z",
}


def test_fix_record_blocks_and_payload() -> None:
    doc = parse_document(raw(json.dumps(FIX), DocFormat.FIX_RECORD, doc_type=DocType.FIX))
    assert doc.metadata["header_blocks"] == 1
    header = doc.blocks[0].text
    assert "rule: F01" in header and "files changed: a.py, b.py" in header
    assert [b.text for b in doc.blocks if b.kind is BlockKind.HEADING] == [
        "Error",
        "Root cause",
        "Resolution",
    ]
    assert doc.metadata["payload"]["rule_id"] == "F01"
    assert doc.metadata["payload"]["log_template_id"] == "T-0007"
    assert doc.metadata["payload"]["verification_outcome"] == "verified"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.pop("root_cause"),
        lambda d: d.update(resolution_type="magic"),
        lambda d: d.update(time_to_fix_minutes=-3),
    ],
)
def test_fix_record_validation_errors_are_parse_errors(mutate: Any) -> None:
    bad = dict(FIX)
    mutate(bad)
    with pytest.raises(ParseError, match="invalid FixRecord"):
        parse_document(raw(json.dumps(bad), DocFormat.FIX_RECORD))
    with pytest.raises(ParseError, match="invalid JSON"):
        parse_document(raw("{not json", DocFormat.FIX_RECORD))


def test_incident_catalog_and_template_records() -> None:
    inc = {
        "incident_id": "SEN-7",
        "title": "Loader down",
        "rule_id": "F12",
        "summary": "Stopped.",
        "diagnosis": "OOM",
        "actions": ["restart"],
    }
    d = parse_document(raw(json.dumps(inc), DocFormat.INCIDENT_RECORD))
    assert [b.text for b in d.blocks if b.kind is BlockKind.HEADING] == ["Summary", "Diagnosis", "Actions"]

    cat = {
        "kind": "fault",
        "item_id": "F23",
        "title": "Schema drift",
        "description": "Column too small",
        "usual_fix": "DBA widens",
        "tier": "investigate",
        "attributes": {"implemented": True},
    }
    d = parse_document(raw(json.dumps(cat), DocFormat.CATALOG_ITEM, doc_type=DocType.CATALOG))
    assert d.title == "F23 Schema drift" and d.metadata["payload"]["rule_id"] == "F23"
    assert "implemented: True" in d.blocks[0].text

    tmpl = {
        "template_id": "T-9",
        "template": "ORA-<*>: value too large",
        "examples": [f"line {i}" for i in range(9)],
        "rule_id": "F23",
    }
    d = parse_document(raw(json.dumps(tmpl), DocFormat.LOG_TEMPLATE, doc_type=DocType.TEMPLATE))
    assert d.blocks[-1].text.count("line") == 5  # examples capped


F01_RULE: dict[str, Any] = {
    "kind": "fault",
    "item_id": "F01",
    "title": "502 Bad Gateway on one table",
    "action": {"code": "A01", "parameters": {"table": "{entity}"}},
    "detection": {
        "grouping_window_seconds": 900,
        "entity": "entity_id",
        "match": {"level": ["error"], "message_regex": "502 Bad Gateway for table (?P<entity_id>\\w+)"},
    },
}


def test_a_fault_with_a_rule_shows_how_it_is_detected() -> None:
    d = parse_document(raw(json.dumps(F01_RULE), DocFormat.CATALOG_ITEM, doc_type=DocType.CATALOG))
    assert "action: A01" in d.blocks[0].text
    at = next(
        i for i, b in enumerate(d.blocks) if b.kind is BlockKind.HEADING and b.text == "How it is detected"
    )
    text = d.blocks[at + 1].text
    assert "level is error" in text and "1 such line(s) within 60 s" in text


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"detection": {**F01_RULE["detection"], "match": {}}}, "at least one condition"),
        ({"detection": {**F01_RULE["detection"], "treshold": {"count": 1}}}, "treshold"),
        ({"action": {"code": "ACT-1"}}, "code"),
        ({"action_plan": [{"code": "A02"}, {"code": "A03"}]}, "either action or action_plan"),
        ({"action": None, "action_plan": []}, "action_plan"),
    ],
)
def test_a_rule_definition_with_a_mistake_is_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse_document(raw(json.dumps(F01_RULE | change), DocFormat.CATALOG_ITEM, doc_type=DocType.CATALOG))


def test_a_fault_with_a_plan_shows_its_steps_in_order() -> None:
    plan = {"action": None, "action_plan": [{"code": "A02"}, {"code": "A03"}]}
    d = parse_document(raw(json.dumps(F01_RULE | plan), DocFormat.CATALOG_ITEM, doc_type=DocType.CATALOG))
    assert "action plan: A02 then A03" in d.blocks[0].text


def test_jira_issue_with_adf_and_comments() -> None:
    issue = {
        "key": "SEN-5",
        "fields": {
            "summary": "Loader fails",
            "status": {"name": "Open"},
            "labels": ["loader"],
            "components": [{"name": "loader"}],
            "description": {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": "Fails on file X."}]},
                    {
                        "type": "bulletList",
                        "content": [
                            {
                                "type": "listItem",
                                "content": [
                                    {"type": "paragraph", "content": [{"type": "text", "text": "step one"}]}
                                ],
                            }
                        ],
                    },
                    {"type": "codeBlock", "content": [{"type": "text", "text": "ORA-12899"}]},
                ],
            },
            "comment": {
                "comments": [
                    {
                        "author": {"displayName": "alice"},
                        "created": "2026-10-02T10:00:00.000+0000",
                        "body": "first",
                    },
                    {
                        "author": {"displayName": "bob"},
                        "created": "2026-10-03T10:00:00.000+0000",
                        "body": {
                            "type": "doc",
                            "content": [
                                {"type": "paragraph", "content": [{"type": "text", "text": "second"}]}
                            ],
                        },
                    },
                ]
            },
        },
    }
    doc = parse_document(raw(json.dumps(issue), DocFormat.JIRA, doc_type=DocType.JIRA))
    texts = [b.text for b in doc.blocks]
    assert texts[0] == "SEN-5: Loader fails"
    assert any("Fails on file X." in t and "- step one" in t and "ORA-12899" in t for t in texts)
    assert "alice (2026-10-02): first" in texts and "bob (2026-10-03): second" in texts
    assert doc.metadata["payload"] == {"jira_key": "SEN-5", "jira_status": "Open"}
    with pytest.raises(ParseError):
        parse_document(raw('{"nope": 1}', DocFormat.JIRA))
