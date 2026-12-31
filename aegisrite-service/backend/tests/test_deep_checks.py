"""Read-only checks of databases and Kafka on a System Map (story M-10): PostgreSQL and Oracle are
signed in to with the box's read-only user; Kafka's consumer group lag is read. Drivers are
replaced here, so no database or broker is needed."""

import uuid
from datetime import UTC, datetime

from app.integrations.deep_checks import DatabaseLogin, DbSample, KafkaGroup, _kafka_auth
from app.integrations.testers import ConnectionTester
from app.signals.probes import Probes, probe_targets

DB = {
    "engine": "Oracle",
    "host": "ctl.example.com",
    "port": 1521,
    "database": "RSPDB",
    "username": "aegis_ro",
}


def make_tester(**kw: object) -> ConnectionTester:
    async def tcp(host: str, port: int) -> bytes:
        return b""

    return ConnectionTester(tcp=tcp, resolve=lambda host: None, **kw)  # type: ignore[arg-type]


async def test_oracle_and_postgres_are_signed_in_to_read_only() -> None:
    seen: list[DatabaseLogin] = []

    async def database(login: DatabaseLogin, timeout: float) -> str:
        seen.append(login)
        return "Oracle 19.21.0.0.0"

    async def sampler(login: DatabaseLogin, timeout: float) -> DbSample:
        return DbSample(30, 5, 12, 300)

    result = await make_tester(database=database, sampler=sampler).test(
        "database", DB, {"password": "s3cret"}
    )
    assert (result.ok, result.detail) == (
        True,
        "Signed in as aegis_ro (read-only) · Oracle 19.21.0.0.0 · connections 12 of 300",
    )
    assert seen[0] == DatabaseLogin(
        "Oracle", "ctl.example.com", 1521, "RSPDB", "aegis_ro", "s3cret"
    )


async def test_a_refused_sign_in_says_so_without_the_password() -> None:
    async def database(login: DatabaseLogin, timeout: float) -> str:
        raise PermissionError('password authentication failed for user "aegis_ro"')

    result = await make_tester(database=database).test(
        "database", {**DB, "engine": "PostgreSQL", "port": 5432}, {"password": "s3cret"}
    )
    assert not result.ok
    assert result.detail.startswith("PostgreSQL refused aegis_ro: password authentication failed")
    assert "s3cret" not in result.detail


async def test_other_engines_or_no_user_fall_back_to_the_port() -> None:
    async def database(login: DatabaseLogin, timeout: float) -> str:
        raise AssertionError("not called")

    fabric = await make_tester(database=database).test(
        "database", {**DB, "engine": "Fabric", "port": 1433}, {"password": "x"}
    )
    assert fabric.ok and "ctl.example.com:1433 is reachable" in fabric.detail
    no_user = await make_tester(database=database).test("database", {**DB, "username": ""}, {})
    assert no_user.ok and "reachable" in no_user.detail


async def test_kafka_lag_over_its_limit_fails_the_check() -> None:
    asked: list[KafkaGroup] = []

    async def lag(group: KafkaGroup, timeout: float) -> int:
        asked.append(group)
        return 12_500

    values = {
        "brokers": ["kafka-1:9092"],
        "consumer_group": "ritesync-loader",
        "max_lag": 10_000,
        "security": "SASL_SSL (PLAIN)",
        "username": "aegis",
    }
    behind = await make_tester(lag=lag).test("bus", values, {"password": "k"})
    assert (behind.ok, behind.detail) == (
        False,
        "ritesync-loader is 12,500 messages behind (more than 10,000)",
    )
    assert asked[0] == KafkaGroup(
        ["kafka-1:9092"], "ritesync-loader", "SASL_SSL (PLAIN)", "aegis", "k"
    )
    fine = await make_tester(lag=lag).test("bus", {**values, "max_lag": 20_000}, {"password": "k"})
    assert fine.ok


def test_kafka_sasl_settings_follow_the_box() -> None:
    plain = KafkaGroup(["k:9092"], "g", "Plaintext", "", "")
    assert _kafka_auth(plain) == {}
    scram = _kafka_auth(KafkaGroup(["k:9092"], "g", "SASL_SSL (SCRAM-SHA-512)", "u", "p"))
    assert (scram["security_protocol"], scram["sasl_mechanism"]) == ("SASL_SSL", "SCRAM-SHA-512")


async def test_probes_sign_in_with_the_boxs_credentials() -> None:
    passwords: list[str] = []

    async def sampler(login: DatabaseLogin, timeout: float) -> DbSample:
        passwords.append(login.password)
        return DbSample(30, 5, 10, 100)

    body = {"components": [{"id": "ctl", "type": "database", "name": "Control DB", "values": DB}]}
    targets = probe_targets("RITESYNC", "DEV", uuid.uuid4(), body, {"ctl": {"password": "s3cret"}})
    assert "s3cret" not in repr(targets[0])
    probes = Probes(
        make_tester(sampler=sampler),
        failures_before_incident=3,
        persist_minutes=10,
        group_minutes=30,
    )
    probes.set_targets(targets)
    outcomes, _ = await probes.run_due(datetime.now(UTC))
    assert passwords == ["s3cret"] and outcomes[0].result.ok
