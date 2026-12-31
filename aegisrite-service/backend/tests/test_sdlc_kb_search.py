"""POST /api/v1/sdlc/knowledge-base/search: signed like every SDLC call; the kb is faked.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.sdlc import get_sdlc_kb
from app.core.config import SdlcRepository, settings
from app.main import app
from app.models.product import Product
from app.sdlc.kb_search import (
    KbSearchData,
    KbSearchHit,
    KbSearchRequest,
    KnowledgeBaseUnavailableError,
    SdlcKnowledgeSearch,
)
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)

PATH = "/api/v1/sdlc/knowledge-base/search"


class FakeKb:
    def __init__(self) -> None:
        self.requests: list[KbSearchRequest] = []
        self.fail = False

    async def search(self, request: KbSearchRequest) -> KbSearchData:
        if self.fail:
            raise KnowledgeBaseUnavailableError("down")
        self.requests.append(request)
        return KbSearchData(
            results=[KbSearchHit(id="d1", title="BIP 502", summary="Restart BIP", score=0.9)]
        )


@pytest.fixture
async def kb() -> AsyncGenerator[FakeKb, None]:
    fake = FakeKb()
    app.dependency_overrides[get_sdlc_kb] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_sdlc_kb, None)


async def test_unsigned_call_is_refused(sdlc: SdlcClient, kb: FakeKb) -> None:  # noqa: F811
    response = await sdlc.call("POST", PATH, json_body={"query": "x"}, sign=False)
    assert response.status_code == 401 and not kb.requests


async def test_search_returns_the_hits(sdlc: SdlcClient, kb: FakeKb) -> None:  # noqa: F811
    response = await sdlc.call("POST", PATH, json_body={"query": "bip fails"})
    assert response.status_code == 200
    hit = response.json()["data"]["results"][0]
    assert hit["id"] == "d1" and hit["cause"] is None and hit["pr_url"] is None
    assert kb.requests[0].top_k == 5


async def test_app_and_signature_are_passed_through(
    sdlc: SdlcClient,  # noqa: F811
    kb: FakeKb,
) -> None:
    body = {"app_id": "RITESYNC", "error_signature": "E502", "query": "q", "top_k": 3}
    assert (await sdlc.call("POST", PATH, json_body=body)).status_code == 200
    got = kb.requests[0]
    assert (got.app_id, got.error_signature, got.top_k) == ("RITESYNC", "E502", 3)


@pytest.mark.parametrize("top_k", [0, 21])
async def test_top_k_out_of_bounds_is_422(
    sdlc: SdlcClient,  # noqa: F811
    kb: FakeKb,
    top_k: int,
) -> None:
    response = await sdlc.call("POST", PATH, json_body={"query": "q", "top_k": top_k})
    assert response.status_code == 422 and not kb.requests


async def test_kb_failure_is_503(sdlc: SdlcClient, kb: FakeKb) -> None:  # noqa: F811
    kb.fail = True
    response = await sdlc.call("POST", PATH, json_body={"query": "q"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "KB_UNAVAILABLE"


class RecordingKnowledgeClient:
    """Stands in for kb's client: records which products were searched."""

    def __init__(self) -> None:
        self.searched: list[uuid.UUID] = []

    async def search(self, product_id: uuid.UUID, text: str, *, top_k: int) -> list[Any]:
        self.searched.append(product_id)
        return []


@pytest.mark.usefixtures("seeded_catalog")
@pytest.mark.parametrize(
    "app_id", ["RITESYNC", "ritesync", "rite-digital/ritesync", "Rite-Digital/RiteSync"]
)
async def test_app_id_may_be_the_products_key_or_its_repository(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch, app_id: str
) -> None:
    """The SDLC service sends the repository it works in (`owner/name`) as `app_id`; the e2e run
    against the real service found that nothing was searched for it."""
    monkeypatch.setattr(
        settings,
        "sdlc_repositories",
        {"RITESYNC": SdlcRepository(owner="rite-digital", name="ritesync")},
    )
    async with session_factory() as session:
        product_id = await session.scalar(select(Product.id).where(Product.key == "RITESYNC"))
    client = RecordingKnowledgeClient()
    search = SdlcKnowledgeSearch(session_factory, client=client)  # type: ignore[arg-type]

    await search.search(KbSearchRequest(app_id=app_id, query="q"))

    assert client.searched == [product_id]


@pytest.mark.usefixtures("seeded_catalog")
async def test_an_unknown_app_id_searches_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    client = RecordingKnowledgeClient()
    search = SdlcKnowledgeSearch(session_factory, client=client)  # type: ignore[arg-type]

    await search.search(KbSearchRequest(app_id="nobody/nothing", query="q"))

    assert client.searched == []
