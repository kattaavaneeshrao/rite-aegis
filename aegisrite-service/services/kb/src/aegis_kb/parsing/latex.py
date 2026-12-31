"""LaTeX parser for the coding agent's versioned manuals (TRD 8.2 lists LaTeX explicitly).

Not a TeX engine: it understands the structure that matters for retrieval (sections, lists,
tables, verbatim/listing code) and flattens inline markup to readable text.
"""

from __future__ import annotations

import re

from aegis_kb.domain import Block, BlockKind, ParsedDocument, RawDocument
from aegis_kb.parsing.base import decode_text
from aegis_kb.parsing.html import table_to_markdown

_COMMENT = re.compile(r"(?<!\\)%.*")
_SECTION = re.compile(
    r"\\(part|chapter|section|subsection|subsubsection|paragraph|subparagraph)\*?\s*(?:\[[^\]]*\])?\s*\{"
)
_ENV = re.compile(
    r"\\begin\{(verbatim\*?|lstlisting|minted|tabular\*?|longtable|itemize|enumerate|description)\}(\[[^\]]*\])?(\{[^}]*\})?"
)
_TITLE = re.compile(r"\\title\s*\{")


def _brace_arg(s: str, start: int) -> tuple[str, int]:
    """Return the text of the balanced {...} group whose '{' is at s[start-1]; and the index after '}'."""
    depth, i = 1, start
    while i < len(s) and depth:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        depth += c == "{"
        depth -= c == "}"
        i += 1
    return s[start : i - 1], i


_INLINE_ONE = re.compile(
    r"\\(?:textbf|textit|emph|texttt|textsf|textrm|underline|mbox|text|mathrm|textsc|url|path|nolinkurl)\s*\{([^{}]*)\}"
)
_HREF = re.compile(r"\\href\s*\{([^{}]*)\}\s*\{([^{}]*)\}")
_CITE = re.compile(r"\\(?:cite|citep|citet|ref|eqref|autoref|pageref)\s*(?:\[[^\]]*\])?\s*\{([^{}]*)\}")
_DROP_ONE = re.compile(
    r"\\(?:label|index|vspace|hspace|vskip|noindent|newpage|clearpage|centering|bigskip|medskip|smallskip)\*?\s*(?:\{[^{}]*\})?"
)
_FOOTNOTE = re.compile(r"\\footnote\s*\{([^{}]*)\}")
_ESCAPES = {
    r"\_": "_",
    r"\%": "%",
    r"\&": "&",
    r"\#": "#",
    r"\$": "$",
    r"\{": "{",
    r"\}": "}",
    r"\~": "~",
    "~": " ",
}


def clean_inline(s: str) -> str:
    prev = None
    while prev != s:
        prev = s
        s = _HREF.sub(r"\2 (\1)", s)
        s = _CITE.sub(r"[\1]", s)
        s = _FOOTNOTE.sub(r" (\1)", s)
        s = _INLINE_ONE.sub(r"\1", s)
    s = _DROP_ONE.sub("", s)
    for k, v in _ESCAPES.items():
        s = s.replace(k, v)
    s = re.sub(r"\\\\(\[[^\]]*\])?", "\n", s)
    s = re.sub(r"\\[a-zA-Z]+\*?(?:\[[^\]]*\])?", "", s)  # any remaining command word
    s = re.sub(r"[{}]", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


class LatexParser:
    def parse(self, raw: RawDocument) -> ParsedDocument:
        src = _COMMENT.sub("", decode_text(raw.content))
        title = None
        tm = _TITLE.search(src)
        if tm:
            title = clean_inline(_brace_arg(src, tm.end())[0])
        begin = src.find("\\begin{document}")
        if begin != -1:
            end = src.find("\\end{document}")
            src = src[begin + len("\\begin{document}") : end if end != -1 else len(src)]
        has_chapter = bool(re.search(r"\\chapter\b", src))
        level_of = {
            "part": 1,
            "chapter": 1,
            "section": 2 if has_chapter else 1,
            "subsection": 3 if has_chapter else 2,
            "subsubsection": 4 if has_chapter else 3,
            "paragraph": 5,
            "subparagraph": 6,
        }
        blocks: list[Block] = []
        pos = 0
        buf: list[str] = []

        def flush_text(text: str) -> None:
            for chunk in re.split(r"\n\s*\n", text):
                c = clean_inline(chunk)
                if c and not c.startswith(("maketitle", "tableofcontents")):
                    blocks.append(Block(kind=BlockKind.PARAGRAPH, text=c))

        while pos < len(src):
            sm = _SECTION.search(src, pos)
            em = _ENV.search(src, pos)
            nxt = min((m for m in (sm, em) if m), key=lambda m: m.start(), default=None)
            if nxt is None:
                buf.append(src[pos:])
                break
            buf.append(src[pos : nxt.start()])
            flush_text("".join(buf))
            buf.clear()
            if nxt is sm:
                arg, pos = _brace_arg(src, nxt.end())
                heading = clean_inline(arg).replace("\n", " ")
                if heading:
                    blocks.append(Block(kind=BlockKind.HEADING, text=heading, level=level_of[nxt.group(1)]))
            else:
                name = nxt.group(1).rstrip("*")
                end_tag = f"\\end{{{nxt.group(1)}}}"
                stop = src.find(end_tag, nxt.end())
                body = src[nxt.end() : stop if stop != -1 else len(src)]
                pos = (stop + len(end_tag)) if stop != -1 else len(src)
                self._environment(name, body, blocks)
        flush_text("".join(buf))
        return ParsedDocument(title=raw.title or title, blocks=blocks)

    @staticmethod
    def _environment(name: str, body: str, blocks: list[Block]) -> None:
        if name in ("verbatim", "lstlisting", "minted"):
            code = body.strip("\n")
            if code.strip():
                blocks.append(Block(kind=BlockKind.CODE, text=f"```\n{code}\n```"))
        elif name in ("tabular", "longtable"):
            rows = []
            for line in re.split(r"\\\\", body):
                line = re.sub(
                    r"\\(hline|toprule|midrule|bottomrule|endhead|endfirsthead)\b", "", line
                ).strip()
                if line:
                    rows.append(
                        [clean_inline(c).replace("\n", " ").replace("|", "\\|") for c in line.split("&")]
                    )
            md = table_to_markdown(rows)
            if md:
                blocks.append(Block(kind=BlockKind.TABLE, text=md))
        else:  # itemize / enumerate / description
            items = [
                clean_inline(i).replace("\n", " ") for i in re.split(r"\\item\b\s*(?:\[[^\]]*\])?", body)[1:]
            ]
            marker = "1." if name == "enumerate" else "-"
            lines = [f"{marker} {i}" for i in items if i]
            if lines:
                blocks.append(Block(kind=BlockKind.LIST, text="\n".join(lines)))
