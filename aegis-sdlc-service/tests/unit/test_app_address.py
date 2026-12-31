"""The app-address guard: which addresses of a client's deployed app the service reaches, checked at every connect."""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations import app_address
from aegis_sdlc.integrations.app_address import (
    AppAddressRefused,
    _GuardedBackend,
    app_client,
    check_app_url,
    checked_addresses,
    refusal,
)
from aegis_sdlc.integrations.app_http import AppProfile, AppRequestRefused, app_request

PRIVATE_NET = (ipaddress.ip_network("10.20.0.0/16"),)


def _settings(**extra: object) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        **extra,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("address", "fragment"),
    [
        ("127.0.0.1", "loopback"),
        ("::1", "loopback"),
        ("169.254.169.254", "metadata"),
        ("169.254.170.2", "metadata"),
        ("fd00:ec2::254", "metadata"),
        ("100.100.100.200", "metadata"),
        ("168.63.129.16", "metadata"),
        ("169.254.1.1", "link-local"),
        ("fe80::1", "link-local"),
        ("0.0.0.0", "reserved"),  # noqa: S104 an address under test, not a bind
        ("224.0.0.1", "reserved"),
        ("::ffff:127.0.0.1", "loopback"),  # IPv4-mapped
        ("2002:7f00:1::", "loopback"),  # 6to4 of 127.0.0.1
        ("64:ff9b::a9fe:a9fe", "metadata"),  # NAT64 of 169.254.169.254
        ("10.1.2.3", "private"),
        ("192.168.0.5", "private"),
        ("172.17.0.2", "private"),
        ("100.64.0.1", "private"),
        ("fd12::1", "private"),
    ],
)
def test_addresses_the_service_never_reaches_without_a_listed_network(address: str, fragment: str) -> None:
    why = refusal(ipaddress.ip_address(address), ())
    assert why is not None and fragment in why


def test_public_addresses_are_reached() -> None:
    assert refusal(ipaddress.ip_address("93.184.216.34"), ()) is None
    assert refusal(ipaddress.ip_address("2606:2800:220:1::1"), ()) is None


def test_a_listed_private_network_is_reached_but_loopback_and_metadata_never_are() -> None:
    listed = (
        *PRIVATE_NET,
        ipaddress.ip_network("127.0.0.0/8"),
        ipaddress.ip_network("169.254.0.0/16"),
        ipaddress.ip_network("100.64.0.0/10"),
    )
    assert refusal(ipaddress.ip_address("10.20.3.4"), listed) is None
    assert refusal(ipaddress.ip_address("10.21.3.4"), listed) is not None  # outside the listed /16
    assert "loopback" in (refusal(ipaddress.ip_address("127.0.0.1"), listed) or "")
    assert "metadata" in (refusal(ipaddress.ip_address("169.254.169.254"), listed) or "")
    assert "metadata" in (refusal(ipaddress.ip_address("100.100.100.200"), listed) or "")


def _resolving(monkeypatch: pytest.MonkeyPatch, answers: dict[str, list[str]]) -> None:
    async def addresses(host: str, port: int) -> list[Any]:
        if host not in answers:
            raise OSError("does not resolve")
        return [ipaddress.ip_address(a) for a in answers[host]]

    monkeypatch.setattr(app_address, "_addresses", addresses)


async def test_registration_refuses_a_refused_host_and_accepts_one_that_does_not_resolve_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _resolving(
        monkeypatch,
        {"127.0.0.1": ["127.0.0.1"], "inside.acme.test": ["10.20.0.7"], "shop.acme.test": ["93.184.216.34"]},
    )
    with pytest.raises(ValueError, match="loopback"):
        await check_app_url("http://127.0.0.1:8080/", ())
    with pytest.raises(ValueError, match="private address outside SDLC_APP_NETWORKS"):
        await check_app_url("https://inside.acme.test", ())
    await check_app_url("https://inside.acme.test", PRIVATE_NET)
    await check_app_url("https://shop.acme.test/v1", ())
    await check_app_url("https://not-deployed-yet.acme.test", ())


async def test_one_refused_address_among_several_refuses_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolving(monkeypatch, {"mixed.acme.test": ["93.184.216.34", "169.254.169.254"]})
    with pytest.raises(AppAddressRefused, match="metadata"):
        await checked_addresses("mixed.acme.test", 443, ())
    with pytest.raises(AppAddressRefused, match="does not resolve"):
        await checked_addresses("gone.acme.test", 443, ())


async def test_the_client_connects_only_to_the_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolving(monkeypatch, {"shop.acme.test": ["93.184.216.34"]})
    dialled: list[tuple[str, int]] = []

    class Inner:
        async def connect_tcp(self, host: str, port: int, **_: Any) -> str:
            dialled.append((host, port))
            return "stream"

    backend = _GuardedBackend(())
    backend._inner = Inner()  # type: ignore[assignment]
    assert await backend.connect_tcp("shop.acme.test", 443) == "stream"  # type: ignore[comparison-overlap]
    assert dialled == [("93.184.216.34", 443)]


async def test_an_app_request_to_a_refused_address_is_refused_before_any_connection() -> None:
    profile = AppProfile(url="http://127.0.0.1:9", version_url=None, write_allowed=False, auth_env=None)
    async with app_client(()) as http:
        with pytest.raises(AppRequestRefused, match="loopback"):
            await app_request(profile, http, "GET", "/health")


async def test_a_name_that_now_resolves_to_a_private_address_is_refused_at_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # registered while it was public; it now points inside (DNS rebinding): the request is refused
    _resolving(monkeypatch, {"shop.acme.test": ["10.0.0.5"]})
    profile = AppProfile(url="https://shop.acme.test", version_url=None, write_allowed=False, auth_env=None)
    async with app_client(()) as http:
        with pytest.raises(AppRequestRefused, match="private address"):
            await app_request(profile, http, "GET", "/")


def test_the_settings_take_networks_and_https_code_hosts_only() -> None:
    settings = _settings(
        app_networks="10.20.0.0/16, fd00:1::/64",
        code_host_urls="https://Git.Acme.test/, https://ado.acme.test:8443",
    )
    assert settings.app_network_list == (
        ipaddress.ip_network("10.20.0.0/16"),
        ipaddress.ip_network("fd00:1::/64"),
    )
    assert settings.code_hosts == frozenset({"https://git.acme.test", "https://ado.acme.test:8443"})
    assert _settings().app_network_list == () and _settings().code_hosts == frozenset()
    with pytest.raises(ValidationError, match="not a network"):
        _settings(app_networks="10.20.0.0/33")
    for bad in ("http://git.acme.test", "https://git.acme.test/group", "https://u:p@git.acme.test"):
        with pytest.raises(ValidationError, match="https://<host>"):
            _settings(code_host_urls=bad)
