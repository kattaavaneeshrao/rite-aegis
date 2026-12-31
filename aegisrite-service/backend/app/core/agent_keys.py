"""The agents' keys, and how the keys they had before the v2 rename read now.

Aegis v2 renamed four agents: detection to detect, solution to diagnose, remediation to planning
and ai to assistant (oversight and coding kept theirs; verify is new). Audit joined in B1b and took
over the hourly ledger check; no stored row names that check's agent, so it needs no legacy
mapping. The migration re-keys the
registry, the controls, the flags and the run history. Two places still hold the old keys and must
not be rewritten: the audit ledger's blocks (immutable) and the `agent_key` of decisions recorded
before the rename. Whatever reads or filters history through those goes through this module, so an
old row shows under its new name and a filter by the new name finds the old rows.
"""

from collections.abc import Iterable

DETECT = "detect"
DIAGNOSE = "diagnose"
PLANNING = "planning"
VERIFY = "verify"
OVERSIGHT = "oversight"
AUDIT = "audit"
ASSISTANT = "assistant"
CODING = "coding"
# The stage agents of the SDLC Service (the code-fix path). They run in that service, not in
# Aegis's worker: Aegis only keeps their cards and the model an Admin links to each.
SDLC_PLANNER = "sdlc_planner"
SDLC_PRE_QA = "sdlc_pre_qa"
SDLC_POST_QA = "sdlc_post_qa"
SDLC_CODER = "sdlc_coder"
SDLC_REVIEWER = "sdlc_reviewer"

# Every agent key in the registry, in the order the console lists them.
AGENT_KEYS = (
    DETECT,
    DIAGNOSE,
    PLANNING,
    VERIFY,
    OVERSIGHT,
    AUDIT,
    ASSISTANT,
    CODING,
    SDLC_PLANNER,
    SDLC_PRE_QA,
    SDLC_CODER,
    SDLC_REVIEWER,
    SDLC_POST_QA,
)
SDLC_AGENTS = (SDLC_PLANNER, SDLC_PRE_QA, SDLC_CODER, SDLC_REVIEWER, SDLC_POST_QA)
# Only models marked fit for coding can be linked to these (the Reviewer is not one of them).
SDLC_CODING_AGENTS = (SDLC_PLANNER, SDLC_PRE_QA, SDLC_CODER, SDLC_POST_QA)

# The key an agent had before the rename -> its key now. The one mapping table in code.
LEGACY_KEYS: dict[str, str] = {
    "detection": DETECT,
    "solution": DIAGNOSE,
    "remediation": PLANNING,
    "ai": ASSISTANT,
}


def canonical_agent_key(key: str) -> str:
    """The current key for `key`: a legacy key maps to its new one; any other key is unchanged."""
    return LEGACY_KEYS.get(key, key)


def stored_agent_keys(key: str) -> tuple[str, ...]:
    """Every spelling that rows may hold for the agent `key` (current first, then its legacy
    keys), for filtering history such as `action_decisions.agent_key`."""
    current = canonical_agent_key(key)
    legacy = sorted(old for old, new in LEGACY_KEYS.items() if new == current)
    return (current, *legacy)


def canonical_agent_keys(keys: Iterable[str]) -> list[str]:
    """`keys` mapped to their current keys, duplicates dropped, order kept."""
    return list(dict.fromkeys(canonical_agent_key(k) for k in keys))
