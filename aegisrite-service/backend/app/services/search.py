"""Global search (the console's Ctrl+K bar): incidents, pull requests, applications and
environments, people and System Map components, ranked, at most `MAX_RESULTS`.

Only what the person may see is searched: incidents, applications, maps and pull requests are
open to everyone signed in; people only to Admins (as the People page is). Matching is
case-insensitive substring (ILIKE), scored by where and how well it matched: an exact reference
or name beats a prefix, which beats a match inside a longer text; error text ranks lowest.
"""

import re
from typing import Any

from sqlalchemy import String as SaString
from sqlalchemy import and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.incident import Incident
from app.models.person import Person
from app.models.product import Environment, Product
from app.models.sdlc import SdlcWorkItem
from app.models.system_map import MapVersion
from app.schemas.auth import CurrentUser
from app.schemas.search import SearchHit

MAX_RESULTS = 20
# Rows read per kind before ranking; enough that the best 20 overall are among them.
_PER_KIND = 40
_PR_NUMBER = re.compile(r"^(?:pr|pull request|mr)?\s*#?\s*(\d{1,7})$", re.IGNORECASE)


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    return f"%{escaped}%"


def match_score(term: str, text: str | None, *, exact: int, prefix: int, inside: int) -> int:
    """How well `text` matches `term`: 0 for none."""
    if not text:
        return 0
    t, s = term.casefold(), text.casefold()
    if s == t:
        return exact
    if s.startswith(t):
        return prefix
    if t in s:
        return inside
    return 0


def _best(term: str, fields: list[tuple[str | None, int]]) -> int:
    """The best score over `fields`, each (text, score when exact)."""
    return max(
        (match_score(term, text, exact=w, prefix=w - 15, inside=w - 40) for text, w in fields),
        default=0,
    )


async def _incidents(session: AsyncSession, term: str) -> list[SearchHit]:
    pattern = _like(term)
    rows = (
        await session.execute(
            select(Incident)
            .where(
                or_(
                    Incident.incident_key.ilike(pattern),
                    Incident.title.ilike(pattern),
                    Incident.summary.ilike(pattern),
                    Incident.entity.ilike(pattern),
                    Incident.reasoning.ilike(pattern),
                    cast(Incident.diagnostic_pack, SaString).ilike(pattern),
                )
            )
            .order_by(Incident.last_seen_at.desc())
            .limit(_PER_KIND)
        )
    ).scalars()
    hits: list[SearchHit] = []
    for i in rows:
        score = _best(
            term,
            [
                (i.incident_key, 100),
                (i.title, 85),
                (i.summary, 70),
                (i.entity, 70),
                (i.reasoning, 45),
            ],
        )
        if score == 0:  # only the error text (the diagnostic pack) matched
            score = 25
        hits.append(
            SearchHit(
                kind="incident",
                id=str(i.id),
                title=f"{i.incident_key}  {i.title}",
                subtitle=f"{i.product} {i.environment} - {i.priority} - {i.status}",
                product=i.product,
                environment=i.environment,
                score=score,
            )
        )
    return hits


async def _pull_requests(session: AsyncSession, term: str) -> list[SearchHit]:
    number = _PR_NUMBER.match(term.strip())
    if number:
        clause: Any = SdlcWorkItem.mr_url.op("~")(
            rf"/(pull|pulls|merge_requests)/{number.group(1)}($|[/?#])"
        )
    else:
        pattern = _like(term)
        clause = or_(SdlcWorkItem.mr_url.ilike(pattern), SdlcWorkItem.work_item_id.ilike(pattern))
    rows = (
        await session.execute(
            select(SdlcWorkItem, Incident.incident_key)
            .join(Incident, Incident.id == SdlcWorkItem.incident_id)
            .where(SdlcWorkItem.mr_url.is_not(None), clause)
            .order_by(SdlcWorkItem.created_at.desc())
            .limit(_PER_KIND)
        )
    ).all()
    hits = []
    for item, key in rows:
        url = item.mr_url or ""
        score = 95 if number else _best(term, [(url, 90), (item.work_item_id, 90)])
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        label = f"PR #{tail}" if tail.isdigit() else "Pull request"
        hits.append(
            SearchHit(
                kind="pull_request",
                id=url,
                title=f"{label}  {item.repository}",
                subtitle=f"{key} - {item.status}",
                incident_id=str(item.incident_id),
                score=score,
            )
        )
    return hits


