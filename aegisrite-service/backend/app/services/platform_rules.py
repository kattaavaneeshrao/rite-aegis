"""Rules the platform gives every product (decision G9).

Incidents, grouping keys and the decision gate all assume a rule. For problems no pack rule
describes, every product gets two platform rules, written by the pack sync next to the pack's
own and never disabled by it:

- U01 Unknown fault: a rule-free check (new error type, error-rate spike, freshness or SLA
  breach, silence, a map component not answering its probe) found something no known fault
  covers. Grouped per component over 30 minutes. Its
  priority comes from the impact seen (detection plan 8.2), not from here.
- U02 Many unknown faults: more than 10 unknown faults on one product within an hour become one
  incident instead of dozens.

Both are tier `investigate`: the decision gate never runs an action for them (check 9). The
console calls their incidents "Unknown fault" and every catalog rule's "Known fault"; an unknown
fault's title is what was seen, then the cause once Diagnose has found it.
"""

from typing import Any

PLATFORM_VERSION = "platform-3"
UNCLASSIFIED = "U01"
STORM = "U02"
# The platform's rules: an incident raised by one of them is an unknown fault.
UNKNOWN_FAULTS = frozenset({UNCLASSIFIED, STORM})

PLATFORM_RULES: tuple[dict[str, Any], ...] = (
    {
        "code": UNCLASSIFIED,
        "name": "Unknown fault",
        "component": "Any",
        "signature": (
            "Something is wrong that no known fault describes: an error type not seen in the "
            "last 24 hours, an error rate over three times its normal level, a table missing its "
            "expected load, a source that has gone silent, or a component on the System Map "
            "that stopped answering its probe."
        ),
        "default_tier": "investigate",
        "default_priority": "MEDIUM",
        "grouping_window_seconds": 1800,
        "action_code": None,
        "action_parameters": None,
        "action_plan": None,
        "enabled": True,
        # Raised by the rule-free checks and the fallback, never by the pre-filter.
        "detection": None,
    },
    {
        "code": STORM,
        "name": "Many unknown faults",
        "component": "Product",
        "signature": (
            "More than 10 unknown faults on one product within an hour: likely one "
            "underlying problem showing up in many places."
        ),
        "default_tier": "investigate",
        "default_priority": "HIGH",
        "grouping_window_seconds": 3600,
        "action_code": None,
        "action_parameters": None,
        "action_plan": None,
        "enabled": True,
        # Raised by the rule-free checks and the fallback, never by the pre-filter.
        "detection": None,
    },
)


def platform_rule_rows() -> list[dict[str, Any]]:
    return [{**rule, "pack_version": PLATFORM_VERSION} for rule in PLATFORM_RULES]
