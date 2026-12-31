"""The approvals list (story 28): each with its fault and the solution in a line, filtered by
priority and fault; Suspected incidents are listed apart, on the incidents API."""

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.approval_service import one_line
from tests.helpers import auth_headers
from tests.test_approve_and_run import awaiting_approval, make_executor
from tests.test_requested_plans import solution


def test_the_summary_is_the_causes_first_sentence() -> None:
    assert one_line("The loader stalled on GL_JE_LINES. Then it timed out.") == (
        "The loader stalled on GL_JE_LINES."
    )
    long = "x" * 300
    assert one_line(long).endswith("…") and len(one_line(long)) == 160


# --- against PostgreSQL -----------------------------------------------------------------------


async def test_pending_approvals_show_their_fault_and_solution_and_filter(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await awaiting_approval(session_factory, make_executor(session_factory))
    await solution(session_factory, incident_id)  # "The loader stalled on GL_JE_LINES."
    headers = await auth_headers(db_client, "OnCall")

    async def listed(query: str = "") -> list[dict[str, object]]:
        resp = await db_client.get(f"/api/v1/approvals?state=pending{query}", headers=headers)
        assert resp.status_code == 200, resp.text
        data: list[dict[str, object]] = resp.json()["data"]
        return data

    [row] = await listed()
    assert (row["rule_id"], row["solution_summary"], row["solution_source"]) == (
        "F01",
        "The loader stalled on GL_JE_LINES.",
        "agent",
    )
    assert [r["id"] for r in await listed("&rule=F01")] == [row["id"]]
    assert await listed("&rule=unclassified") == []
    assert [r["id"] for r in await listed("&priority=medium")] == [row["id"]]
    assert await listed("&priority=LOW") == []

    suspected = await db_client.get("/api/v1/incidents?state=suspected", headers=headers)
    assert suspected.json()["data"] == []  # listed apart, and this one isn't Suspected
