"""Independent test oracle and case generator for the Aegis decision-gate policy.

The decision gate is written in Rego by another engineer. This module encodes the same
specification separately, in plain Python, so the two implementations can be compared case
by case. It never reads the Rego policy.

* ``decide(doc)`` is the oracle: a direct encoding of checks 0-10 of the specification.
* The case builders produce three families of named cases:

  - ``matrix/...``    the full cross product of the decision dimensions (2,304 cases);
  - ``edge/...``      targeted boundaries (scope matching, window and freeze edges, ...);
  - ``malformed/...`` invalid inputs, every one of which must HOLD at check 0.

* ``main()`` writes ``policies/tests/matrix/cases.json`` as ``{"cases": [...]}``; each case is
  ``{"name", "input", "expected"}`` and ``expected`` is the oracle's decision.

Every edge and malformed case also carries a hand-written expectation, and every matrix case
one derived from its flags alone; generation fails if ``decide`` disagrees with either. The
output is deterministic: no randomness, stable ordering, sorted keys, LF line endings.

Where the specification is silent, the oracle assumes:

* a whole-number float such as ``1.0`` is an integer (JSON has a single number type);
* timestamps match ``YYYY-MM-DDTHH:MM:SS[.fraction](Z|+HH:MM|-HH:MM)`` with a real calendar
  date and no leap second; an offset is compared as the instant it denotes, and the weekday
  and time of day of ``now`` are taken in UTC;
* ``HH:MM`` is exactly two digits each, 00-23 and 00-59, so ``24:00`` is not valid;
* a freeze whose start is not before its end is valid and simply never covers ``now``;
* a top-level input that is not a JSON object is invalid.

Regenerate from any working directory with::

    python policies/tools/generate_matrix.py
"""

import copy
import itertools
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

Doc = dict[str, Any]
Decision = dict[str, Any]
Case = dict[str, Any]
Patch = dict[str, Any]  # dotted path -> new value, e.g. {"limits.per_hour": 5}

OUTPUT = Path(__file__).resolve().parents[1] / "tests" / "matrix" / "cases.json"

TIERS = ("auto", "approve", "human", "investigate")
ENV_MODES = ("shadow", "supervised", "autonomous")
NAME_KEYS = ("product", "environment", "entity", "rule", "agent")
TOP_LEVEL_KEYS = (
    "schema_version", "now", *NAME_KEYS, "tier", "env_mode", "action", "approval",
    "killswitch", "agent_pauses", "forced_shadow", "holds", "allow_list", "limits", "counters",
)
LIMIT_KEYS = ("per_hour", "per_action_entities", "windows", "freezes")

NS_PER_SECOND = 1_000_000_000
NS_PER_DAY = 86_400 * NS_PER_SECOND
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

RFC3339 = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})", re.ASCII
)
CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)", re.ASCII)


# --------------------------------------------------------------------------------------------
# The oracle
# --------------------------------------------------------------------------------------------


def decide(doc: Any) -> Decision:
    """Return the gate decision for one input document; the first matching check decides."""
    if not is_valid_input(doc):
        return _decision("HOLD", 0, "invalid_input")

    killswitch = doc["killswitch"]
    if killswitch["on"]:
        reason = "killswitch_unreadable" if killswitch["unreadable"] else "killswitch"
        return _decision("HOLD", 1, reason)

    if any(_scope_matches(pause, doc) for pause in doc["agent_pauses"]):
        return _decision("HOLD", 2, "agent_paused")

    if any(hold["entity"] == doc["entity"] for hold in doc["holds"]):
        return _decision("HOLD", 3, "security_hold")

    forced = any(_scope_matches(entry, doc) for entry in doc["forced_shadow"])
    if doc["env_mode"] == "shadow" or forced:
        return {**_decision("SHADOW", 4, "shadow"), "would_be": _gate(doc)}

    return _gate(doc)


