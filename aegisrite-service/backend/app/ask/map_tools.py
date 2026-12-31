"""The tools Ask Aegis uses to help an Admin set up an environment's System Map (story C-11).

Read-only, like the operating tools (app.ask.tools): the box types and their settings, the map
as it stands (the Admin's draft, else the saved map), what stops the draft from being saved, and
the log names Aegis read that no box lists. A secret setting is only ever said to be set or not;
its value never leaves the encrypted store. Each answer is text the next step reads as quoted
data.
"""

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations import maps
from app.integrations.document import empty_document, readiness
from app.integrations.types import AEGIS, NEEDS, TYPES, FieldSpec, missing, shown
from app.models.product import Environment
from app.repositories.product_repo import ProductRepository
from app.services.health_reads import component_services

MAP_TOOLS: dict[str, str] = {
    "map_types": "the kinds of box a map can hold and what each is for; or, with type, that "
    "kind's settings; type (optional)",
    "current_map": "the environment's map as it stands (the draft, else the saved map): its "
    "boxes, their settings, connections and what Aegis still needs; no arguments",
    "save_blockers": "what stops the draft from being saved, and what saving would change; no "
    "arguments",
    "unplaced_log_names": "log names Aegis read here in the last day that no box lists; no "
    "arguments",
}
MAX_RESULT_CHARS = 6000


async def working_map(
    session: AsyncSession, environment: Environment
) -> tuple[dict[str, Any], str]:
    """The map an Admin would change: the draft if there is one, else the saved map, else the
    empty one; and which it is, in words."""
    draft = await maps.draft_of(session, environment.id)
    if draft is not None:
        return draft.body, f"the Admin's draft (revision {draft.revision})"
    saved = await maps.latest(session, environment.id)
    if saved is not None:
        return saved.body, f"the saved map, version {saved.number} (no draft yet)"
    return empty_document(), "an empty map: only Aegis on it, nothing saved yet"


def _field(spec: FieldSpec) -> str:
    about: list[str] = [spec.kind]
    if spec.required:
        about.append("required")
    if spec.options:
        about.append(f"one of: {', '.join(spec.options)}")
    if spec.default is not None:
        about.append(f"default {spec.default}")
    if spec.when:
        about.append(f"only when {spec.when[0]} is {spec.when[1]}")
    if spec.placeholder:
        about.append(f"e.g. {spec.placeholder}")
    if spec.kind == "secret":
        about.append("a secret: the Admin types it in the editor, never you")
    return f"- {spec.key}: {spec.label} ({'; '.join(about)})"


def describe_types(kind: str = "") -> str:
    if kind:
        found = TYPES.get(kind)
        if found is None or found.key == AEGIS:
            return (
                f"No box type {kind!r}; the types are {', '.join(k for k in TYPES if k != AEGIS)}."
            )
        notes = [
            "one per map" if found.singleton else "",
            "has Test connection" if found.testable else "",
        ]
        head = f"{found.key}: {found.name}. {found.description}."
        extra = "; ".join(n for n in notes if n)
        lines = [head + (f" ({extra})" if extra else ""), "Settings:"]
        lines += [_field(spec) for spec in found.fields] or ["- none"]
        return "\n".join(lines)
    lines = [
        f"- {t.key}: {t.name} ({t.group or 'Aegis'}) - {t.description}"
        + (f"; gives {t.need}" if t.need else "")
        for t in TYPES.values()
        if t.key != AEGIS
    ]
    lines.append("What Aegis needs on every map:")
    lines += [f"- {need}: {label} (without it: {without})" for need, label, without in NEEDS]
    return "\n".join(lines)


