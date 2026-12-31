"""What lets Ask Aegis act as an assistant to whoever asks (the user's call, 21 Oct): the guide to
using Aegis, the selected application's setup and what is missing from it, its catalog, and who is
asking with what their roles let them do. All read-only, from Aegis's own records.
"""

import re
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import MODEL_AGENTS
from app.core.agent_keys import PLANNING
from app.integrations import maps
from app.integrations.types import AEGIS, TYPES
from app.models.agent import Agent, AgentControl
from app.models.catalog import Action, Rule
from app.models.product import Environment, Product
from app.repositories.agent_repo import is_planned
from app.services.log_settings import read_freshness, read_mappings
from app.services.platform_rules import STORM, UNCLASSIFIED

GUIDE = Path(__file__).with_name("guide.md")
MOST_SECTIONS = 3

# What each role may do in the console (BRD 2.3; app.schemas.auth).
ROLE_CAN: dict[str, str] = {
    "Admin": "set up everything (applications, environments, System Maps, the Catalog, AI models "
    "and agents, Detect modes, allowed actions, modes, plain-http hosts, retention, people), "
    "turn the kill switch off and resume paused agents, and everything the other roles do",
    "Operator": "work incidents, approve or reject fixes, pause agents, turn the kill switch on, "
    "and ask for a shift report",
    "OnCall": "work incidents, approve or reject fixes, pause agents and turn the kill switch on",
    "SecOps": "decide on Security findings, work incidents, approve or reject fixes, pause "
    "agents and turn the kill switch on",
    "CodeOwner": "work incidents and approve or reject fixes",
}


def asker(name: str | None, email: str, roles: list[str]) -> str:
    """Who is asking and what their roles let them do, for the prompt."""
    who = name or email
    can = "; ".join(f"as {r}: {ROLE_CAN[r]}" for r in roles if r in ROLE_CAN)
    admin_only = (
        ""
        if "Admin" in roles
        else " Setting things up (the map, the Catalog, models, modes, allowed actions, people) "
        "is an Admin's: for that, they ask an Admin."
    )
    signed_in = ", ".join(roles) or "no role"
    return f"{who}, signed in as {signed_in}. They can {can or 'only read'}.{admin_only}"


@lru_cache(maxsize=1)
def _sections() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for block in GUIDE.read_text(encoding="utf-8").split("\n## "):
        title, _, body = block.lstrip("# ").partition("\n")
        found.append((title.strip(), body.strip()))
    return found


def guide(topic: str) -> str:
    """The guide's sections that best match the topic; its contents with none."""
    sections = _sections()
    words = {w for w in re.findall(r"[a-z0-9]+", topic.lower()) if len(w) > 2}
    if not words:
        return "The guide's sections: " + "; ".join(t for t, _ in sections)
    scored = sorted(
        (
            (sum(text.lower().count(w) + 3 * title.lower().count(w) for w in words), title, text)
            for title, text in sections
        ),
        reverse=True,
    )
    best = [(title, text) for score, title, text in scored[:MOST_SECTIONS] if score > 0]
    if not best:
        return "Nothing in the guide matches that. Its sections: " + "; ".join(
            t for t, _ in sections
        )
    return "\n\n".join(f"## {title}\n{text}" for title, text in best)


async def _product(session: AsyncSession, product: str) -> Product | None:
    found: Product | None = await session.scalar(select(Product).where(Product.key == product))
    return found


