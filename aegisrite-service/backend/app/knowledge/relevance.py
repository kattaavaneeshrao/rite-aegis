"""Which retrieved knowledge is about the incident at hand (Aegis v2 refinement, Diagnose).

The knowledge base ranks by meaning, so an incident about ORA-00001 (a unique constraint)
can bring back the syntax-error fault's fixes: the words "insert", "target" and an Oracle error
code are close enough. A model shown them cites them, and a person reads a cause that rests on
another fault's fix. Code decides before the model sees anything, from what the incident says
and what the passage says:

- a passage about the incident's own rule is kept;
- a passage that names an error code the incident names (ORA-00001, KUP-04040) is kept;
- a passage that names error codes, but none that the incident names, is about something
  else, so it is dropped;
- a passage about another rule is dropped for a known fault (a sibling fault is not support);
  for an unknown anomaly it is kept only with a shared error code or at least
  MIN_SHARED_OTHER_RULE distinctive words (the table's name does not count: past fixes on the
  same table are about whatever broke then);
- a passage about no rule in particular is kept when it names the incident's table or shares
  enough distinctive words.

`past incidents` follow the same idea: an incident that matched only because it was on the
same table, with nothing else in common with the error text, is another problem.
"""

import re
from dataclasses import dataclass, field, replace

from app.knowledge.fallback import words
from app.knowledge.types import Knowledge, Passage, PastIncident, PastIncidents

# ORA-00001, KUP-04040, SQL-1204, RS-TGT-001: letters, optionally a second group, digits.
_CODE = re.compile(r"\b[A-Z]{2,5}(?:-[A-Z]{2,5})?-\d{2,6}\b")
# A rule code as the catalog names it: F19, U01 (also inside "fix:seed-f19-stallion-prod").
_RULE = re.compile(r"(?<![A-Za-z0-9])[FUfu]\d{2}(?![A-Za-z0-9])")
_HEADER = re.compile(r"^(?:rule|fault):\s*(\S+)", re.MULTILINE)
MIN_SHARED_WORDS = 2
MIN_SHARED_OTHER_RULE = 3
# Words every fault in this product shares, so sharing them says nothing.
_GENERIC = frozenset(
    [
        "insert",
        "target",
        "instance",
        "load",
        "loader",
        "loading",
        "data",
        "row",
        "record",
        "extract",
        "extraction",
        "source",
        "process",
        "service",
        "query",
        "report",
        "create",
        "creating",
        "usual",
        "fix",
        "ritesync",
        "oracle",
        "database",
        "exception",
        "sqlexception",
    ]
)


def error_codes(text: str) -> set[str]:
    """The error codes a text names, upper-cased: ORA-00001, KUP-04040, RS-TGT-001."""
    return set(_CODE.findall(text.upper()))


def rules_of(passage: Passage) -> set[str]:
    """The rule codes a passage is about (F19, ...), upper-cased: those its reference, title
    and heading name ("catalog:F19", "fix:seed-f19-summit-dev", "runbook > F03 Invalid ..."), and
    the rule a fix or catalog record states in its first lines ("rule: F01", "fault: F01")."""
    labels = [passage.ref, passage.title, passage.heading]
    head = [m.group(1) for m in _HEADER.finditer(passage.content[:400])]
    return {m.upper() for label in [*labels, *head] if label for m in _RULE.findall(label)}


@dataclass(frozen=True)
class Subject:
    """What an incident is about: its rule (None for an unknown anomaly), its table, and the
    text it can be matched on (the evidence lines, the summary, a question asked about it)."""

    text: str
    rule: str | None = None
    entity: str | None = None
    codes: frozenset[str] = field(init=False)
    words: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "codes", frozenset(error_codes(self.text)))
        object.__setattr__(self, "words", frozenset(self._distinctive(self.text)))

    def _distinctive(self, text: str) -> set[str]:
        entity = (self.entity or "").lower()
        return {w for w in words(text) if w not in _GENERIC and w != entity}

    def shares(self, text: str) -> int:
        return len(self.words & self._distinctive(text))


def why_relevant(passage: Passage, subject: Subject) -> str | None:
    """The reason a passage is about the incident, or None when it is not."""
    about = rules_of(passage)
    if subject.rule and subject.rule.upper() in about:
        return f"same rule {subject.rule}"
    text = f"{passage.title or ''} {passage.heading or ''} {passage.content}"
    named = error_codes(text)
    if named & subject.codes:
        return "same error code " + ", ".join(sorted(named & subject.codes))
    if subject.codes and named:
        return None  # it names other codes than the incident's: another problem
    if about:
        # Another fault's passage. For a known fault that is a sibling fault, never support. For
        # an unknown anomaly it counts only when the wording is clearly the same.
        if subject.rule is None and subject.shares(text) >= MIN_SHARED_OTHER_RULE:
            return "similar words"
        return None
    if subject.shares(text) >= MIN_SHARED_WORDS:
        return "similar words"
    if subject.entity and subject.entity.upper() in text.upper():
        return f"same table {subject.entity}"
    return None


def relevant_passages(passages: list[Passage], subject: Subject) -> list[Passage]:
    """Only the passages about the incident, numbered again from c1 in their order."""
    kept = [p for p in passages if why_relevant(p, subject) is not None]
    return [replace(p, citation_id=f"c{n}") for n, p in enumerate(kept, start=1)]


def relevant_incidents(incidents: list[PastIncident], subject: Subject) -> list[PastIncident]:
    """Past incidents that share more than the table with the incident: its rule, or an error
    code, or distinctive words of its text. Without any text to compare, nothing is dropped."""
    if not subject.text.strip():
        return list(incidents)
    kept: list[PastIncident] = []
    for incident in incidents:
        reasons = " ".join(incident.reasons)
        only_table = bool(incident.reasons) and not (
            "same rule" in reasons or "similar error text" in reasons
        )
        if not only_table:
            kept.append(incident)
            continue
        text = f"{incident.title or ''} {incident.summary} {incident.root_cause or ''}"
        if error_codes(text) & subject.codes or subject.shares(text) >= MIN_SHARED_WORDS:
            kept.append(incident)
    return kept


def narrow(knowledge: Knowledge, subject: Subject) -> Knowledge:
    """`knowledge` cut to what is about the incident, with a note when something was left out,
    so the model says the knowledge base had nothing instead of reaching for what it was given."""
    kept = relevant_passages(knowledge.passages, subject)
    left_out = len(knowledge.passages) - len(kept)
    if not left_out:
        return knowledge
    said = (
        f"{left_out} knowledge-base passages about other faults or errors were left out"
        if kept
        else "the knowledge base has nothing about this error (what it returned was about "
        "other faults or errors, and was left out)"
    )
    note = "; ".join(part for part in (knowledge.note, said) if part)
    return replace(knowledge, passages=kept, note=note)


def narrow_past(past: PastIncidents, subject: Subject) -> PastIncidents:
    """`past` without the incidents that only share the incident's table."""
    return replace(past, incidents=relevant_incidents(past.incidents, subject))
