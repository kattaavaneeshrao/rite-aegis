"""Which addresses a component may point at (design section 7).

An Admin types the addresses Aegis connects to, so the map must not become a way to make Aegis
call something it shouldn't (server-side request forgery):

- URLs are https. Plain http is allowed only for hosts an Admin allows in the console
  (app.services.http_hosts), and for Aegis's own services in its stack, on .env's
  INTEGRATION_HTTP_ALLOWED_HOSTS (for example kb-api).
- Never link-local or cloud metadata addresses (169.254.0.0/16, fe80::/10, metadata names), the
  unspecified address, or multicast. Loopback only when allow-listed in .env.
- Private ranges (10/8, 172.16/12, 192.168/16) are allowed: the product's Loki is often internal.

Names are checked as typed, and again after DNS resolution when a connection is tested or made
(`check_resolved`), so a name can't point somewhere refused.
"""

import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

from app.core.config import settings

METADATA_NAMES = frozenset({"metadata.google.internal", "metadata", "instance-data"})


# The hosts an Admin allows over plain http (app.services.http_hosts), held here so these checks
# stay synchronous; read again from the database every few seconds.
_admin_hosts: frozenset[str] = frozenset()


def env_http_hosts() -> frozenset[str]:
    """Aegis's own services allowed over plain http, from .env."""
    return frozenset(
        h.strip().lower() for h in settings.integration_http_allowed_hosts.split(",") if h.strip()
    )


def set_admin_http_hosts(hosts: Iterable[str]) -> None:
    global _admin_hosts
    _admin_hosts = frozenset(h.lower() for h in hosts)


def allowed_http_hosts() -> frozenset[str]:
    return env_http_hosts() | _admin_hosts


def origin_of(url: str) -> str:
    """scheme://host:port of a URL, lower-cased with the default port filled in, or "" when it
    isn't a usable URL. A stored secret is valid only for the origin it was saved with."""
    try:
        parts = urlsplit(url.strip())
        scheme, host, port = parts.scheme.lower(), (parts.hostname or "").lower(), parts.port
    except ValueError:
        return ""
    if not scheme or not host:
        return ""
    port = port or {"http": 80, "https": 443}.get(scheme)
    return f"{scheme}://{host}:{port}"


def host_port_origin(host: str, port: object = None) -> str:
    """The same for a bare host and port (SMTP, a database, an SFTP server)."""
    return f"{host.strip().lower()}:{str(port).strip() if port not in (None, '') else ''}"


def _ip_problem(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, host: str) -> str | None:
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return f"{host}: Aegis doesn't connect to that kind of address"
    if ip.is_loopback and host.lower() not in allowed_http_hosts():
        return f"{host}: loopback only when listed in .env's INTEGRATION_HTTP_ALLOWED_HOSTS"
    return None


def check_host(host: str) -> str | None:
    """A problem with a host name or address, or None."""
    host = host.strip().strip("[]")
    if not host or len(host) > 253 or any(c in host for c in "/\\@ ?#"):
        return f"{host or 'Host'}: not a host name"
    if host.lower() in METADATA_NAMES:
        return f"{host}: Aegis doesn't connect to cloud metadata services"
    try:
        return _ip_problem(ipaddress.ip_address(host), host)
    except ValueError:
        return None


def check_url(url: str) -> str | None:
    """A problem with a URL a component points at, or None."""
    if any(c.isspace() for c in url.strip()):
        # Usually more than the address was pasted in.
        return "Base URL: only the address goes here, with no spaces (e.g. https://host:3100)"
    try:
        parts = urlsplit(url.strip())
        parts.port  # noqa: B018 - raises ValueError for a port that isn't a number
    except ValueError:
        return f"{url}: not a URL"
    if parts.scheme not in ("https", "http") or not parts.hostname:
        return f"{url}: must start with https://"
    if parts.username or parts.password:
        return f"{url}: put credentials in the secret settings, not in the address"
    host = parts.hostname
    if parts.scheme == "http" and host.lower() not in allowed_http_hosts():
        return (
            f"{url}: only https, unless an Admin allows plain http to {host} "
            "(Governance, Plain-http hosts)"
        )
    return check_host(host)


def check_resolved(host: str) -> str | None:
    """Resolve `host` and check every address it resolves to. Blocking: run in a thread."""
    problem = check_host(host)
    if problem:
        return problem
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return f"{host}: the name doesn't resolve"
    for info in infos:
        address = str(info[4][0]).split("%")[0]
        try:
            problem = _ip_problem(ipaddress.ip_address(address), host)
        except ValueError:
            continue
        if problem:
            return f"{host} resolves to {address}: {problem.split(': ', 1)[1]}"
    return None
