"""What a database box's read-only user needs so Aegis can read the connections in use, per
engine, said once: the box's Test button and GET /health/databases both use these lines, and
docs/runbooks/adding-an-application.md carries the matching statements."""

# One sentence fragment per sampled engine, naming what to grant. MariaDB is the "MySQL" engine
# on the System Map and uses the MySQL line.
GRANT_HINT: dict[str, str] = {
    "PostgreSQL": "grant pg_monitor to this user",
    "Oracle": "grant SELECT on v_$session and v_$parameter to this user",
    "MySQL": "grant USAGE on *.* to this user (MariaDB too)",
    "SQL Server": "grant VIEW SERVER STATE to this user",
}


def sessions_note(engine: str) -> str | None:
    """The sentence shown on a database that is timed but whose connections can't be read;
    None for an engine that is not sampled."""
    hint = GRANT_HINT.get(engine)
    return None if hint is None else f"Connection use can't be read: {hint}"


def unreadable_detail(engine: str) -> str:
    """The same for the Test button's detail, lower case so it follows the other facts."""
    hint = GRANT_HINT.get(engine)
    return (
        "connection use can't be read" if hint is None else f"connection use can't be read: {hint}"
    )
