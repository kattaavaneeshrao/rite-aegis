"""Action tokens and the product client, against the mock endpoint in-process. No database."""

import ast
import time
from pathlib import Path

import pytest
from httpx import AsyncClient

from app.api.wellknown import get_signer
from app.executor.product_client import ProductClient, ProductRefusedError
from app.executor.signing import (
    LocalKeySigner,
    SigningUnavailableError,
    action_token,
    generate_private_key_pem,
    verify,
)
from app.main import app
from tests.mock_product import MOCK_URL, executions, fresh_mock, make_signer

APP_DIR = Path(__file__).resolve().parents[1] / "app"


def token_for(
    signer: LocalKeySigner, *, action: str = "A01", approval_id: str | None = "ap-1"
) -> str:
    return action_token(
        signer,
        product="RITESYNC",
        action_code=action,
        incident_id="inc-1",
        environment="LOCAL_STACK",
        entity="STG_O2C_ORDERS",
        approval_id=approval_id,
    ).token


def test_tokens_carry_the_contract_claims_and_verify() -> None:
    signer = make_signer()
    claims = verify(token_for(signer), {"keys": [signer.public_jwk()]})

    assert claims["iss"] == "aegis"
    assert (claims["aud"], claims["act"], claims["env"]) == ("RITESYNC", "A01", "LOCAL_STACK")
    assert claims["approval_id"] == "ap-1"
    assert claims["exp"] - claims["iat"] == 60
    assert claims["iat"] <= time.time() + 1


def test_every_token_has_its_own_jti() -> None:
    signer = make_signer()
    jwks = {"keys": [signer.public_jwk()]}
    jtis = {verify(token_for(signer), jwks)["jti"] for _ in range(5)}
    assert len(jtis) == 5


def test_a_token_from_another_key_does_not_verify() -> None:
    with pytest.raises(ValueError, match="signature"):
        verify(token_for(make_signer()), {"keys": [make_signer().public_jwk()]})


def test_published_key_is_public_only() -> None:
    jwk = make_signer().public_jwk()
    assert set(jwk) == {"kty", "crv", "x", "kid", "alg", "use"}
    assert (jwk["kty"], jwk["crv"], jwk["alg"]) == ("OKP", "Ed25519", "EdDSA")


def test_a_local_key_file_is_refused_in_production(tmp_path: Path) -> None:
    path = tmp_path / "key.pem"
    path.write_bytes(generate_private_key_pem())
    assert LocalKeySigner.from_file(path, "k", app_env="development").key_id == "k"
    with pytest.raises(SigningUnavailableError, match="production"):
        LocalKeySigner.from_file(path, "k", app_env="production")


def test_a_missing_key_file_says_how_to_create_one(tmp_path: Path) -> None:
    with pytest.raises(SigningUnavailableError, match="make keys"):
        LocalKeySigner.from_file(tmp_path / "missing.pem", "k", app_env="development")


async def test_precondition_start_and_poll_against_the_mock() -> None:
    signer = make_signer()
    client = ProductClient(MOCK_URL, timeout_seconds=2, transport=fresh_mock(signer))
    parameters = {"table": "STG_O2C_ORDERS"}

    assert await client.check_precondition("A01", parameters, token_for(signer)) == (True, None)
    execution_id = await client.start("A01", parameters, "action:inc-1:1", token_for(signer))
    assert await client.execution_status(execution_id, token_for(signer)) == (
        "running",
        {"table": "STG_O2C_ORDERS", "dry_run": False},
    )
    status, _ = await client.execution_status(execution_id, token_for(signer))
    assert status == "succeeded"


async def test_a_retry_with_the_same_idempotency_key_runs_nothing_twice() -> None:
    signer = make_signer()
    client = ProductClient(MOCK_URL, timeout_seconds=2, transport=fresh_mock(signer))
    parameters = {"table": "STG_O2C_ORDERS"}

    first = await client.start("A01", parameters, "action:inc-1:1", token_for(signer))
    again = await client.start("A01", parameters, "action:inc-1:1", token_for(signer))

    assert first == again
    assert len(executions()) == 1


async def test_a_replayed_token_is_refused_by_the_product() -> None:
    signer = make_signer()
    client = ProductClient(MOCK_URL, timeout_seconds=2, transport=fresh_mock(signer))
    token = token_for(signer)
    await client.start("A01", {"table": "STG_O2C_ORDERS"}, "action:inc-1:1", token)

    with pytest.raises(ProductRefusedError) as refused:
        await client.start("A01", {"table": "STG_O2C_ORDERS"}, "action:inc-1:2", token)

    assert (refused.value.status, refused.value.code) == (401, "token_replayed")


async def test_a_token_the_product_cannot_verify_is_refused() -> None:
    signer = make_signer()
    client = ProductClient(MOCK_URL, timeout_seconds=2, transport=fresh_mock(signer))
    stranger = make_signer("aegis-test-1")  # same key id, different key

    with pytest.raises(ProductRefusedError) as refused:
        await client.start("A01", {"table": "X"}, "action:inc-1:1", token_for(stranger))

    assert refused.value.code == "invalid_token"


async def test_scripted_precondition_failure() -> None:
    signer = make_signer()
    client = ProductClient(MOCK_URL, timeout_seconds=2, transport=fresh_mock(signer))
    ok, reason = await client.check_precondition(
        "A01", {"table": "PRECONDITION_FAILS"}, token_for(signer)
    )
    assert ok is False
    assert reason and "re-queueable" in reason


async def test_the_public_key_set_is_published(client: AsyncClient) -> None:
    signer = make_signer("aegis-local-7")
    app.dependency_overrides[get_signer] = lambda: signer
    try:
        published = (await client.get("/.well-known/jwks.json")).json()
    finally:
        app.dependency_overrides.pop(get_signer, None)
    assert published == {"keys": [signer.public_jwk()]}
    assert verify(token_for(signer), published)["act"] == "A01"


async def test_no_key_publishes_an_empty_set(client: AsyncClient) -> None:
    app.dependency_overrides[get_signer] = lambda: None
    try:
        assert (await client.get("/.well-known/jwks.json")).json() == {"keys": []}
    finally:
        app.dependency_overrides.pop(get_signer, None)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    from_imports = {
        node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)
    }
    plain = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    return from_imports | plain


def test_only_the_executor_calls_product_action_endpoints() -> None:
    """Replaces Phase 1's guard (decision E8): the action-endpoint paths appear only in the
    product client, and only the executor's activities use it. The planning agent has no
    HTTP client at all."""
    sources = {path.relative_to(APP_DIR).as_posix(): path for path in APP_DIR.rglob("*.py")}
    with_paths = sorted(
        name for name, path in sources.items() if "/aegis/actions" in path.read_text("utf-8")
    )
    users = sorted(
        name for name, path in sources.items() if "app.executor.product_client" in _imports(path)
    )

    assert with_paths == ["executor/product_client.py"]
    assert users == ["activities/executor.py"]
    remediation = _imports(APP_DIR / "activities" / "remediation.py")
    assert not any(name.startswith(("httpx", "app.executor")) for name in remediation)
