"""S6 acceptance 4: the SDLC service's real approvals client (`AegisAdapter`) against this app's
`GET /api/v1/sdlc/approvals/{id}`, over httpx's ASGI transport, signed by the service's own signer
with the key the backend's key set trusts.

The service package is imported from $SDLC_SERVICE_DIR/src (a checkout of the SDLC-Service repo);
the module is skipped when SDLC_SERVICE_DIR is unset or the package cannot be imported here.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import importlib
import os
import sys
import types
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.main import app
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s7_helpers import APPROVER, REQUESTER, Fix, approved_fix

_SERVICE_DIR = os.environ.get("SDLC_SERVICE_DIR")
SERVICE_SRC = Path(_SERVICE_DIR) / "src" if _SERVICE_DIR else None
if SERVICE_SRC is not None and SERVICE_SRC.is_dir() and str(SERVICE_SRC) not in sys.path:
    sys.path.insert(0, str(SERVICE_SRC))

try:
    # imported by name: the package is on sys.path only at run time, so mypy does not follow it
    service_aegis: Any = importlib.import_module("aegis_sdlc.clients.aegis")
    ApprovalCheck: Any = importlib.import_module("aegis_sdlc.clients.base").ApprovalCheck
    ClientUnavailable: Any = importlib.import_module("aegis_sdlc.clients.base").ClientUnavailable
    WorkItem: Any = importlib.import_module("aegis_sdlc.db.tables").WorkItem
    LocalKeySigner: Any = importlib.import_module("aegis_sdlc.security.keys").LocalKeySigner
except ImportError as exc:  # pragma: no cover - depends on the image
    pytest.skip(f"the SDLC service package cannot be imported here: {exc}", allow_module_level=True)

pytestmark = pytest.mark.usefixtures("seeded_catalog")
Factory = async_sessionmaker[AsyncSession]
BASE = "http://aegis.test"


@pytest.fixture
def through_asgi(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The adapter makes its own httpx client; give it one that talks to this app in-process."""

    def client(**kwargs: Any) -> AsyncClient:
        return AsyncClient(
            transport=ASGITransport(app=app),
            timeout=kwargs.get("timeout"),
            follow_redirects=kwargs.get("follow_redirects", False),
        )

    shim = types.SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError, codes=httpx.codes)
    monkeypatch.setattr(service_aegis, "httpx", shim)
    yield


def adapter(sdlc: SdlcClient, **changes: Any) -> Any:  # noqa: F811
    options: dict[str, Any] = {
        "base_url": BASE,
        "signer": LocalKeySigner(sdlc.signing.key, sdlc.signing.kid),
        "service_id": "aegis-sdlc",
    } | changes
    return service_aegis.AegisAdapter(**options)


def work_item(fix: Fix, **changes: Any) -> Any:
    fields: dict[str, Any] = {
        "incident_id": fix.incident_id,
        "approval_id": fix.approval_id,
        "approver": APPROVER,
        "requester": REQUESTER,
    } | changes
    return WorkItem(**fields)


async def tamper(factory: Factory, where: str) -> None:
    async with factory() as session:
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text("UPDATE audit_blocks SET payload = CAST(:p AS jsonb) WHERE " + where).bindparams(
                p='{"x": 1}'
            )
        )
        await session.commit()


@pytest.mark.usefixtures("through_asgi")
async def test_a_recorded_approval_is_accepted(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    check = await adapter(sdlc).approval_recorded(work_item(fix))
    assert check == ApprovalCheck(True, "approval recorded")


@pytest.mark.usefixtures("through_asgi")
async def test_a_tampered_ledger_is_answered_not_recorded(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    await tamper(session_factory, "event_type = 'CODE_FIX_APPROVED'")
    check = await adapter(sdlc).approval_recorded(work_item(fix))
    assert check.recorded is False
    assert check.detail == "the approval is not recorded in the ledger"


@pytest.mark.usefixtures("through_asgi")
async def test_a_missing_block_is_answered_not_recorded(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, with_block=False)
    assert (await adapter(sdlc).approval_recorded(work_item(fix))).recorded is False


@pytest.mark.usefixtures("through_asgi")
async def test_an_unknown_approval_is_handled_as_not_recorded(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    check = await adapter(sdlc).approval_recorded(work_item(fix, approval_id=str(uuid.uuid4())))
    assert check == ApprovalCheck(False, "Aegis has no such approval")


@pytest.mark.usefixtures("through_asgi")
async def test_a_work_item_that_differs_from_the_ledger_is_not_accepted(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    other = work_item(fix, approver="someone.else@aegis.test", incident_id=str(uuid.uuid4()))
    check = await adapter(sdlc).approval_recorded(other)
    assert check.recorded is False
    assert "incident_id" in check.detail and "approver" in check.detail
    assert "requester" not in check.detail


@pytest.mark.usefixtures("through_asgi")
async def test_a_token_aegis_refuses_is_unavailable_not_a_verdict(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    wrong_audience = adapter(sdlc, audience="someone-else")
    with pytest.raises(ClientUnavailable, match="401"):
        await wrong_audience.approval_recorded(work_item(fix))
