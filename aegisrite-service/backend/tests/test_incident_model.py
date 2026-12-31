"""The incident table's one-open-incident rule names the same states as the code."""

from sqlalchemy import Index

from app.models.incident import TERMINAL_STATES, Incident


def test_the_open_incident_rule_leaves_out_exactly_the_terminal_states() -> None:
    (rule,) = (
        arg
        for arg in Incident.__table_args__
        if isinstance(arg, Index) and arg.name == "uq_incidents_open_grouping_key"
    )
    states = ", ".join(repr(state) for state in TERMINAL_STATES)
    assert str(rule.dialect_options["postgresql"]["where"]) == f"NOT (status IN ({states}))"
