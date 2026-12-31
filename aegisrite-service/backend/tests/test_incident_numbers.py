"""An incident's id ends in its running number across Aegis, from the database, padded to six
digits: INC-U01-202611240520-000042 is the 42nd incident Aegis has opened.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import re
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import incident_key
from tests.incident_helpers import load_incident, raise_incident

OPENED = datetime(2026, 11, 24, 5, 20, 41, tzinfo=UTC)
KEY = re.compile(r"^INC-(?P<rule>[A-Z0-9]+)-(?P<at>\d{12})-(?P<number>\d{6,})$")


# --- No database ---


def test_the_id_is_the_rule_the_minute_and_the_running_number() -> None:
    assert incident_key("U01", OPENED, 42) == "INC-U01-202611240520-000042"
    assert incident_key("F12", OPENED, 1) == "INC-F12-202611240520-000001"


def test_past_six_digits_the_number_just_grows() -> None:
    assert incident_key("U01", OPENED, 1_234_567) == "INC-U01-202611240520-1234567"


# --- against PostgreSQL ------------------------------------------------------------------------


async def test_each_new_incident_takes_the_next_number(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    first_id, _ = await raise_incident(session_factory)
    second_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")

    first = KEY.match((await load_incident(session_factory, first_id)).incident_key)
    second = KEY.match((await load_incident(session_factory, second_id)).incident_key)
    assert first is not None and second is not None
    assert first["rule"] == second["rule"] == "F01"
    # Tests share one database and its sequence: only the step between the two is known.
    assert int(second["number"]) == int(first["number"]) + 1
