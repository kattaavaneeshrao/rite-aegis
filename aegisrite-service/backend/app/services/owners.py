"""Who owns each part of an application: the owner set on its box on the environment's saved
System Map (story M-08; it replaces the pack's owners.yaml).

An incident no known fault explains, with no action recommended, goes to the owner of the box
it belongs to: the box whose log names include the incident's component, the box whose probe
raised it (`map/<id>`), or the box whose rules include its rule. A box with no owner, or an
incident on no box, goes to the environment's default owner, set on the Aegis box. With
neither, nobody is routed to, and the solution says where to set one.

Read from the saved map at every routing, so a saved change applies at once.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.boxes import box_of
from app.integrations.maps import latest
from app.integrations.types import AEGIS


@dataclass(frozen=True)
class Owner:
    name: str
    # An email address or a group: where people reach the owner.
    contact: str


@dataclass(frozen=True)
class Found:
    owner: Owner | None
    # The box the incident belongs to, if any.
    box: str | None


def _owner(values: Mapping[str, Any], name: str, contact: str) -> Owner | None:
    who, where = str(values.get(name) or "").strip(), str(values.get(contact) or "").strip()
    return Owner(who, where) if who and where else None


def owner_on_map(body: Mapping[str, Any], *, component: str | None, rule: str | None) -> Found:
    box = box_of(body, component=component, rule=rule)
    if box is not None:
        own = _owner(box.get("values", {}), "owner", "owner_contact")
        if own is not None:
            return Found(own, str(box["name"]))
    aegis = next((c for c in body.get("components", []) if c["type"] == AEGIS), None)
    default = (
        _owner(aegis.get("values", {}), "default_owner", "default_owner_contact") if aegis else None
    )
    return Found(default, str(box["name"]) if box else None)


async def find_owner(
    session: AsyncSession,
    environment_id: uuid.UUID,
    *,
    component: str | None,
    rule: str | None,
) -> Found:
    version = await latest(session, environment_id)
    if version is None:
        return Found(None, None)
    return owner_on_map(version.body, component=component, rule=rule)
