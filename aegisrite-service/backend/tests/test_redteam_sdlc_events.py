"""Red-team repros for POST /api/v1/sdlc/events. Each asserts the SAFE behaviour."""

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.sdlc_helpers import (  # noqa: F401
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s7_helpers import (  # noqa: F401
    Receiver,
    SignalLog,
    approved_fix,
    event_body,
    receiver,
    signals,
    ulid,
)

pytestmark = pytest.mark.usefixtures("seeded_catalog")
Factory = async_sessionmaker[AsyncSession]


@pytest.mark.xfail(
    strict=True, reason="redteam: ev-1 cancelled reason with whitespace still signals Planning"
)
async def test_cancelled_with_whitespace_is_not_sent_back_to_planning(
    receiver: Receiver,
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "failed", 1, data={"reason": "cancelled ", "detail": "x"})
    assert (await receiver.item(fix)).status == "CANCELLED"
    assert signals.sent == []


@pytest.mark.xfail(
    strict=True, reason="redteam: ev-2 unbounded/unnormalised reason forwarded to workflow"
)
async def test_failed_reason_to_workflow_is_bounded(
    receiver: Receiver,
    session_factory: Factory,
    signals: SignalLog,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "failed", 1, data={"reason": "x\n" * 5000, "detail": "d"})
    ((_, outcome),) = signals.sent
    assert len(outcome.reason) <= 48 and "\n" not in outcome.reason


@pytest.mark.xfail(strict=True, reason="redteam: ev-3 pr_url scheme not validated")
async def test_pr_url_must_be_https(
    receiver: Receiver,
    session_factory: Factory,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    await receiver.send(fix, "pr_opened", 1, data={"pr_url": "javascript:alert(document.cookie)"})
    url = (await receiver.item(fix)).mr_url
    assert url is None or url.startswith("https://")


@pytest.mark.xfail(
    strict=True, reason="redteam: ev-4 summary/details/pr_number unbounded into immutable ledger"
)
async def test_oversized_summary_not_copied_into_timeline(
    receiver: Receiver,
    session_factory: Factory,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="PR_OPEN")
    big = {"change_summary": "A" * 500_000}
    assert (await receiver.send(fix, "done", 1, data={"summary": big})).status_code in (
        204,
        413,
        422,
    )
    for e in await receiver.timeline(fix, "CODE_FIX_READY"):
        assert len(str(e.data)) < 20_000


@pytest.mark.xfail(strict=True, reason="redteam: ev-5 far-future event id wedges the work item")
async def test_far_future_event_id_does_not_make_later_events_stale(
    receiver: Receiver,
    session_factory: Factory,  # noqa: F811
) -> None:
    fix = await approved_fix(session_factory, status="CODING")
    bad = event_body(fix, "needs_info", 1)
    bad["event_id"] = "7ZZZZZZZZZZZZZZZZZZZZZZZZZ"
    assert (await receiver.post(bad)).status_code == 204
    await receiver.send(fix, "pr_opened", 2)
    assert (await receiver.item(fix)).status == "PR_OPEN"