def _tokens(term: str) -> list[str]:
    return [t for t in re.split(r"[\s/>]+", term) if t]


async def _applications(session: AsyncSession, term: str) -> list[SearchHit]:
    pattern = _like(term)
    products = (
        await session.execute(
            select(Product)
            .where(or_(Product.key.ilike(pattern), Product.name.ilike(pattern)))
            .order_by(Product.key)
            .limit(_PER_KIND)
        )
    ).scalars()
    hits = [
        SearchHit(
            kind="application",
            id=p.key,
            title=p.name,
            subtitle=p.key,
            product=p.key,
            score=_best(term, [(p.key, 90), (p.name, 90)]),
        )
        for p in products
    ]
    tokens = _tokens(term)
    if tokens:
        rows = (
            await session.execute(
                select(Environment, Product)
                .join(Product, Product.id == Environment.product_id)
                .where(
                    and_(
                        *(
                            or_(
                                Environment.key.ilike(_like(t)),
                                Product.key.ilike(_like(t)),
                                Product.name.ilike(_like(t)),
                            )
                            for t in tokens
                        )
                    )
                )
                .order_by(Product.key, Environment.display_order)
                .limit(_PER_KIND)
            )
        ).all()
        for env, product in rows:
            score = _best(term, [(env.key, 88), (f"{product.key} {env.key}", 88)])
            if score == 0:
                score = 60  # every word matched, across the application and environment
            hits.append(
                SearchHit(
                    kind="environment",
                    id=f"{product.key}/{env.key}",
                    title=f"{product.name} - {env.key}",
                    subtitle=f"{product.key} environment",
                    product=product.key,
                    environment=env.key,
                    score=score,
                )
            )
    return hits


async def _people(session: AsyncSession, term: str) -> list[SearchHit]:
    pattern = _like(term)
    rows = (
        await session.execute(
            select(Person)
            .where(or_(Person.name.ilike(pattern), Person.email.ilike(pattern)))
            .order_by(Person.name)
            .limit(_PER_KIND)
        )
    ).scalars()
    return [
        SearchHit(
            kind="person",
            id=p.email,
            title=p.name,
            subtitle=f"{p.email} - {', '.join(p.roles)}" + ("" if p.active else " - off"),
            score=_best(term, [(p.name, 80), (p.email, 80)]),
        )
        for p in rows
    ]


async def _components(session: AsyncSession, term: str) -> list[SearchHit]:
    latest = (
        select(MapVersion.environment_id, func.max(MapVersion.number).label("number"))
        .group_by(MapVersion.environment_id)
        .subquery()
    )
    rows = (
        await session.execute(
            select(MapVersion.body, Environment.key, Product.key)
            .join(
                latest,
                and_(
                    MapVersion.environment_id == latest.c.environment_id,
                    MapVersion.number == latest.c.number,
                ),
            )
            .join(Environment, Environment.id == MapVersion.environment_id)
            .join(Product, Product.id == Environment.product_id)
        )
    ).all()
    hits: list[SearchHit] = []
    for body, env_key, product_key in rows:
        components: list[dict[str, Any]] = body.get("components", []) if body else []
        for c in components:
            name = str(c.get("name", ""))
            cid = str(c.get("id", ""))
            kind = str(c.get("type", ""))
            score = _best(term, [(name, 75), (cid, 70), (kind, 50)])
            if score:
                hits.append(
                    SearchHit(
                        kind="component",
                        id=cid,
                        title=name or cid,
                        subtitle=f"{kind} - {product_key} {env_key} map",
                        product=product_key,
                        environment=env_key,
                        component_id=cid,
                        score=score,
                    )
                )
    return hits


_KIND_ORDER = {
    "incident": 0,
    "pull_request": 1,
    "application": 2,
    "environment": 3,
    "component": 4,
    "person": 5,
}


async def search(
    session: AsyncSession, user: CurrentUser, query: str, limit: int = MAX_RESULTS
) -> list[SearchHit]:
    """The best hits for `query` the person may see, best first."""
    term = query.strip()
    if not term:
        return []
    limit = max(1, min(limit, MAX_RESULTS))
    hits = [
        *await _incidents(session, term),
        *await _pull_requests(session, term),
        *await _applications(session, term),
        *await _components(session, term),
    ]
    if user.has_role("Admin"):
        hits += await _people(session, term)
    hits.sort(key=lambda h: (-h.score, _KIND_ORDER[h.kind], h.title.casefold()))
    return hits[:limit]
