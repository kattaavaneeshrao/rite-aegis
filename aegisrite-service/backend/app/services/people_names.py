"""How a person is named in what Aegis writes for people to read (a review's summary, a
notification): by the name in the people table, else by role, else as "a person" -- never by an
email address, and never by the redaction token the gateway puts where an address was.

The Oversight model is shown "person A" and "person B" instead of addresses (app.oversight.review),
and a model's own words may repeat a redaction token; `scrub_text` turns both kinds of leftover
into plain words.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.person import Person

A_PERSON = "a person"
EMAIL = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# What the redaction library writes where it removed something: [REDACTED:EMAIL], [REDACTED:CARD].
TOKEN = re.compile(r"\[REDACTED(?::([A-Z_]+))?\]")
ROLE_WORDS = {
    "Admin": "an Admin",
    "Operator": "an Operator",
    "OnCall": "the on-call engineer",
    "SecOps": "a security reviewer",
    "CodeOwner": "a code owner",
}


@dataclass(frozen=True)
class Named:
    name: str
    roles: tuple[str, ...]

    @property
    def label(self) -> str:
        """The name, else the first known role in words, else "a person"."""
        if self.name.strip():
            return self.name.strip()
        for role in self.roles:
            if role in ROLE_WORDS:
                return ROLE_WORDS[role]
        return A_PERSON


async def people_by_email(session: AsyncSession, emails: Iterable[str]) -> dict[str, Named]:
    """The people table's entries for these addresses (by lower case), the ones it has."""
    wanted = {e.strip().lower() for e in emails if e and "@" in e}
    if not wanted:
        return {}
    rows = await session.execute(
        select(Person.email, Person.name, Person.roles).where(func.lower(Person.email).in_(wanted))
    )
    return {email.lower(): Named(name, tuple(roles)) for email, name, roles in rows.all()}


def label_of(known: dict[str, Named], who: str | None) -> str:
    """How to write this person: their name, else role, else "a person" for an address the table
    does not know. A plain actor name that is not an address (such as "aegis") stays as it is."""
    if not who:
        return A_PERSON
    entry = known.get(who.strip().lower())
    if entry is not None:
        return entry.label
    return A_PERSON if "@" in who else who


async def person_label(session: AsyncSession, who: str | None) -> str:
    """One person's label (see `label_of`)."""
    return label_of(await people_by_email(session, [who] if who else []), who)


def scrub_text(text: str, known: dict[str, Named]) -> str:
    """`text` with every email address replaced by its person's label, and every redaction token
    by plain words ("a person" for an email token, "(hidden)" for any other)."""

    def address(match: re.Match[str]) -> str:
        return label_of(known, match.group(0))

    def token(match: re.Match[str]) -> str:
        return A_PERSON if match.group(1) == "EMAIL" else "(hidden)"

    return TOKEN.sub(token, EMAIL.sub(address, text))


async def scrub(session: AsyncSession, *texts: str) -> list[str]:
    """`scrub_text` over several texts, with one look at the people table."""
    found = {m.group(0) for text in texts for m in EMAIL.finditer(text)}
    known = await people_by_email(session, found)
    return [scrub_text(text, known) for text in texts]
