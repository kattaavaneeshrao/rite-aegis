"""DbStepSink: step log rows and `step` outbox events; llm_client_from_settings audience wiring."""

from __future__ import annotations

import uuid

import httpx
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.gateway import llm_client_from_settings
from aegis_sdlc.ai.runtime import DbStepSink, StepEntry
from aegis_sdlc.ai.step_events import SUMMARY_CHARS
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.security.jws import verify_token
from aegis_sdlc.security.keys import LocalKeySigner, public_jwks
from aegis_sdlc.services.intake import submit
from aegis_sdlc.services.step_log import verify_chain
from tests.support import CLIENT_ID, valid_request

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


def _entry(
    kind: StepKind = StepKind.TOOL_CALL,
    decision: str = "ok",
    rationale: str = "read a file",
    inp: dict[str, JsonValue] | None = None,
) -> StepEntry:
    return StepEntry(
        kind=kind,
        decision=decision,
        rationale=rationale,
        input={"step": 3, "tool": "read_file"} if inp is None else inp,
        output={"secret_output": "TOOL-OUTPUT-BODY"},
    )


async def _item(factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with factory() as session, session.begin():
        result = await submit(
            session,
            client_id=CLIENT_ID,
            idempotency_key=str(uuid.uuid4()),
            request=WorkItemRequest.model_validate(valid_request()),
        )
        item: WorkItem = result.item
        return item.id


async def _datas(session: AsyncSession, item_id: uuid.UUID) -> list[dict[str, JsonValue]]:
    rows = await session.execute(
        sa.text(
            "SELECT payload FROM work_item_events WHERE work_item_id = :i AND type = 'step' ORDER BY event_id"
        ),
        {"i": item_id},
    )
    out: list[dict[str, JsonValue]] = []
    for r in rows:
        data = r.payload["data"]
        assert isinstance(data, dict)
        out.append(data)
    return out


async def _log_count(session: AsyncSession, item_id: uuid.UUID) -> int:
    """Rows written by the sink (intake writes its own rows for the item, stage `intake`)."""
    count = await session.scalar(
        sa.text("SELECT count(*) FROM step_log WHERE work_item_id = :i AND stage <> 'intake'"), {"i": item_id}
    )
    return int(count or 0)


async def test_tool_step_writes_log_row_and_step_event(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    item_id = await _item(session_factory)
    await DbStepSink(session_factory, item_id, "coder", 1).record(_entry())

    assert await _log_count(db_session, item_id) == 1
    row = (
        await db_session.execute(
            sa.text("SELECT payload FROM work_item_events WHERE work_item_id = :i AND type = 'step'"),
            {"i": item_id},
        )
    ).one()
    assert row.payload["type"] == "step"
    assert row.payload["work_item_id"] == str(item_id)
    assert row.payload["data"] == {
        "stage": "coder",
        "step": 3,
        "tool": "read_file",
        "outcome": "ok",
        "summary": "read a file",
    }
    assert "TOOL-OUTPUT-BODY" not in str(row.payload)
    assert await verify_chain(db_session) == (True, None)


async def test_events_off_writes_log_only(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    item_id = await _item(session_factory)
    await DbStepSink(session_factory, item_id, "qa", 0, events=False).record(_entry())
    assert await _log_count(db_session, item_id) == 1
    assert await _datas(db_session, item_id) == []


async def test_unworthy_entry_logs_but_emits_nothing(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    item_id = await _item(session_factory)
    sink = DbStepSink(session_factory, item_id, "planner", 0)
    await sink.record(_entry(StepKind.TOOL_CALL, "weird-outcome"))
    await sink.record(_entry(StepKind.MODEL_CALL, "other"))
    assert await _log_count(db_session, item_id) == 2
    assert await _datas(db_session, item_id) == []


async def test_stage_and_llm_entries_emit(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    item_id = await _item(session_factory)
    sink = DbStepSink(session_factory, item_id, "reviewer", 2)
    await sink.record(_entry(StepKind.DECISION, "stage_done", "all good", {}))
    await sink.record(_entry(StepKind.MODEL_CALL, "llm_error", "boom", {"step": "bad"}))
    datas = await _datas(db_session, item_id)
    by_outcome = {str(d["outcome"]): d for d in datas}
    assert by_outcome["done"] == {
        "stage": "reviewer",
        "step": 0,
        "tool": None,
        "outcome": "done",
        "summary": "all good",
    }
    assert by_outcome["llm_error"] == {
        "stage": "reviewer",
        "step": 0,
        "tool": None,
        "outcome": "llm_error",
        "summary": "boom",
    }


async def test_summary_is_redacted_flattened_and_cut(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    item_id = await _item(session_factory)
    token = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    text = f"line one\n\n  line   two {token} " + "x" * 500
    await DbStepSink(session_factory, item_id, "coder", 1).record(_entry(rationale=text))
    summary = (await _datas(db_session, item_id))[0]["summary"]
    assert isinstance(summary, str)
    assert len(summary) <= SUMMARY_CHARS
    assert "\n" not in summary and "  " not in summary
    assert token not in summary


async def test_unknown_work_item_is_rejected_atomically(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    ghost = uuid.uuid4()
    with pytest.raises(sa.exc.IntegrityError):
        await DbStepSink(session_factory, ghost, "coder", 1).record(_entry())
    assert await _log_count(db_session, ghost) == 0
    assert await _datas(db_session, ghost) == []


async def test_events_follow_call_order(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], db_session: AsyncSession
) -> None:
    item_id = await _item(session_factory)
    sink = DbStepSink(session_factory, item_id, "coder", 1)
    for n in range(3):
        await sink.record(_entry(inp={"step": n, "tool": "t"}))
    assert [d["step"] for d in await _datas(db_session, item_id)] == [0, 1, 2]
    assert await _log_count(db_session, item_id) == 3


def test_llm_client_from_settings_wires_audience_and_limits(
    settings: Settings, signer: LocalKeySigner
) -> None:
    s = settings.model_copy(
        update={
            "aegis_audience": "aegis-prod",
            "service_id": "sdlc-x",
            "llm_max_retries": 4,
            "llm_max_output_tokens": 1024,
            "aegis_base_url": "http://aegis.example/",
        }
    )
    client = llm_client_from_settings(s, signer)
    assert client._audience == "aegis-prod"
    assert client._service_id == "sdlc-x"
    assert client._retries == 4
    assert client._max_tokens == 1024
    assert client._base_url == "http://aegis.example"


async def test_llm_client_from_settings_token_audience_on_wire(
    settings: Settings, signer: LocalKeySigner
) -> None:
    s = settings.model_copy(update={"aegis_audience": "aegis-prod", "service_id": "sdlc-x"})
    client = llm_client_from_settings(s, signer)
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {"structured": {}, "model_alias": "a", "latency_ms": 1, "usage": {}, "run_id": "r"},
                "error": None,
            },
        )

    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await client.complete("sdlc_coder", [], {}, incident_id=None, timeout_s=5)
    token = seen[0].headers["authorization"].removeprefix("Bearer ")
    claims = verify_token(
        token,
        public_jwks(signer),
        expected_iss="sdlc-x",
        expected_aud="aegis-prod",
        body=seen[0].content,
        max_lifetime=300,
        skew=30,
    )
    assert claims["aud"] == "aegis-prod"


def test_default_audience_is_aegis(settings: Settings, signer: LocalKeySigner) -> None:
    assert llm_client_from_settings(settings, signer)._audience == "aegis"
