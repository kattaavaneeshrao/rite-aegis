"""The hosts Aegis may reach over plain http (the user's call, 19 Oct).

Components point at https addresses. An Admin can allow plain http to a host from the console,
for a Loki or a model server without TLS, with a reason; each change goes to the audit ledger.
.env's INTEGRATION_HTTP_ALLOWED_HOSTS stays for Aegis's own services in its stack, and is the only
way to allow a loopback address.

The address checks (app.integrations.addresses) are synchronous, so the database's list is kept
in memory there: read again when it is more than REFRESH_SECONDS old, before a request that checks
addresses (app.api.deps.fresh_http_hosts), and at once after a change. Taking a host off the list
stops new maps and models from using it over http; a map already saved keeps being read.
"""

import ipaddress
import re
import time
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.addresses import check_host, set_admin_http_hosts
from app.models.network import HttpAllowedHost
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor

REFRESH_SECONDS = 10.0
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
HOST = re.compile(rf"{_LABEL}(?:\.{_LABEL})*")

_loaded_at: float | None = None


class HttpHostError(Exception):
    """A change to the list that can't be made; `code` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def normal(host: str) -> str:
    return host.strip().lower().rstrip(".")


def problem(host: str) -> str | None:
    """Why `host` (already `normal`) can't be allowed over plain http, or None."""
    if not HOST.fullmatch(host) or len(host) > 253:
        return f"{host or 'Host'}: a host name or IPv4 address, without http:// or a port"
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if loopback:
        return f"{host}: a loopback address is Aegis's own; only .env can allow it"
    return check_host(host)


async def listed(session: AsyncSession) -> list[HttpAllowedHost]:
    rows = await session.scalars(select(HttpAllowedHost).order_by(HttpAllowedHost.host))
    return list(rows)


async def refresh(session: AsyncSession, *, force: bool = False) -> None:
    """Read the list into the address checks if it is old, or always with `force`."""
    global _loaded_at
    now = time.monotonic()
    if not force and _loaded_at is not None and now - _loaded_at < REFRESH_SECONDS:
        return
    set_admin_http_hosts(await session.scalars(select(HttpAllowedHost.host)))
    _loaded_at = now


def forget() -> None:
    """Drop the list held in memory (tests, after the database is emptied)."""
    global _loaded_at
    set_admin_http_hosts(())
    _loaded_at = None


async def allow(session: AsyncSession, host: str, *, actor: str, reason: str) -> HttpAllowedHost:
    """Allow plain http to `host`. Audited; the caller commits, then refreshes."""
    host = normal(host)
    refused = problem(host)
    if refused:
        raise HttpHostError("HOST_REFUSED", refused)
    if await session.get(HttpAllowedHost, host) is not None:
        raise HttpHostError("HOST_LISTED", f"Plain http to {host} is already allowed")
    row = HttpAllowedHost(host=host, reason=reason, added_by=actor, added_at=datetime.now(UTC))
    session.add(row)
    await session.flush()
    await AuditRepository(session).append_block(
        "HTTP_HOST_ALLOWED",
        {"host": host},
        actor=AuditActor.user(actor),
        target_type="http_host",
        target_id=host,
        reason=reason,
    )
    return row


async def remove(session: AsyncSession, host: str, *, actor: str, reason: str) -> None:
    """Stop allowing plain http to `host`. Audited; the caller commits, then refreshes."""
    host = normal(host)
    row = await session.get(HttpAllowedHost, host)
    if row is None:
        raise HttpHostError("HOST_NOT_LISTED", f"Plain http to {host} isn't allowed")
    await session.delete(row)
    await AuditRepository(session).append_block(
        "HTTP_HOST_REMOVED",
        {"host": host},
        actor=AuditActor.user(actor),
        target_type="http_host",
        target_id=host,
        reason=reason,
    )