def describe_map(
    body: dict[str, Any], where: str, secrets: Mapping[str, Mapping[str, maps.SecretInfo]]
) -> str:
    names = {c["id"]: c["name"] for c in body["components"]}
    lines = [f"This is {where}.", "Boxes:"]
    for c in body["components"]:
        component_type = TYPES[c["type"]]
        values = c.get("values", {})
        shown_values = [
            f"{spec.key}={values[spec.key]!r}"
            for spec in component_type.fields
            if spec.kind != "secret" and spec.key in values and values[spec.key] not in ("", [])
        ]
        is_set = {key for key, info in secrets.get(c["id"], {}).items() if info.set}
        secret_state = [
            f"{spec.key} {'set' if spec.key in is_set else 'not set'}"
            for spec in component_type.secret_fields()
            if shown(spec, values)
        ]
        lacking = missing(component_type, values, is_set)
        line = f"- {c['id']} {component_type.name} “{c['name']}”"
        line += f": {', '.join(shown_values)}" if shown_values else ""
        line += f"; secrets: {', '.join(secret_state)}" if secret_state else ""
        line += f"; still missing: {', '.join(lacking)}" if lacking else ""
        lines.append(line)
    lines.append("Connections:")
    lines += [
        f"- {names.get(link['a'], link['a'])} and {names.get(link['b'], link['b'])}: "
        f"{link['label']}"
        for link in body["links"]
    ] or ["- none"]
    lines.append("What Aegis needs:")
    lines += [
        f"- {r['label']}: "
        + (f"given by {', '.join(r['given_by'])}" if r["given_by"] else f"missing ({r['without']})")
        for r in readiness(body)
    ]
    return "\n".join(lines)


class MapSetupTools:
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self.session_factory = session_factory

    async def run(
        self, name: str, arguments: dict[str, Any], product: str, environment: str
    ) -> str:
        """The tool's answer as text; an unknown tool says so instead of failing."""
        if name == "map_types":
            return describe_types(str(arguments.get("type") or "")[:32])[:MAX_RESULT_CHARS]
        async with self.session_factory() as session:
            env = await ProductRepository(session).get_environment(product, environment)
            if env is None:
                return f"No environment {environment} for {product}."
            if name == "current_map":
                body, where = await working_map(session, env)
                draft = await maps.draft_of(session, env.id)
                secrets = await maps.secret_infos(session, env.id, draft=draft is not None)
                text = describe_map(body, where, secrets)
            elif name == "save_blockers":
                text = await self._blockers(session, env)
            elif name == "unplaced_log_names":
                text = await self._unplaced(session, env, product)
            else:
                text = f"There is no tool {name!r}; the tools are {', '.join(MAP_TOOLS)}."
        return text[:MAX_RESULT_CHARS]

    async def _blockers(self, session: AsyncSession, env: Environment) -> str:
        draft = await maps.draft_of(session, env.id)
        if draft is None:
            return (
                "There is no draft yet. Editing the map starts one (applying a proposal starts "
                "one too); only a draft is saved."
            )
        checked = await maps.check_draft(session, env, draft)
        lines = ["What stops saving:"]
        lines += [f"- {b}" for b in checked["blockers"]] or ["- nothing: it can be saved"]
        lines.append("What saving would change:")
        lines += [f"- {c}" for c in checked["changes"]] or ["- nothing yet"]
        if checked["stale"]:
            lines.append("Someone saved the map since this draft began; saving would replace it.")
        return "\n".join(lines)

    async def _unplaced(self, session: AsyncSession, env: Environment, product: str) -> str:
        body, _ = await working_map(session, env)
        on_map = {
            name
            for c in body["components"]
            for name in (c.get("values", {}).get("components") or [])
        }
        seen = await component_services(session, product, env.key, datetime.now(UTC))
        unplaced = sorted({s.name for s in seen} - on_map)
        if not seen:
            return "Aegis read no log lines here in the last day (no Loki saved on the map yet?)."
        if not unplaced:
            return "Every log name Aegis read here in the last day is on a box."
        return "Log names read in the last day that no box lists:\n" + "\n".join(
            f"- {name}" for name in unplaced
        )
