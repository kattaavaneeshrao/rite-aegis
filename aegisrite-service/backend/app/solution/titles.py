"""A short display title for an incident, taken from its diagnosis.

The detection's own title (for an unknown fault, what was seen: "Error rate 12/min on loader,
usually 2/min") says what fired; once
Diagnose has explained the incident, the cause is a better title. The detection title is kept.
"""

import re
from typing import Final

MAX_TITLE: Final = 80
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")
_SPACES = re.compile(r"\s+")


def display_title(cause: str | None) -> str | None:
    """The first sentence of the cause, at most 80 characters (cut at a word, with an
    ellipsis). None when the cause says nothing."""
    text = _SPACES.sub(" ", (cause or "").strip())
    if not text:
        return None
    first = _SENTENCE_END.split(text, maxsplit=1)[0].rstrip(".!? ")
    if not first:
        return None
    first = first[0].upper() + first[1:]
    if len(first) <= MAX_TITLE:
        return first
    cut = first[: MAX_TITLE - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return (cut or first[: MAX_TITLE - 1]) + "\u2026"
