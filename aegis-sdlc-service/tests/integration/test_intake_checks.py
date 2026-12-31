from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import RejectionReason, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.clients.base import ClientUnavailable
from aegis_sdlc.models.tables import WorkItem, WorkItemEvent
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services.intake import run_checks, submit
from tests.support import CLIENT_ID, FakeAdapter, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


async def _submit(factory: async_sessionmaker[AsyncSession], key: str, **overrides: JsonValue) -> uuid.UUID:
    async with factory() as session:
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key=key,
            # one approval starts one work item, so each key gets an approval of its own unless a test names one
            request=WorkItemRequest.model_validate(
                valid_request(**{"approval_id": f"APPR-{key.removeprefix('k')}", **overrides})
            ),
        )
        await session.commit()
        return result.item.id


async def _item(factory: async_sessionmaker[AsyncSession], item_id: uuid.UUID) -> WorkItem:
    async with factory() as session:
        item = await session.get(WorkItem, item_id)
        assert item is not None
        return item


async def _events(factory: async_sessionmaker[AsyncSession], item_id: uuid.UUID) -> list[WorkItemEvent]:
    async with factory() as session:
        rows = await session.scalars(
            sa.select(WorkItemEvent)
            .where(WorkItemEvent.work_item_id == item_id)
            .order_by(WorkItemEvent.event_id)
        )
        return list(rows.all())


async def _decisions(factory: async_sessionmaker[AsyncSession], item_id: uuid.UUID) -> list[str]:
    async with factory() as session:
        rows = await session.scalars(
            sa.text("SELECT decision FROM step_log WHERE work_item_id = :id ORDER BY id"), {"id": item_id}
        )
        return list(rows.all())


# a limit for "never happens", not a measurement: long enough that a loaded machine cannot trip it
PATIENCE = 60.0


async def _check(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    item_id: uuid.UUID,
    adapter: FakeAdapter | None = None,
    *,
    final_attempt: bool = False,
) -> str | None:
    return await run_checks(
        factory,
        work_item_id=item_id,
        adapter=adapter or FakeAdapter(),
        settings=settings,
        final_attempt=final_attempt,
    )


async def test_valid_item_is_accepted_with_event_and_step_log(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    item_id = await _submit(session_factory, "k1")

    event_id = await _check(session_factory, settings, item_id)

    item = await _item(session_factory, item_id)
    assert item.status == WorkItemStatus.ACCEPTED
    assert item.next_status == WorkItemStatus.PRE_QA
    assert item.queued_at is not None
    assert item.repository_id is not None
    (event,) = await _events(session_factory, item_id)
    assert event.event_id == event_id
    assert event.type == "accepted"
    assert event.payload["client_reference"] == {"incident_id": "INC-1", "approval_id": "APPR-1"}
    assert event.payload["data"] == {}
    assert await _decisions(session_factory, item_id) == ["received", "accepted"]


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"approver": "  BOB@example.com "}, RejectionReason.APPROVER_IS_REQUESTER),
        (
            {"repository": {"host": "github", "owner": "acme", "name": "other"}},
            RejectionReason.REPOSITORY_NOT_ALLOWED,
        ),
    ],
)
async def test_request_level_rejections(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    overrides: dict[str, JsonValue],
    reason: RejectionReason,
) -> None:
    item_id = await _submit(session_factory, "k1", **overrides)

    await _check(session_factory, settings, item_id)

    await _assert_rejected(session_factory, item_id, reason)


async def _assert_rejected(
    factory: async_sessionmaker[AsyncSession], item_id: uuid.UUID, reason: RejectionReason
) -> None:
    item = await _item(factory, item_id)
    assert item.status == WorkItemStatus.REJECTED
    assert item.reason == reason
    assert item.reason_detail
    (event,) = await _events(factory, item_id)
    assert event.type == "rejected"
    data = event.payload["data"]
    assert isinstance(data, dict)
    assert data["reason"] == reason
    assert data["detail"] == item.reason_detail
    assert (await _decisions(factory, item_id))[-1] == f"rejected: {reason}"