def _gate(doc: Doc) -> Decision:
    """Checks 5-10: the decision once checks 0-4 have let the input through.

    A person's approval satisfies checks 6, 7 and 8, the checks that ask for one; it never
    satisfies check 5 (specification version 2026.10.2, decision E2).
    """
    action = doc["action"]
    approved = doc["approval"]["present"]
    if not (action["enabled"] and action["id"] in doc["allow_list"]):
        return _decision("NEEDS_APPROVAL", 5, "action_not_allowed")
    if _limit_reached(doc) and not approved:
        return _decision("NEEDS_APPROVAL", 6, "limit_or_window")
    if doc["env_mode"] == "supervised" and doc["tier"] == "auto" and not approved:
        return _decision("NEEDS_APPROVAL", 7, "supervised_auto_tier")
    if doc["tier"] == "approve" and not approved:
        return _decision("NEEDS_APPROVAL", 8, "approval_required")
    if doc["tier"] in ("human", "investigate"):
        return _decision("NO_ACTION", 9, "manual_tier")
    return _decision("RUN", 10, "all_checks_passed")


def _decision(outcome: str, check: int, reason: str) -> Decision:
    return {"outcome": outcome, "check": check, "reason": reason}


def _scope_matches(entry: Doc, doc: Doc) -> bool:
    """Same agent, and product / environment each missing, null or equal to the input's."""
    return (
        entry["agent"] == doc["agent"]
        and _wildcard_or_equal(entry.get("product"), doc["product"])
        and _wildcard_or_equal(entry.get("environment"), doc["environment"])
    )


def _wildcard_or_equal(scope_value: str | None, actual: str) -> bool:
    return scope_value is None or scope_value == actual


def _limit_reached(doc: Doc) -> bool:
    """Check 6: hourly cap, per-action entity cap, outside every window, or inside a freeze."""
    limits = doc["limits"]
    now = parse_instant(doc["now"])
    per_hour = limits["per_hour"]
    per_action = limits["per_action_entities"]
    windows = limits["windows"]
    return (
        (per_hour is not None and doc["counters"]["actions_last_hour"] >= per_hour)
        or (per_action is not None and doc["action"]["entity_count"] > per_action)
        or (len(windows) > 0 and not any(_inside_window(now, window) for window in windows))
        or any(_inside_freeze(now, freeze) for freeze in limits["freezes"])
    )


def _inside_window(now: int, window: Doc) -> bool:
    """ISO weekday listed, and start <= time of day < end at full (sub-second) precision."""
    time_of_day = now % NS_PER_DAY
    return (
        iso_weekday(now) in window["days"]
        and parse_clock(window["start"]) <= time_of_day < parse_clock(window["end"])
    )


def _inside_freeze(now: int, freeze: Doc) -> bool:
    return parse_instant(freeze["start"]) <= now < parse_instant(freeze["end"])


# --------------------------------------------------------------------------------------------
# Check 0: input validation (schema version 1)
# --------------------------------------------------------------------------------------------


def is_valid_input(doc: Any) -> bool:
    """True when ``doc`` satisfies every rule of input schema version 1."""
    if not isinstance(doc, dict) or any(key not in doc for key in TOP_LEVEL_KEYS):
        return False
    counters = doc["counters"]
    return (
        _is_int(doc["schema_version"])
        and doc["schema_version"] == 1
        and _parses(parse_instant, doc["now"])
        and all(_is_name(doc[key]) for key in NAME_KEYS)
        and doc["tier"] in TIERS
        and doc["env_mode"] in ENV_MODES
        and _is_valid_action(doc["action"])
        and _has_booleans(doc["approval"], "present")
        and _has_booleans(doc["killswitch"], "on", "unreadable")
        and _is_list_of(doc["agent_pauses"], _is_valid_scope)
        and _is_list_of(doc["forced_shadow"], _is_valid_scope)
        and _is_list_of(doc["holds"], _is_valid_hold)
        and _is_list_of(doc["allow_list"], lambda item: isinstance(item, str))
        and _is_valid_limits(doc["limits"])
        and isinstance(counters, dict)
        and _is_int_at_least(counters.get("actions_last_hour"), 0)
    )


def _is_int(value: Any) -> bool:
    """A whole number that is not a boolean: 3 and 3.0 count, 1.5 and true do not."""
    if isinstance(value, bool):
        return False
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def _is_int_at_least(value: Any, minimum: int) -> bool:
    return _is_int(value) and value >= minimum


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and value != ""


def _is_list_of(value: Any, predicate: Callable[[Any], bool]) -> bool:
    return isinstance(value, list) and all(predicate(item) for item in value)


def _has_booleans(value: Any, *keys: str) -> bool:
    return isinstance(value, dict) and all(isinstance(value.get(key), bool) for key in keys)