async def setup(session: AsyncSession, product: str, environment: str) -> str:
    """How far the application is set up, and what is missing, with who sets it and where."""
    found = await _product(session, product)
    if found is None:
        return (
            f"{product} isn't registered. An Admin registers it under Applications & Environments."
        )
    lines: list[str] = [f"Application {found.key} ({found.name})."]
    missing: list[str] = []
    envs = list(
        (
            await session.execute(
                select(Environment)
                .where(Environment.product_id == found.id)
                .order_by(Environment.display_order)
            )
        ).scalars()
    )
    if not envs:
        missing.append("No environments: an Admin adds one under Applications & Environments.")
    for env in envs:
        version = await maps.latest(session, env.id)
        components = list(version.body["components"]) if version else []
        needs = {TYPES[str(c["type"])].need for c in components if str(c["type"]) in TYPES}
        aegis = next((c for c in components if c["type"] == AEGIS), None)
        owner = str(((aegis or {}).get("values") or {}).get("default_owner") or "")
        here = " (the one selected)" if env.key == environment else ""
        lines.append(
            f"- {env.key}{here}: mode {env.mode}, Detection {env.detection_mode}; "
            + (f"map v{version.number}" if version else "no saved map")
            + f"; logs {'yes' if 'log' in needs else 'no'}; action endpoint "
            + f"{'yes' if 'actions' in needs else 'no'}; default owner {owner or 'none'}"
        )
        if "log" not in needs:
            missing.append(
                f"{env.key} has no Loki on a saved map, so nothing is detected there: an Admin "
                "adds one in its System Map, tests it and saves."
            )
        if "actions" not in needs:
            missing.append(
                f"{env.key} has no Action endpoint, so approved fixes are recorded but not "
                "called: an Admin adds one in its System Map."
            )
        if not owner:
            missing.append(
                f"{env.key} has no default owner, so incidents no box covers go to nobody: an "
                "Admin sets one on the map's Aegis box."
            )
    mappings, unmapped = await read_mappings(session, [found.key])
    if found.key not in mappings:
        missing.append(
            f"No log mapping ({unmapped.get(found.key, 'not set')}), so its logs aren't read: an "
            "Admin sets it under Catalog, Log mapping, or imports the pack file."
        )
    freshness = (await read_freshness(session, [found.key]))[found.key]
    rules = list((await session.execute(select(Rule).where(Rule.product_id == found.id))).scalars())
    own = [r for r in rules if r.code not in (UNCLASSIFIED, STORM)]
    actions = list(
        (await session.execute(select(Action).where(Action.product_id == found.id))).scalars()
    )
    allowed = await session.scalar(
        select(AgentControl.allow_list)
        .join(Agent, Agent.id == AgentControl.agent_id)
        .where(
            Agent.key == PLANNING,
            AgentControl.product_id == found.id,
            AgentControl.environment_id.is_(None),
        )
    )
    allowed = list(allowed or [])
    lines.append(
        f"Catalog: {len(own)} rules of its own, {len(actions)} actions, "
        f"{len(freshness.tables)} scheduled tables; allowed to run: "
        f"{', '.join(allowed) if allowed else 'none'}."
    )
    if not own:
        missing.append(
            "No rules of its own, so only unknown errors and anomalies are caught (U01, U02): an "
            "Admin imports its pack file or adds rules under Catalog."
        )
    if actions and not allowed:
        missing.append(
            "No action is allowed to run, so fixes are recommended but never proposed: an Admin "
            "ticks them under Governance."
        )
    agents = list((await session.execute(select(Agent).order_by(Agent.name))).scalars())
    states = []
    for agent in agents:
        if is_planned(agent):
            continue
        needs_model = agent.key in MODEL_AGENTS
        model = "a model" if agent.ai_model_id else "no model"
        states.append(f"{agent.name}: {model if needs_model else 'no model needed'}")
        if needs_model and agent.ai_model_id is None:
            missing.append(
                f"The {agent.name} has no AI model, so only its fallback decides: an Admin "
                "chooses one under Agents & AI Models."
            )
    lines.append("Agents: " + "; ".join(states) + ".")
    lines.append(
        "Missing: " + (" ".join(f"({n}) {m}" for n, m in enumerate(missing, 1)) or "nothing.")
    )
    return "\n".join(lines)


def _fix(rule: Rule) -> str:
    if rule.action_plan:
        return " then ".join(str(step.get("code")) for step in rule.action_plan)
    return rule.action_code or "none"


async def catalog(session: AsyncSession, product: str, code: str) -> str:
    """The application's rules and actions; one in full by its code."""
    found = await _product(session, product)
    if found is None:
        return f"{product} isn't registered."
    rules = list(
        (
            await session.execute(
                select(Rule).where(Rule.product_id == found.id).order_by(Rule.code)
            )
        ).scalars()
    )
    actions = list(
        (
            await session.execute(
                select(Action).where(Action.product_id == found.id).order_by(Action.code)
            )
        ).scalars()
    )
    code = code.strip().upper()
    if code:
        rule = next((r for r in rules if r.code == code), None)
        if rule is not None:
            fix = _fix(rule)
            return (
                f"Rule {rule.code}: {rule.name}. Component: {rule.component}. Handling: "
                f"{rule.default_tier}; priority {rule.default_priority}; "
                f"{'enabled' if rule.enabled else 'disabled'}. Looks like: {rule.signature}. "
                f"Fix: {fix}."
            )
        action = next((a for a in actions if a.code == code), None)
        if action is not None:
            return (
                f"Action {action.code}: {action.name}. {action.description} Call: "
                f"{action.preview or action.endpoint_path}. Precondition: {action.precondition}. "
                f"Verified by: {action.verification}. Rollback: {action.rollback}. "
                f"{'Enabled' if action.enabled else 'Disabled'}."
            )
        return f"No rule or action {code} in {found.key}'s catalog."
    if not rules and not actions:
        return f"{found.key}'s catalog is empty: an Admin imports its pack file or adds rules."
    rule_lines = [
        f"- {r.code} {r.name} ({r.default_tier}, {r.default_priority}"
        + (", disabled" if not r.enabled else "")
        + f"): fix {_fix(r)}"
        for r in rules
    ]
    action_lines = [
        f"- {a.code} {a.name}: {a.preview or a.endpoint_path}"
        + ("" if a.enabled else " (disabled)")
        for a in actions
    ]
    return "Rules:\n" + "\n".join(rule_lines) + "\nActions:\n" + "\n".join(action_lines)