async def test_repository_match_ignores_case(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    item_id = await _submit(
        session_factory, "k1", repository={"host": "github", "owner": "ACME", "name": "Shop"}
    )
    await _check(session_factory, settings, item_id)
    assert (await _item(session_factory, item_id)).status == WorkItemStatus.ACCEPTED


async def test_disallowed_repository_is_rejected(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    async with session_factory() as session:
        assert await clients_repo.disallow_repository(session, client_id=CLIENT_ID, owner="acme", name="shop")
        await session.commit()
    item_id = await _submit(session_factory, "k1")
    await _check(session_factory, settings, item_id)
    await _assert_rejected(session_factory, item_id, RejectionReason.REPOSITORY_NOT_ALLOWED)


async def test_daily_limit(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    limited = settings.model_copy(update={"daily_work_item_limit": 1})
    first = await _submit(session_factory, "k1")
    second = await _submit(session_factory, "k2")

    await _check(session_factory, limited, first)
    await _check(session_factory, limited, second)

    assert (await _item(session_factory, first)).status == WorkItemStatus.ACCEPTED
    await _assert_rejected(session_factory, second, RejectionReason.DAILY_LIMIT_REACHED)


async def test_open_pr_limit_counts_per_repository(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    async with session_factory() as session:
        await clients_repo.add_repository(
            session, client_id=CLIENT_ID, owner="acme", name="blog", default_base_branch="main"
        )
        await session.commit()
    limited = settings.model_copy(update={"open_prs_per_repo_limit": 1})
    first = await _submit(session_factory, "k1")
    second = await _submit(session_factory, "k2")
    other_repo = await _submit(
        session_factory, "k3", repository={"host": "github", "owner": "acme", "name": "blog"}
    )

    for item_id in (first, second, other_repo):
        await _check(session_factory, limited, item_id)

    assert (await _item(session_factory, first)).status == WorkItemStatus.ACCEPTED
    await _assert_rejected(session_factory, second, RejectionReason.OPEN_PR_LIMIT_REACHED)
    assert (await _item(session_factory, other_repo)).status == WorkItemStatus.ACCEPTED


async def test_finished_items_free_their_pull_request_slot(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    limited = settings.model_copy(update={"open_prs_per_repo_limit": 1})
    first = await _submit(session_factory, "k1")
    await _check(session_factory, limited, first)
    async with session_factory() as session:
        await session.execute(
            sa.text("UPDATE work_items SET status = 'MERGED' WHERE id = :id"), {"id": first}
        )
        await session.commit()

    second = await _submit(session_factory, "k2")
    await _check(session_factory, limited, second)

    assert (await _item(session_factory, second)).status == WorkItemStatus.ACCEPTED


async def test_items_from_earlier_days_do_not_count_toward_the_daily_limit(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    limited = settings.model_copy(update={"daily_work_item_limit": 1})
    old = await _submit(session_factory, "k1")
    await _check(session_factory, limited, old)
    async with session_factory() as session:
        await session.execute(
            sa.text("UPDATE work_items SET created_at = now() - interval '2 days' WHERE id = :id"),
            {"id": old},
        )
        await session.commit()

    fresh = await _submit(session_factory, "k2")
    await _check(session_factory, limited, fresh)

    assert (await _item(session_factory, fresh)).status == WorkItemStatus.ACCEPTED


async def test_approval_not_recorded(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    item_id = await _submit(session_factory, "k1")
    adapter = FakeAdapter(recorded=False, detail="Aegis has no such approval")

    await _check(session_factory, settings, item_id, adapter)

    await _assert_rejected(session_factory, item_id, RejectionReason.APPROVAL_NOT_RECORDED)
    assert (await _item(session_factory, item_id)).reason_detail == "Aegis has no such approval"


async def test_unreachable_client_writes_nothing_until_the_final_attempt(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    item_id = await _submit(session_factory, "k1")
    down = FakeAdapter(unavailable=True)

    with pytest.raises(ClientUnavailable):
        await _check(session_factory, settings, item_id, down)
    assert (await _item(session_factory, item_id)).status == WorkItemStatus.RECEIVED
    assert await _events(session_factory, item_id) == []

    await _check(session_factory, settings, item_id, down, final_attempt=True)
    await _assert_rejected(session_factory, item_id, RejectionReason.APPROVAL_UNVERIFIABLE)


async def test_checks_are_idempotent(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    item_id = await _submit(session_factory, "k1")
    adapter = FakeAdapter()

    assert await _check(session_factory, settings, item_id, adapter) is not None
    assert await _check(session_factory, settings, item_id, adapter) is None

    assert adapter.calls == 1
    assert len(await _events(session_factory, item_id)) == 1


async def test_unknown_item_is_skipped(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    assert await _check(session_factory, settings, uuid.uuid4()) is None


async def test_two_items_racing_for_the_last_daily_slot_accept_exactly_one(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    limited = settings.model_copy(update={"daily_work_item_limit": 1})
    first = await _submit(session_factory, "k1")
    second = await _submit(session_factory, "k2")
    # holding one check inside its transaction makes the two overlap if nothing serialises them
    gate = asyncio.Event()
    slow = FakeAdapter(gate=gate)
    checks = [
        asyncio.create_task(_check(session_factory, limited, first, slow)),
        asyncio.create_task(_check(session_factory, limited, second, slow)),
    ]
    await asyncio.wait_for(slow.entered.wait(), timeout=PATIENCE)
    for _ in range(200):  # the other check gets every chance to run into the first
        await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*checks)

    statuses = sorted([(await _item(session_factory, i)).status for i in (first, second)])
    assert statuses == [WorkItemStatus.ACCEPTED, WorkItemStatus.REJECTED]
    async with session_factory() as session:
        reasons = (
            await session.scalars(sa.text("SELECT reason FROM work_items WHERE reason IS NOT NULL"))
        ).all()
    assert list(reasons) == [RejectionReason.DAILY_LIMIT_REACHED]


async def test_checks_use_the_given_clock_for_the_day_boundary(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    limited = settings.model_copy(update={"daily_work_item_limit": 1})
    first = await _submit(session_factory, "k1")
    second = await _submit(session_factory, "k2")
    await _check(session_factory, limited, first)

    tomorrow = datetime.now(UTC) + timedelta(days=1)
    await run_checks(
        session_factory,
        work_item_id=second,
        adapter=FakeAdapter(),
        settings=limited,
        now=tomorrow,
    )

    assert (await _item(session_factory, second)).status == WorkItemStatus.ACCEPTED


async def test_a_slow_client_does_not_hold_up_another_items_intake(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    slow_item = await _submit(session_factory, "k1")
    fast_item = await _submit(session_factory, "k2")
    gate = asyncio.Event()
    slow = FakeAdapter(gate=gate)

    slow_check = asyncio.create_task(_check(session_factory, settings, slow_item, slow))
    await asyncio.wait_for(slow.entered.wait(), timeout=PATIENCE)
    # the slow approval check is blocked; if it held the intake lock this would wait for it until the timeout
    await asyncio.wait_for(_check(session_factory, settings, fast_item), timeout=PATIENCE)

    assert (await _item(session_factory, fast_item)).status == WorkItemStatus.ACCEPTED
    assert (await _item(session_factory, slow_item)).status == WorkItemStatus.RECEIVED
    gate.set()
    await slow_check
    assert (await _item(session_factory, slow_item)).status == WorkItemStatus.ACCEPTED


@pytest.mark.parametrize(
    "adapter",
    [FakeAdapter(recorded=False, detail="no such approval"), FakeAdapter(unavailable=True)],
    ids=["not recorded", "unreachable"],
)
async def test_a_failed_cheap_check_wins_over_the_approval_result(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    adapter: FakeAdapter,
) -> None:
    item_id = await _submit(session_factory, "k1", approver="bob@example.com", requester="bob@example.com")

    await _check(session_factory, settings, item_id, adapter, final_attempt=True)

    await _assert_rejected(session_factory, item_id, RejectionReason.APPROVER_IS_REQUESTER)


async def test_a_client_has_its_own_daily_limit_under_the_services(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    limited = settings.model_copy(
        update={"daily_work_item_limit_per_client": 1, "daily_work_item_limit": 100}
    )
    first = await _submit(session_factory, "k1")
    second = await _submit(session_factory, "k2")

    await _check(session_factory, limited, first)
    await _check(session_factory, limited, second)

    assert (await _item(session_factory, first)).status == WorkItemStatus.ACCEPTED
    await _assert_rejected(session_factory, second, RejectionReason.DAILY_LIMIT_REACHED)
    assert f"from client {CLIENT_ID}" in ((await _item(session_factory, second)).reason_detail or "")