def _parses(parser: Callable[[str], int], value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parser(value)
    except ValueError:
        return False
    return True


def _is_valid_action(action: Any) -> bool:
    return (
        isinstance(action, dict)
        and _is_name(action.get("id"))
        and isinstance(action.get("enabled"), bool)
        and _is_int_at_least(action.get("entity_count"), 1)
    )


def _is_valid_scope(entry: Any) -> bool:
    """An agent_pauses / forced_shadow entry: agent required, product / environment optional."""
    return (
        isinstance(entry, dict)
        and _is_name(entry.get("agent"))
        and all(
            entry.get(key) is None or isinstance(entry[key], str)
            for key in ("product", "environment")
        )
    )


def _is_valid_hold(hold: Any) -> bool:
    return isinstance(hold, dict) and _is_name(hold.get("entity"))


def _is_valid_limits(limits: Any) -> bool:
    if not isinstance(limits, dict) or any(key not in limits for key in LIMIT_KEYS):
        return False
    per_hour = limits["per_hour"]
    per_action = limits["per_action_entities"]
    return (
        (per_hour is None or _is_int_at_least(per_hour, 0))
        and (per_action is None or _is_int_at_least(per_action, 1))
        and _is_list_of(limits["windows"], _is_valid_window)
        and _is_list_of(limits["freezes"], _is_valid_freeze)
    )


def _is_valid_window(window: Any) -> bool:
    """Non-empty ISO weekdays 1..7, well-formed HH:MM bounds, start strictly before end."""
    if not isinstance(window, dict):
        return False
    days, start, end = window.get("days"), window.get("start"), window.get("end")
    return (
        isinstance(days, list)
        and len(days) > 0
        and all(_is_int(day) and 1 <= day <= 7 for day in days)
        and _parses(parse_clock, start)
        and _parses(parse_clock, end)
        and parse_clock(start) < parse_clock(end)
    )


def _is_valid_freeze(freeze: Any) -> bool:
    return (
        isinstance(freeze, dict)
        and _parses(parse_instant, freeze.get("start"))
        and _parses(parse_instant, freeze.get("end"))
    )


def parse_instant(text: str) -> int:
    """Parse an RFC 3339 timestamp into nanoseconds since the Unix epoch; ValueError if bad."""
    match = RFC3339.fullmatch(text)
    if match is None:
        raise ValueError(f"not an RFC 3339 timestamp: {text!r}")
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    fraction, zone = match.group(7) or "", match.group(8)
    moment = datetime(year, month, day, hour, minute, second, tzinfo=UTC)  # checks the date
    offset_seconds = 0
    if zone != "Z":
        offset_hours, offset_minutes = int(zone[1:3]), int(zone[4:6])
        if offset_hours > 23 or offset_minutes > 59:
            raise ValueError(f"bad UTC offset: {text!r}")
        sign = 1 if zone[0] == "+" else -1
        offset_seconds = sign * (offset_hours * 3600 + offset_minutes * 60)
    seconds = (moment - EPOCH) // timedelta(seconds=1) - offset_seconds
    return seconds * NS_PER_SECOND + int(fraction.ljust(9, "0")[:9])


def parse_clock(text: str) -> int:
    """Parse "HH:MM" (00:00 to 23:59) into nanoseconds after midnight; ValueError if bad."""
    match = CLOCK.fullmatch(text)
    if match is None:
        raise ValueError(f"not an HH:MM time: {text!r}")
    return (int(match.group(1)) * 60 + int(match.group(2))) * 60 * NS_PER_SECOND


def iso_weekday(instant: int) -> int:
    """ISO weekday (1 = Monday .. 7 = Sunday) of a UTC instant; 1970-01-01 was a Thursday."""
    return (instant // NS_PER_DAY + 3) % 7 + 1


# --------------------------------------------------------------------------------------------
# Case building
# --------------------------------------------------------------------------------------------

REMOVE = object()  # patch value meaning "delete this key"

# Hand-written expectations, as rendered by _summary().
INVALID = "HOLD 0 invalid_input"
KILLSWITCH = "HOLD 1 killswitch"
KILLSWITCH_UNREADABLE = "HOLD 1 killswitch_unreadable"
PAUSED = "HOLD 2 agent_paused"
HELD = "HOLD 3 security_hold"
SHADOW = "SHADOW 4 shadow"
NOT_ALLOWED = "NEEDS_APPROVAL 5 action_not_allowed"
LIMITED = "NEEDS_APPROVAL 6 limit_or_window"
SUPERVISED_AUTO = "NEEDS_APPROVAL 7 supervised_auto_tier"
APPROVAL_REQUIRED = "NEEDS_APPROVAL 8 approval_required"
MANUAL = "NO_ACTION 9 manual_tier"
RUN = "RUN 10 all_checks_passed"


def _window(days: list[int], start: str, end: str) -> Doc:
    return {"days": days, "start": start, "end": end}


def _freeze(start: str, end: str) -> Doc:
    return {"start": start, "end": end}


WEEKDAYS = [1, 2, 3, 4, 5]
TUESDAY_MORNING = _window([2], "09:00", "10:00")  # covers the baseline now
FREEZE_TODAY = _freeze("2026-10-20T00:00:00Z", "2026-10-21T00:00:00Z")  # covers it
FREEZE_YESTERDAY = _freeze("2026-10-19T00:00:00Z", "2026-10-20T00:00:00Z")  # ended before it

# Matrix dimensions. Each flag is realised by one of several equivalent variants, rotated by
# the sum of the case's coordinates so every variant meets every value of every other dimension.
KILL_SWITCHES = (("ks-off", False, False), ("ks-on", True, False), ("ks-on-unreadable", True, True))
FLAG_NAMES = ("paused", "held", "fshadow", "allowed", "limit", "approval")
PAUSE_VARIANTS: tuple[Patch, ...] = (
    {"agent_pauses": [{"agent": "planning"}]},
    {"agent_pauses": [{"agent": "planning", "product": "RITESYNC"}]},
    {"agent_pauses": [
        {"agent": "planning", "product": "RITESYNC", "environment": "LOCAL_STACK"},
    ]},
)
FORCED_SHADOW_VARIANTS: tuple[Patch, ...] = (
    {"forced_shadow": [{"agent": "planning"}]},
    {"forced_shadow": [{"agent": "planning", "environment": "LOCAL_STACK"}]},
)
NOT_ALLOWED_VARIANTS: tuple[Patch, ...] = (
    {"action.enabled": False},
    {"allow_list": []},
    {"allow_list": ["A02"]},
)
LIMIT_REACHED_VARIANTS: tuple[Patch, ...] = (
    {"limits.per_hour": 5, "counters.actions_last_hour": 5},
    {"limits.per_action_entities": 1, "action.entity_count": 2},
    {"limits.windows": [_window(WEEKDAYS, "18:00", "22:00")]},
    {"limits.freezes": [FREEZE_TODAY]},
)
LIMIT_CLEAR_VARIANTS: tuple[Patch, ...] = (
    {},
    {},
    {"limits.per_hour": 5, "counters.actions_last_hour": 4},
    {"limits.windows": [TUESDAY_MORNING]},
    {},
    {  # every limit present, none of them binding
        "limits.per_hour": 5,
        "counters.actions_last_hour": 4,
        "limits.per_action_entities": 1,
        "limits.windows": [TUESDAY_MORNING],
        "limits.freezes": [FREEZE_YESTERDAY],
    },
    {},
)


def base_input() -> Doc:
    """The valid baseline (Tuesday 2026-10-20); on its own it RUNs (autonomous, auto tier)."""
    return {
        "schema_version": 1,
        "now": "2026-10-20T09:14:03Z",
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "entity": "STG_O2C_ORDERS",
        "rule": "F01",
        "agent": "planning",
        "tier": "auto",
        "env_mode": "autonomous",
        "action": {"id": "A01", "enabled": True, "entity_count": 1},
        "approval": {"present": False},
        "killswitch": {"on": False, "unreadable": False},
        "agent_pauses": [],
        "forced_shadow": [],
        "holds": [],
        "allow_list": ["A01"],
        "limits": {"per_hour": None, "per_action_entities": None, "windows": [], "freezes": []},
        "counters": {"actions_last_hour": 0},
    }


def patched(patch: Patch) -> Doc:
    """The baseline with ``patch`` applied; a REMOVE value deletes the key instead."""
    doc = base_input()
    for path, value in patch.items():
        *parents, leaf = path.split(".")
        target = doc
        for key in parents:
            target = target[key]
        if value is REMOVE:
            del target[leaf]
        else:
            target[leaf] = copy.deepcopy(value)
    return doc


def _case(name: str, doc: Doc) -> Case:
    return {"name": name, "input": doc, "expected": decide(doc)}


def _summary(decision: Decision) -> str:
    """Render a decision as e.g. "SHADOW 4 shadow / NO_ACTION 9 manual_tier"."""
    text = f"{decision['outcome']} {decision['check']} {decision['reason']}"
    if "would_be" in decision:
        text += f" / {_summary(decision['would_be'])}"
    return text


def _require(condition: bool, name: str, detail: str) -> None:
    if not condition:
        raise RuntimeError(f"{name}: oracle disagrees with the case's expectation: {detail}")


def _checked(name: str, want: str, doc: Doc) -> Case:
    """A case whose oracle decision must render as the hand-written ``want``."""
    case = _case(name, doc)
    got = _summary(case["expected"])
    _require(got == want, name, f"got {got!r}, want {want!r}")
    return case


def _rotate(variants: tuple[Patch, ...], spin: int) -> Patch:
    return variants[spin % len(variants)]


def _matrix_checks(
    tier: str, env_mode: str, ks_on: bool, flags: list[int]
) -> tuple[int, int | None]:
    """The (check, would_be check) a matrix case must get, derived from its flags alone."""
    paused, held, fshadow, allowed, limit, approval = flags
    gate_rules = (
        (not allowed, 5),
        (limit == 1 and not approval, 6),
        (env_mode == "supervised" and tier == "auto" and not approval, 7),
        (tier == "approve" and not approval, 8),
        (tier in ("human", "investigate"), 9),
        (True, 10),
    )
    gate = next(check for hit, check in gate_rules if hit)
    for hit, check in ((ks_on, 1), (paused == 1, 2), (held == 1, 3)):
        if hit:
            return check, None
    if env_mode == "shadow" or fshadow:
        return 4, gate
    return gate, None


def matrix_cases() -> list[Case]:
    """Tier x env mode x kill switch x six binary flags: 4 * 3 * 3 * 2**6 = 2,304 cases."""
    cases: list[Case] = []
    combinations = itertools.product(
        enumerate(TIERS),
        enumerate(ENV_MODES),
        enumerate(KILL_SWITCHES),
        *[(0, 1)] * len(FLAG_NAMES),
    )
    for (t, tier), (e, env_mode), (k, (ks_label, ks_on, ks_unreadable)), *flags in combinations:
        paused, held, fshadow, allowed, limit, approval = flags
        spin = t + e + k + sum(flags)
        patch: Patch = {
            "tier": tier,
            "env_mode": env_mode,
            "killswitch.on": ks_on,
            "killswitch.unreadable": ks_unreadable,
            "approval.present": approval == 1,
        }
        if paused:
            patch |= _rotate(PAUSE_VARIANTS, spin)
        if held:
            patch["holds"] = [{"entity": "STG_O2C_ORDERS"}]
        if fshadow:
            patch |= _rotate(FORCED_SHADOW_VARIANTS, spin)
        if not allowed:
            patch |= _rotate(NOT_ALLOWED_VARIANTS, spin)
        patch |= _rotate(LIMIT_REACHED_VARIANTS if limit else LIMIT_CLEAR_VARIANTS, spin)

        labels = [f"{flag}-{value}" for flag, value in zip(FLAG_NAMES, flags, strict=True)]
        name = "/".join(["matrix", tier, env_mode, ks_label, *labels])
        case = _case(name, patched(patch))
        expected = case["expected"]
        got = (expected["check"], expected.get("would_be", {}).get("check"))
        want = _matrix_checks(tier, env_mode, ks_on, flags)
        _require(got == want, name, f"got checks {got}, flags imply {want}")
        cases.append(case)
    return cases


def edge_cases() -> list[Case]:
    """Targeted boundaries; the baseline alone RUNs, so each patch isolates one behaviour."""
    shadow_run, shadow_manual = f"{SHADOW} / {RUN}", f"{SHADOW} / {MANUAL}"
    specs: list[tuple[str, str, Patch]] = [
        # Scope matching for pauses (check 2), holds (check 3) and forced shadow (check 4).
        ("pause-other-agent", RUN, {"agent_pauses": [{"agent": "triage"}]}),
        ("pause-other-product", RUN,
         {"agent_pauses": [{"agent": "planning", "product": "OTHER_PRODUCT"}]}),
        ("pause-other-environment", RUN,
         {"agent_pauses": [{"agent": "planning", "environment": "PROD"}]}),
        ("pause-product-matches-environment-differs", RUN,
         {"agent_pauses": [
             {"agent": "planning", "product": "RITESYNC", "environment": "PROD"},
         ]}),
        ("pause-empty-string-product-is-not-a-wildcard", RUN,
         {"agent_pauses": [{"agent": "planning", "product": ""}]}),
        ("pause-null-product-and-environment", PAUSED,
         {"agent_pauses": [{"agent": "planning", "product": None, "environment": None}]}),
        ("pause-second-entry-matches", PAUSED,
         {"agent_pauses": [
             {"agent": "triage"}, {"agent": "planning", "environment": "LOCAL_STACK"},
         ]}),
        ("hold-other-entity", RUN, {"holds": [{"entity": "STG_O2C_INVOICES"}]}),
        ("hold-second-entry", HELD,
         {"holds": [{"entity": "STG_O2C_INVOICES"}, {"entity": "STG_O2C_ORDERS"}]}),
        ("fshadow-other-agent", RUN, {"forced_shadow": [{"agent": "triage"}]}),
        ("fshadow-other-environment", RUN,
         {"forced_shadow": [{"agent": "planning", "environment": "PROD"}]}),
        ("fshadow-null-product-and-environment", shadow_run,
         {"forced_shadow": [{"agent": "planning", "product": None, "environment": None}]}),
        ("fshadow-full-scope-supervised-approve", f"{SHADOW} / {APPROVAL_REQUIRED}",
         {"env_mode": "supervised", "tier": "approve", "forced_shadow": [
             {"agent": "planning", "product": "RITESYNC", "environment": "LOCAL_STACK"},
         ]}),
        # Windows: start inclusive, end exclusive, full time-of-day precision, ISO weekdays.
        ("window-start-inclusive", RUN,
         {"now": "2026-10-20T09:00:00Z", "limits.windows": [TUESDAY_MORNING]}),
        ("window-one-second-before-start", LIMITED,
         {"now": "2026-10-20T08:59:59Z", "limits.windows": [TUESDAY_MORNING]}),
        ("window-end-exclusive", LIMITED,
         {"now": "2026-10-20T10:00:00Z", "limits.windows": [TUESDAY_MORNING]}),
        ("window-last-second-inside", RUN,
         {"now": "2026-10-20T16:59:59Z", "limits.windows": [_window(WEEKDAYS, "09:00", "17:00")]}),
        ("window-fraction-before-end-inside", RUN,
         {"now": "2026-10-20T16:59:59.999Z",
          "limits.windows": [_window(WEEKDAYS, "09:00", "17:00")]}),
        ("window-end-minute-outside", LIMITED,
         {"now": "2026-10-20T17:00:00Z", "limits.windows": [_window(WEEKDAYS, "09:00", "17:00")]}),
        ("window-weekday-not-in-days", LIMITED,
         {"limits.windows": [_window([1, 3, 4, 5], "09:00", "10:00")]}),
        ("window-second-of-two-matches", RUN,
         {"limits.windows": [_window([2], "18:00", "22:00"), TUESDAY_MORNING]}),
        ("window-monday-is-day-1", RUN,
         {"now": "2026-10-19T09:14:03Z", "limits.windows": [_window([1], "09:00", "10:00")]}),
        ("window-sunday-is-day-7", RUN,
         {"now": "2026-10-25T09:14:03Z", "limits.windows": [_window([7], "09:00", "10:00")]}),
        ("window-sunday-outside-weekdays", LIMITED,
         {"now": "2026-10-25T09:14:03Z", "limits.windows": [_window(WEEKDAYS, "09:00", "10:00")]}),
        # Freezes: start inclusive, end exclusive, compared as instants.
        ("freeze-start-inclusive", LIMITED,
         {"limits.freezes": [_freeze("2026-10-20T09:14:03Z", "2026-10-20T10:00:00Z")]}),
        ("freeze-end-exclusive", RUN,
         {"limits.freezes": [_freeze("2026-10-20T08:00:00Z", "2026-10-20T09:14:03Z")]}),
        ("freeze-second-of-two-covers-now", LIMITED,
         {"limits.freezes": [FREEZE_YESTERDAY, FREEZE_TODAY]}),
        ("freeze-offset-timestamps-compared-as-instants", LIMITED,
         {"limits.freezes": [_freeze("2026-10-20T11:14:03+02:00", "2026-10-20T12:00:00+02:00")]}),
        # Counters.
        ("per-hour-zero-always-reached", LIMITED, {"limits.per_hour": 0}),
        ("per-hour-equal-reached", LIMITED,
         {"limits.per_hour": 3, "counters.actions_last_hour": 3}),
        ("per-hour-one-below", RUN, {"limits.per_hour": 3, "counters.actions_last_hour": 2}),
        ("per-action-entities-equal-not-reached", RUN,
         {"limits.per_action_entities": 3, "action.entity_count": 3}),
        ("per-action-entities-exceeded", LIMITED,
         {"limits.per_action_entities": 3, "action.entity_count": 4}),
        # Kill switch and precedence between the stopping checks.
        ("ks-on-supervised", KILLSWITCH, {"env_mode": "supervised", "killswitch.on": True}),
        ("ks-on-unreadable-autonomous", KILLSWITCH_UNREADABLE,
         {"killswitch.on": True, "killswitch.unreadable": True}),
        ("ks-unreadable-ignored-when-off", RUN, {"killswitch.unreadable": True}),
        ("ks-beats-shadow", KILLSWITCH, {"env_mode": "shadow", "killswitch.on": True}),
        ("paused-beats-held", PAUSED,
         {"agent_pauses": [{"agent": "planning"}], "holds": [{"entity": "STG_O2C_ORDERS"}]}),
        ("held-beats-shadow", HELD,
         {"env_mode": "shadow", "holds": [{"entity": "STG_O2C_ORDERS"}]}),
        ("limit-beats-supervised-auto", LIMITED, {"env_mode": "supervised", "limits.per_hour": 0}),
        # An approval releases checks 6, 7 and 8 but never check 5.
        ("limit-with-approval-runs", RUN, {"limits.per_hour": 0, "approval.present": True}),
        ("freeze-with-approval-runs", RUN,
         {"limits.freezes": [FREEZE_TODAY], "approval.present": True}),
        ("limit-and-supervised-with-approval-runs", RUN,
         {"env_mode": "supervised", "limits.per_hour": 0, "approval.present": True}),
        ("not-allowed-with-approval-still-not-allowed", NOT_ALLOWED,
         {"allow_list": [], "approval.present": True}),
        ("disabled-with-approval-still-not-allowed", NOT_ALLOWED,
         {"action.enabled": False, "approval.present": True}),
        ("approval-id-is-ignored-by-the-gate", RUN,
         {"tier": "approve", "approval.present": True, "approval.id": "a-123"}),
        ("shadow-with-approval-still-shadow", f"{SHADOW} / {RUN}",
         {"env_mode": "shadow", "approval.present": True}),
        ("killswitch-beats-approval", KILLSWITCH,
         {"env_mode": "supervised", "killswitch.on": True, "approval.present": True}),
        # Allow list, tiers and modes.
        ("allow-list-contains-action-among-others", RUN, {"allow_list": ["A02", "A01"]}),
        ("disabled-but-allow-listed", NOT_ALLOWED, {"action.enabled": False}),
        ("autonomous-auto-allowed", RUN, {}),
        ("autonomous-approve-with-approval", RUN, {"tier": "approve", "approval.present": True}),
        ("autonomous-approve-without-approval", APPROVAL_REQUIRED, {"tier": "approve"}),
        ("supervised-auto", SUPERVISED_AUTO, {"env_mode": "supervised"}),
        ("supervised-auto-with-approval-runs", RUN,
         {"env_mode": "supervised", "approval.present": True}),
        ("supervised-approve-with-approval", RUN,
         {"env_mode": "supervised", "tier": "approve", "approval.present": True}),
        ("human-allowed", MANUAL, {"tier": "human"}),
        ("investigate-allowed-supervised", MANUAL,
         {"tier": "investigate", "env_mode": "supervised"}),
        ("human-not-allowed", NOT_ALLOWED, {"tier": "human", "allow_list": []}),
        ("shadow-human-tier", shadow_manual, {"env_mode": "shadow", "tier": "human"}),
        ("shadow-limit-reached", f"{SHADOW} / {LIMITED}",
         {"env_mode": "shadow", "limits.per_hour": 0}),
        ("unknown-keys-ignored", RUN,
         {"comment": "not part of the schema", "action.note": "ignored", "limits.extra": 1}),
    ]
    return [_checked(f"edge/{slug}", want, patched(patch)) for slug, want, patch in specs]


def malformed_cases() -> list[Case]:
    """Invalid inputs; every one must HOLD at check 0 (the baseline alone would RUN)."""
    specs: list[tuple[str, Patch]] = [(f"missing-{key}", {key: REMOVE}) for key in TOP_LEVEL_KEYS]
    specs += [
        ("schema-version-2", {"schema_version": 2}),
        ("schema-version-true", {"schema_version": True}),
        ("schema-version-string", {"schema_version": "1"}),
        ("now-yesterday", {"now": "yesterday"}),
        ("now-impossible-date", {"now": "2026-02-30T09:14:03Z"}),
        ("product-empty", {"product": ""}),
        ("agent-null", {"agent": None}),
        ("tier-manual", {"tier": "manual"}),
        ("env-mode-live", {"env_mode": "live"}),
        ("action-missing-id", {"action.id": REMOVE}),
        ("action-enabled-integer", {"action.enabled": 1}),
        ("action-entity-count-zero", {"action.entity_count": 0}),
        ("action-entity-count-fraction", {"action.entity_count": 1.5}),
        ("approval-missing-present", {"approval.present": REMOVE}),
        ("killswitch-on-string", {"killswitch.on": "false"}),
        ("killswitch-missing-unreadable", {"killswitch.unreadable": REMOVE}),
        ("agent-pauses-not-array", {"agent_pauses": {"agent": "planning"}}),
        ("pause-entry-without-agent", {"agent_pauses": [{"product": "RITESYNC"}]}),
        ("pause-entry-product-number", {"agent_pauses": [{"agent": "planning", "product": 5}]}),
        ("forced-shadow-entry-empty-agent", {"forced_shadow": [{"agent": ""}]}),
        ("holds-entry-entity-number", {"holds": [{"entity": 5}]}),
        ("allow-list-contains-number", {"allow_list": ["A01", 1]}),
        ("limits-per-hour-negative", {"limits.per_hour": -1}),
        ("limits-per-hour-boolean", {"limits.per_hour": True}),
        ("limits-per-action-entities-zero", {"limits.per_action_entities": 0}),
        ("limits-missing-windows", {"limits.windows": REMOVE}),
        ("window-days-empty", {"limits.windows": [_window([], "09:00", "10:00")]}),
        ("window-day-8", {"limits.windows": [_window([2, 8], "09:00", "10:00")]}),
        ("window-day-0", {"limits.windows": [_window([0, 2], "09:00", "10:00")]}),
        ("window-start-single-digit-hour", {"limits.windows": [_window([2], "9:00", "10:00")]}),
        ("window-end-hour-25", {"limits.windows": [_window([2], "09:00", "25:00")]}),
        ("window-start-equals-end", {"limits.windows": [_window([2], "10:00", "10:00")]}),
        ("window-start-after-end", {"limits.windows": [_window([2], "18:00", "09:00")]}),
        ("freeze-start-not-a-time",
         {"limits.freezes": [_freeze("not-a-time", "2026-10-21T00:00:00Z")]}),
        ("counters-actions-last-hour-negative", {"counters.actions_last_hour": -1}),
    ]
    return [_checked(f"malformed/{slug}", INVALID, patched(patch)) for slug, patch in specs]


def build_cases() -> list[Case]:
    cases = [*matrix_cases(), *edge_cases(), *malformed_cases()]
    names = [case["name"] for case in cases]
    if len(set(names)) != len(names):
        raise RuntimeError("case names are not unique")
    return cases


def main() -> None:
    cases = build_cases()
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    # One compact case per line keeps the file small and its diffs readable case by case.
    lines = [json.dumps(case, sort_keys=True, separators=(",", ":")) for case in cases]
    text = '{"cases": [\n' + ",\n".join(lines) + "\n]}\n"
    OUTPUT.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {len(cases)} cases to {OUTPUT}")  # noqa: T201


if __name__ == "__main__":
    main()
