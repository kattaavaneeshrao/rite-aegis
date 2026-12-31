"""Which addresses the service may reach for a client's deployed app: the guard against server-side request forgery.

A client registers its app's URL, and Pre QA, Post QA and the deployment checker send requests to it from inside the
service's network. Without a guard that URL could name the service's own machine, a cloud metadata endpoint or a
private system, and an agent's `app_request` would read it. The rules:

- never: loopback, link-local, unspecified, multicast and reserved addresses, and the cloud metadata and platform
  addresses (`169.254.169.254`, `fd00:ec2::254`, `100.100.100.200`, `168.63.129.16`, ...), whatever the operator lists;
- private addresses (10/8, 172.16/12, 192.168/16, 100.64/10, fc00::/7, ...) only inside the networks an operator
  lists in `SDLC_APP_NETWORKS` (for an app on the same private network as the service);
- everything else (public addresses) is allowed.

The URL is checked when it is registered, and again on every request: the HTTP client of the app (`app_client`)
resolves the host itself, checks every address and connects to a checked one, so a name that later resolves
elsewhere (DNS rebinding) is refused at the moment of the request. TLS still verifies the certificate of the name.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import typing
from collections.abc import Sequence
from urllib.parse import urlsplit

import httpcore
import httpx

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

# cloud metadata and platform endpoints (AWS, ECS, GCP, Azure, Alibaba, Oracle): never reached
_METADATA = frozenset(
    ipaddress.ip_address(a)
    for a in ("169.254.169.254", "169.254.170.2", "fd00:ec2::254", "100.100.100.200", "168.63.129.16")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_RESOLVE_SECONDS = 5.0


class AppAddressRefused(Exception):
    """The app's host is, or resolves to, an address the service does not reach. The message is short and safe."""


def _embedded(ip: IPAddress) -> IPAddress:
    """The IPv4 address an IPv6 one carries (mapped, 6to4, NAT64), else the address itself."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip.sixtofour is not None:
            return ip.sixtofour
        if ip in _NAT64:
            return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip


def refusal(address: IPAddress, networks: Sequence[IPNetwork]) -> str | None:
    """Why the service must not reach this address (a few words), or None when it may."""
    ip = _embedded(address)
    if ip in _METADATA:
        return f"{ip}, a cloud metadata address"
    if ip.is_loopback:
        return f"{ip}, a loopback address"
    if ip.is_link_local:
        return f"{ip}, a link-local address"
    if ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return f"{ip}, a reserved address"
    if ip.is_global:
        return None
    if any(ip.version == net.version and ip in net for net in networks):
        return None
    return f"{ip}, a private address outside SDLC_APP_NETWORKS"


async def _addresses(host: str, port: int) -> list[IPAddress]:
    """The host's addresses: the host itself when it is an IP address, else what the resolver gives."""
    try:
        return [ipaddress.ip_address(host.strip("[]"))]
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), _RESOLVE_SECONDS)
    return list(dict.fromkeys(ipaddress.ip_address(str(info[4][0]).split("%")[0]) for info in infos))


async def checked_addresses(host: str, port: int, networks: Sequence[IPNetwork]) -> list[IPAddress]:
    """The host's addresses, every one of them allowed.

    Raises:
        AppAddressRefused: The host does not resolve, or one of its addresses is refused.
    """
    try:
        found = await _addresses(host, port)
    except (OSError, TimeoutError):
        raise AppAddressRefused(f"the app's host {host} does not resolve") from None
    for ip in found:
        why = refusal(ip, networks)
        if why is not None:
            raise AppAddressRefused(f"the app's host {host} is {why}, which the service does not reach")
    return found


async def check_app_url(url: str, networks: Sequence[IPNetwork]) -> None:
    """At registration: refuse an app URL whose host is a refused address.

    A name that does not resolve yet is accepted (the app may not be deployed yet): every request checks it again.

    Raises:
        ValueError: The host is, or resolves to, a refused address (the message says which).
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        found = await _addresses(host, port)
    except (OSError, TimeoutError):
        return
    for ip in found:
        why = refusal(ip, networks)
        if why is not None:
            raise ValueError(f"the app's host {host} is {why}, which the service does not reach")


class _GuardedBackend(httpcore.AsyncNetworkBackend):
    """Connects only to checked addresses: the host is resolved here, every address checked, a checked one dialled."""

    def __init__(self, networks: Sequence[IPNetwork]) -> None:
        self._networks = tuple(networks)
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 httpcore's interface
        local_address: str | None = None,
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        last: Exception | None = None
        for ip in await checked_addresses(host, port, self._networks):
            try:
                return await self._inner.connect_tcp(
                    str(ip), port, timeout=timeout, local_address=local_address, socket_options=socket_options
                )
            except httpcore.ConnectError as exc:
                last = exc
        raise last or httpcore.ConnectError(f"no address of {host} answered")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 httpcore's interface
        socket_options: typing.Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AppAddressRefused("the app is reached over TCP only")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _GuardedTransport(httpx.AsyncHTTPTransport):
    """httpx's transport, with its connection pool on the guarded backend (no proxy, no environment settings)."""

    def __init__(self, networks: Sequence[IPNetwork]) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            max_connections=10,
            max_keepalive_connections=5,
            keepalive_expiry=5.0,
            network_backend=_GuardedBackend(networks),
        )


def app_client(networks: Sequence[IPNetwork]) -> httpx.AsyncClient:
    """An HTTP client for one run against the deployed app: every connection is checked (see the module)."""
    return httpx.AsyncClient(transport=_GuardedTransport(networks), follow_redirects=False, trust_env=False)
