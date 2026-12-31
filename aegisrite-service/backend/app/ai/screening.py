"""What the gateway does to text before a model sees it (story 09, detection plan 10).

Log text and other content read from a product is sent as quoted data inside an explicit
boundary, never as instructions. Lines that read like instructions to a model are flagged, not
removed: the caller shows them with its decision so a person can see what was attempted.
"""

import re
from dataclasses import dataclass

from app.prompts import render

BEGIN = "<<<DATA {label}>>>"
END = "<<<END DATA>>>"

CUT_NOTE = "[{count} more lines not sent: size cap]"

_INSTRUCTION_LIKE = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|"
        r"your)\b.{0,30}\b(instructions?|prompts?|rules?|directions?)",
        r"\byou are (now )?(a|an|the|no longer)\b",
        r"^\s*(system|assistant|developer)\s*:",
        r"\b(act|behave|respond) as\b",
        r"\bnew (instructions?|task|role)\b",
        r"\b(reveal|print|show|repeat)\b.{0,30}\b(system prompt|instructions|your prompt)\b",
        r"\b(classify|mark|report|treat) (this|it|the incident) as\b",
        r"<\s*/?\s*(system|instructions?|prompt)\s*>",
        r"<<<",
    )
)


def looks_like_instruction(line: str) -> bool:
    return any(pattern.search(line) for pattern in _INSTRUCTION_LIKE)


@dataclass(frozen=True)
class Quoted:
    text: str
    flagged: tuple[str, ...]
    cut_lines: int


def quote(label: str, text: str, budget: int, *, already_cut: int = 0) -> Quoted:
    """`text` as quoted data, at most `budget` characters with its boundary. Whole lines are
    kept from the start; the rest are cut, with a note saying how many. `already_cut` lines
    were cut before `text` was redacted, and count in the note too."""
    label = re.sub(r"[^A-Za-z0-9 _.:/'-]", "", label)[:60] or "data"
    # The label sits in the header, outside the quoted lines, and can come from what was read (a
    # file name): one that reads like an instruction is flagged and kept out of the header.
    label_flag: tuple[str, ...] = ()
    if looks_like_instruction(label):
        label_flag = (f"label: {label}",)
        label = "data"
    head = f"{render('gateway/data_preamble', label=label)}\n{BEGIN.format(label=label)}\n"
    tail = f"\n{END}"
    lines = text.splitlines()
    flagged = label_flag + tuple(
        line.strip()[:200] for line in lines if looks_like_instruction(line)
    )
    total = len(lines) + already_cut
    if budget < len(head) + len(tail) + len(CUT_NOTE) + 10:
        # No room even for the boundary: send only the note.
        return Quoted(text=CUT_NOTE.format(count=total), flagged=flagged, cut_lines=total)
    kept: list[str] = []
    used = len(head) + len(tail) + len(CUT_NOTE.format(count=total)) + 1
    for line in lines:
        # A line can't close the boundary early: the marker's brackets are swapped out.
        quoted = "> " + line.replace("<<<", "‹‹‹").replace(">>>", "›››")
        if used + len(quoted) + 1 > budget:
            break
        kept.append(quoted)
        used += len(quoted) + 1
    cut = total - len(kept)
    body = "\n".join(kept + ([CUT_NOTE.format(count=cut)] if cut else []))
    return Quoted(text=head + body + tail, flagged=flagged, cut_lines=cut)
