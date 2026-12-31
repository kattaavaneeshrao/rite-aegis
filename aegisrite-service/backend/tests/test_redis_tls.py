"""TLS to Redis (REDIS_TLS): the address, and the certificate check every client is given."""

import ssl

import pytest
from redis.asyncio import Redis, SSLConnection

from app.core.config import Settings, settings


def _settings(**changes: object) -> Settings:
    return settings.model_copy(update=changes)


def test_plain_redis_is_the_default() -> None:
    plain = _settings(redis_tls=False)
    assert plain.redis_url.startswith("redis://:")
    assert plain.redis_ssl_args == {}


def test_redis_tls_checks_the_certificate_and_its_host_name() -> None:
    secure = _settings(redis_tls=True, redis_sslrootcert=None)
    assert secure.redis_url.startswith("rediss://:")
    client = Redis.from_url(secure.redis_url, **secure.redis_ssl_args)
    connection = client.connection_pool.make_connection()
    assert isinstance(connection, SSLConnection)
    context = connection.ssl_context.get()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize(("path", "passed"), [("/run/secrets/redis/ca.pem", True), ("", False)])
def test_a_private_ca_is_used_only_when_named(path: str, passed: bool) -> None:
    args = _settings(redis_tls=True, redis_sslrootcert=path).redis_ssl_args
    assert ("ssl_ca_certs" in args) is passed
