"""Planning in a proposal, and a rejection's instruction (Aegis v2 B4), against PostgreSQL.

The model's three kinds of answer recorded on the decision and the timeline, the tier that only
tightens, `AWAITING_CODE_FIX` with its event and audit entry, the rounds a rejection with an
instruction starts, `GET /incidents/{id}/plans`, and `POST /approvals/{id}:reject` with an
`instruction`. Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import json
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.remediation import RemediationActivities
from app.ai.gateway import LLMGateway
from app.ai.models import no_model, stand_in
from app.ai.providers import StubProvider
from app.models.approval import Approval
from app.models.decision import ActionDecision
from app.models.incident_event import IncidentEvent
from app.workflows.types import (
    ApprovalDecision,
    PlanningStopRequest,
    ProposeRequest,
    ProposeResult,
)
from tests.fakes import OracleGate, run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import (
    audit_count,
    load_incident,
    raise_incident,
    set_mode,
    timeline_types,
)
from tests.test_approve_and_run import (  # noqa: F401  (the fixture)
    awaiting_approval,
    make_executor,
    signalled,
)
from tests.test_solution_investigation import anomaly

ASKER = "admin@aegis.test"


def reply(kind: str = "action_plan", **changes: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "cause": "The extraction failed on a transient error.",
        "kind": kind,
        "steps": [],
        "starting_plan_resolves_cause": "yes",
        "fit_score": 0.9,
        "tier": "approve",
        "reasoning": "The evidence shows the fault, on the entity the plan acts on.",
        "concerns": [],
    }
    if kind == "action_plan":
        found["steps"] = [{"code": "A01", "parameters": {"table": "STG_O2C_ORDERS"}}]
    elif kind == "code_change_needed":
        found["code_change"] = "OrderMapper.map must handle a null customer name (line 212)."
    else:
        found["no_plan_reason"] = "Two warnings and nothing failing: not enough to act on."
    return found | changes


def a08(service: str = "ui", **changes: Any) -> dict[str, Any]:
    return reply(steps=[{"code": "A08", "parameters": {"service": service}}], **changes)


def provider(*answers: dict[str, Any]) -> StubProvider:
    return StubProvider(replies=list(answers))


def model(stub: StubProvider) -> LLMGateway:
    return LLMGateway(stand_in().config, provider=stub)


async def propose(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    llm: LLMGateway,
    seq: int = 1,
    **changes: Any,
) -> ProposeResult:
    activities = RemediationActivities(session_factory, OracleGate().gate, llm=llm)
    result: ProposeResult = await run_activity(
        activities.propose_action,
        ProposeRequest(incident_id=incident_id, decision_seq=seq, planning_v2=True, **changes),
    )
    return result


async def decisions(session_factory: async_sessionmaker[AsyncSession]) -> list[ActionDecision]:
    async with session_factory() as session:
        rows = await session.execute(
            select(ActionDecision)
            .where(ActionDecision.phase == "proposal")
            .order_by(ActionDecision.decision_seq)
        )
        return list(rows.scalars())


async def events(
    session_factory: async_sessionmaker[AsyncSession], event_type: str
) -> list[IncidentEvent]:
    async with session_factory() as session:
        rows = await session.execute(
            select(IncidentEvent)
            .where(IncidentEvent.type == event_type)
            .order_by(IncidentEvent.seq)
        )
        return list(rows.scalars())


# --- a known fault: the rule's plan is the starting point, and is scored ----------------------


async def test_a_known_faults_own_plan_that_fits_keeps_the_faults_tier(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory)  # F01, tier auto
    stub = provider(reply(fit_score=0.912, tier="auto"))

    result = await propose(session_factory, incident_id, model(stub))

    assert (result.outcome, result.check, result.reason, result.plan_kind) == (
        "NEEDS_APPROVAL",
        7,
        "supervised_auto_tier",
        "action_plan",
    )
    [decision] = await decisions(session_factory)
    assert (decision.plan_kind, decision.round, decision.instruction) == ("action_plan", 1, None)
    assert (decision.fit_score, decision.tier, decision.action_code) == (0.91, "auto", "A01")
    assert decision.fit is not None and decision.fit["verdict"] == "fits"
    assert decision.plan is not None and decision.plan[0]["parameters"] == {
        "table": "STG_O2C_ORDERS"
    }
    [proposed] = await events(session_factory, "PLAN_PROPOSED")
    assert proposed.data["round"] == 1 and proposed.data["fit_score"] == 0.91
    # The model saw the rule's plan as its starting point, and one call was made.
    assert len(stub.requests) == 1
    header = next(
        m["content"]
        for m in stub.requests[0].messages
        if m["content"].startswith("Incident, starting plan")
    )
    assert '"A01"' in header and "STG_O2C_ORDERS" in header


async def test_a_plan_the_model_says_does_not_fit_waits_for_a_person_even_when_autonomous(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)
    doubt = reply(fit_score=0.3, tier="auto", concerns=["The evidence shows ORA-00054, not a 502"])

    result = await propose(session_factory, incident_id, model(provider(doubt)))

    assert (result.outcome, result.check) == ("NEEDS_APPROVAL", 8)
    [decision] = await decisions(session_factory)
    assert (decision.fit_score, decision.tier) == (0.3, "approve")
    assert decision.fit is not None and decision.fit["verdict"] == "doubtful"


async def test_another_plan_for_a_known_fault_is_at_least_approve_whatever_the_model_says(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)
    other = reply(steps=[{"code": "A03", "parameters": {"table": "STG_O2C_ORDERS"}}], tier="auto")

    result = await propose(session_factory, incident_id, model(provider(other)))

    assert (result.outcome, result.check) == ("NEEDS_APPROVAL", 8)  # not RUN: it is not F01's plan
    [decision] = await decisions(session_factory)
    assert (decision.action_code, decision.tier) == ("A03", "approve")


async def test_the_model_can_only_tighten_the_tier(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, incident_id, model(provider(reply(tier="human"))))

    assert (result.outcome, result.reason) == ("NO_ACTION", "manual_tier")
    [decision] = await decisions(session_factory)
    assert decision.tier == "human"


async def test_a_known_fault_without_a_model_is_proposed_as_before_but_unscored(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, incident_id, LLMGateway(no_model("none linked")))

    assert (result.outcome, result.check, result.plan_kind) == ("RUN", 10, "action_plan")
    [decision] = await decisions(session_factory)
    assert decision.fit == {"checked": False, "skipped": "no_model"}
    assert (decision.fit_score, decision.round) == (None, 1)


# --- a new anomaly: any catalog action whose parameters can be filled -------------------------


async def test_a_new_anomaly_gets_a_valid_plan_that_a_person_approves(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(
        session_factory, **anomaly(entity="ui", summary="The edge cannot reach the ui container")
    )

    result = await propose(session_factory, incident_id, model(provider(a08("ui", tier="auto"))))

    # Tier approve, not the anomaly's investigate (which no approval releases, check 9).
    assert (result.outcome, result.check, result.next_step) == (
        "NEEDS_APPROVAL",
        8,
        "request_approval",
    )
    [decision] = await decisions(session_factory)
    assert (decision.action_code, decision.tier) == ("A08", "approve")
    assert decision.plan is not None
    assert decision.plan[0]["preview"] == "Restart the ui service"
    assert decision.input is not None and decision.input["tier"] == "approve"


async def test_a_new_anomaly_plan_outside_the_catalog_proposes_nothing(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    bad = reply(steps=[{"code": "A99", "parameters": {}}])

    result = await propose(session_factory, incident_id, model(provider(bad, bad)))

    assert (result.outcome, result.plan_kind, result.wait) == ("NO_ACTION", "no_plan", None)
    [decision] = await decisions(session_factory)
    assert decision.fit == {"checked": False, "skipped": "invalid"}


async def test_the_model_is_offered_only_the_allowed_actions(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    from sqlalchemy import text

    async with session_factory() as session:
        await session.execute(
            text(
                "UPDATE agent_controls SET allow_list = ARRAY['A01','A05']::varchar(16)[] "
                "WHERE agent_id = (SELECT id FROM agents WHERE key = 'planning')"
            )
        )
        await session.commit()
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    stub = provider(reply("no_plan"))

    await propose(session_factory, incident_id, model(stub))

    header = next(
        m["content"]
        for m in stub.requests[0].messages
        if m["content"].startswith("Incident, starting plan")
    )
    offered = {a["code"] for a in json.loads(header.split("\n", 1)[1])["catalog"]}
    assert offered == {"A01", "A05"}


# --- code change needed -----------------------------------------------------------------------


async def test_a_code_change_needed_waits_for_people_with_its_event_audit_and_note(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())

    result = await propose(
        session_factory, incident_id, model(provider(reply("code_change_needed", tier="human")))
    )

    assert (result.outcome, result.reason, result.plan_kind) == (
        "NO_ACTION",
        "code_change_needed",
        "code_change_needed",
    )
    assert (result.wait, result.next_step) == ("people", "none")
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("AWAITING_CODE_FIX", "no_automatic_action")
    [decision] = await decisions(session_factory)
    assert decision.plan_kind == "code_change_needed" and decision.plan is None
    assert decision.code_change == "OrderMapper.map must handle a null customer name (line 212)."
    assert (decision.action_code, decision.fit_score) == (None, 0.9)
    [entry] = await events(session_factory, "CODE_CHANGE_NEEDED")
    assert entry.data["code_change"].startswith("OrderMapper.map") and entry.data["round"] == 1
    assert await audit_count(session_factory, "CODE_CHANGE_NEEDED") == 1


async def test_a_code_change_event_is_a_notification_of_kind_code_fix_needed(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    from app.models.incident import Incident
    from app.notifications.poller import Notifier

    incident_id, _ = await raise_incident(session_factory, **anomaly())
    await propose(session_factory, incident_id, model(provider(reply("code_change_needed"))))
    [event] = await events(session_factory, "CODE_CHANGE_NEEDED")
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        notice = await Notifier._notice(session, event, incident)
    assert notice.kind == "code_fix_needed"
    assert notice.reason is not None and notice.reason.startswith("OrderMapper.map")

    from app.notifications.message import email_text, headline, teams_payload

    assert headline(notice).startswith("Code change needed: ")
    assert "OrderMapper.map" in email_text(notice, None)
    assert "OrderMapper.map" in str(teams_payload(notice, None))


# --- no plan ----------------------------------------------------------------------------------


async def test_no_plan_is_recorded_with_its_reason_and_the_incident_is_only_logged(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())

    result = await propose(session_factory, incident_id, model(provider(reply("no_plan"))))

    assert (result.outcome, result.reason, result.plan_kind, result.wait) == (
        "NO_ACTION",
        "no_plan",
        "no_plan",
        None,
    )
    assert (await load_incident(session_factory, incident_id)).status == "LOGGED_ONLY"
    [decision] = await decisions(session_factory)
    assert decision.no_plan_reason and decision.no_plan_reason.startswith("Two warnings")
    [entry] = await events(session_factory, "NO_PLAN")
    assert entry.data["reason"] == decision.no_plan_reason


async def test_a_model_that_times_out_gives_no_plan_with_a_reason_never_a_blank_one(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    monkeypatch.setattr("app.remediation.planning.planning_budget", lambda: 0.2)

    result = await propose(session_factory, incident_id, model(provider(reply("action_plan"))))

    assert (result.outcome, result.plan_kind) == ("NO_ACTION", "no_plan")
    [decision] = await decisions(session_factory)
    assert decision.fit == {"checked": False, "skipped": "timeout"}
    assert decision.no_plan_reason == "Planning timed out after 0.2 s"
    [entry] = await events(session_factory, "NO_PLAN")
    assert entry.data["reason"] == "Planning timed out after 0.2 s"


# --- rounds: a rejection's instruction --------------------------------------------------------


async def test_a_replan_answers_the_instruction_and_records_its_round(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **anomaly(entity="edge"))
    await propose(session_factory, incident_id, model(provider(a08("ui"))))

    stub = provider(a08("edge", tier="auto"))
    result = await propose(
        session_factory,
        incident_id,
        model(stub),
        seq=2,
        round=2,
        instruction="The ui is fine, restart the edge service instead.",
        requested_by=ASKER,
        reason="Rejected",
        caused_by="replan",
    )

    # A person asked for it: tier approve, and they can't approve it themselves (G30).
    assert (result.outcome, result.check, result.next_step) == (
        "NEEDS_APPROVAL",
        8,
        "request_approval",
    )
    first, second = await decisions(session_factory)
    assert (first.round, first.instruction) == (1, None)
    assert (second.round, second.instruction) == (
        2,
        "The ui is fine, restart the edge service instead.",
    )
    assert (second.requested_by, second.tier, second.plan_kind) == (ASKER, "approve", "action_plan")
    assert second.plan is not None and second.plan[0]["parameters"] == {"service": "edge"}

    [asked] = await events(session_factory, "REPLAN_REQUESTED")
    assert (asked.actor, asked.data["round"], asked.data["instruction"]) == (
        ASKER,
        2,
        "The ui is fine, restart the edge service instead.",
    )
    assert [e.data["round"] for e in await events(session_factory, "PLAN_PROPOSED")] == [1, 2]
    assert "PLAN_REQUESTED" not in await timeline_types(session_factory, incident_id)

    # The instruction is quoted as data, and the first plan is shown as an earlier round.
    messages = stub.requests[0].messages
    quoted = [m["content"] for m in messages if "<<<DATA" in m["content"]]
    assert any("the person's instruction" in q and "restart the edge" in q for q in quoted)
    header = next(m["content"] for m in messages if m["content"].startswith("Incident,"))
    assert '"earlier_rounds"' in header and '"service": "ui"' in header
    assert "restart the edge" not in messages[1]["content"]


@pytest.mark.parametrize("answered_tier", ["auto", "approve", "human"])
@pytest.mark.parametrize("plan", ["the_faults_own", "another"])
async def test_a_replan_is_never_looser_than_approve_whatever_the_model_answers(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    plan: str,
    answered_tier: str,
) -> None:
    # The worst case: an autonomous environment, a known fault whose own tier is auto, and a
    # model that answers tier `auto` for a re-plan that is the fault's own plan again.
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)  # F01, tier auto
    await propose(session_factory, incident_id, model(provider(reply(tier="auto"))))
    again = (
        reply(tier=answered_tier)
        if plan == "the_faults_own"
        else reply(
            steps=[{"code": "A03", "parameters": {"table": "STG_O2C_ORDERS"}}], tier=answered_tier
        )
    )

    result = await propose(
        session_factory,
        incident_id,
        model(provider(again)),
        seq=2,
        round=2,
        instruction="Try that again, I fixed the lock.",
        requested_by=ASKER,
        reason="Rejected",
        caused_by="replan",
    )

    second = (await decisions(session_factory))[1]
    assert second.round == 2 and second.plan_kind == "action_plan"
    # Stored and gated at approve or stricter: never `auto`.
    assert second.tier == ("human" if answered_tier == "human" else "approve")
    assert second.input is not None and second.input["tier"] == second.tier
    assert result.outcome != "RUN"


async def test_a_replan_the_model_cannot_make_goes_back_to_the_people(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    await propose(session_factory, incident_id, model(provider(a08("ui"))))

    result = await propose(
        session_factory,
        incident_id,
        LLMGateway(no_model("none linked")),
        seq=2,
        round=2,
        instruction="Restart the edge instead",
        requested_by=ASKER,
        caused_by="replan",
    )

    assert (result.outcome, result.plan_kind, result.wait) == ("NO_ACTION", "no_plan", "people")
    second = (await decisions(session_factory))[1]
    assert second.no_plan_reason and "could not plan again" in second.no_plan_reason


async def test_a_replan_may_conclude_a_code_change_is_needed(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    await propose(session_factory, incident_id, model(provider(a08("ui"))))

    result = await propose(
        session_factory,
        incident_id,
        model(provider(reply("code_change_needed"))),
        seq=2,
        round=2,
        instruction="This is a bug in the mapper; no restart will help",
        requested_by=ASKER,
        caused_by="replan",
    )

    assert (result.plan_kind, result.wait) == ("code_change_needed", "people")
    assert (await load_incident(session_factory, incident_id)).status == "AWAITING_CODE_FIX"


async def test_the_planning_stop_is_recorded_once(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    activities = RemediationActivities(session_factory, OracleGate().gate)
    request = PlanningStopRequest(
        incident_id=incident_id, round=3, actor=ASKER, instruction="Try the loader instead"
    )
    for _ in range(2):  # a retried activity writes nothing twice
        await run_activity(activities.planning_rounds_exhausted, request)

    [entry] = await events(session_factory, "PLANNING_ROUNDS_EXHAUSTED")
    assert entry.data["round"] == 3 and entry.data["max_rounds"] == 3
    assert entry.data["instruction"] == "Try the loader instead"
    assert await audit_count(session_factory, "PLANNING_ROUNDS_EXHAUSTED") == 1


async def test_a_decision_recorded_again_gives_the_same_answer(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    stub = provider(reply("code_change_needed"))
    first = await propose(session_factory, incident_id, model(stub))
    again = await propose(session_factory, incident_id, model(stub))  # a retried activity
    assert again == first and again.wait == "people" and len(stub.requests) == 1


# --- the plans API ----------------------------------------------------------------------------


async def test_the_plans_of_all_rounds_are_read_oldest_first(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory, **anomaly(entity="edge"))
    await propose(session_factory, incident_id, model(provider(a08("ui", fit_score=0.8))))
    await propose(
        session_factory,
        incident_id,
        model(provider(reply("code_change_needed"))),
        seq=2,
        round=2,
        instruction="It is a bug",
        requested_by=ASKER,
        caused_by="replan",
    )
    headers = await auth_headers(db_client)

    resp = await db_client.get(f"/api/v1/incidents/{incident_id}/plans", headers=headers)

    assert resp.status_code == 200, resp.text
    first, second = resp.json()["data"]
    assert [first["round"], second["round"]] == [1, 2]
    assert (first["plan_kind"], first["fit_score"], first["tier"], first["instruction"]) == (
        "action_plan",
        0.8,
        "approve",
        None,
    )
    assert first["steps"][0]["code"] == "A08"
    assert first["steps"][0]["parameters"] == {"service": "ui"}
    assert first["steps"][0]["preview"] == "Restart the ui service"
    assert first["code_change"] is None and first["no_plan_reason"] is None
    assert (second["plan_kind"], second["steps"], second["instruction"]) == (
        "code_change_needed",
        [],
        "It is a bug",
    )
    assert second["code_change"].startswith("OrderMapper.map") and second["created_at"]

    decisions_resp = await db_client.get(
        f"/api/v1/incidents/{incident_id}/decisions", headers=headers
    )
    assert [d["round"] for d in decisions_resp.json()["data"]] == [1, 2]
    missing = await db_client.get(f"/api/v1/incidents/{uuid.uuid4()}/plans", headers=headers)
    assert missing.status_code == 404


async def test_a_decision_from_before_planning_v2_reads_as_an_action_plan(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    from tests.test_plan_fit import propose as old_propose

    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory)
    await old_propose(session_factory, LLMGateway(no_model("none")), incident_id)  # not v2

    resp = await db_client.get(
        f"/api/v1/incidents/{incident_id}/plans", headers=await auth_headers(db_client)
    )
    [only] = resp.json()["data"]
    assert (only["round"], only["plan_kind"], only["steps"][0]["code"]) == (1, "action_plan", "A01")
    assert (await events(session_factory, "PLAN_PROPOSED")) == []  # the earlier path is unchanged


# --- reject with an instruction ---------------------------------------------------------------


async def test_reject_takes_an_optional_instruction_and_keeps_the_reason_working(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],  # noqa: F811
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    assert prepared.approval is not None
    url = f"/api/v1/approvals/{prepared.approval.approval_id}:reject"
    headers = await auth_headers(db_client, "SecOps")

    nothing = await db_client.post(url, json={}, headers=headers)
    assert nothing.status_code == 422
    short = await db_client.post(url, json={"reason": "no"}, headers=headers)
    assert short.status_code == 422
    tiny = await db_client.post(url, json={"instruction": "x"}, headers=headers)
    assert tiny.status_code == 422
    assert signalled == []

    rejected = await db_client.post(
        url,
        json={
            "reason": "Not the right fix",
            "instruction": "  Run an initial load of the table instead  ",
        },
        headers=headers,
    )

    assert rejected.status_code == 200, rejected.text
    approval = rejected.json()["data"]["approval"]
    assert approval["state"] == "rejected"
    assert approval["decision_reason"] == "Not the right fix"
    assert approval["decision_instruction"] == "Run an initial load of the table instead"
    [(_, decision)] = signalled
    assert (decision.approve, decision.reason, decision.instruction) == (
        False,
        "Not the right fix",
        "Run an initial load of the table instead",
    )
    async with session_factory() as session:
        row = await session.get(Approval, uuid.UUID(prepared.approval.approval_id))
    assert row is not None and row.decision_instruction == approval["decision_instruction"]
    [decided] = await events(session_factory, "APPROVAL_DECIDED")
    assert decided.data["instruction"] == "Run an initial load of the table instead"
    assert await audit_count(session_factory, "ACTION_REJECTED") == 1


async def test_an_instruction_alone_stands_as_the_reason(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],  # noqa: F811
) -> None:
    _, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    assert prepared.approval is not None

    rejected = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:reject",
        json={"instruction": "Run an initial load of the table instead"},
        headers=await auth_headers(db_client, "SecOps"),
    )

    assert rejected.status_code == 200, rejected.text
    [(_, decision)] = signalled
    assert decision.reason.startswith("Rejected with an instruction for Planning: Run an initial")
    assert decision.instruction == "Run an initial load of the table instead"


async def test_a_rejection_without_an_instruction_records_none(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],  # noqa: F811
) -> None:
    _, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    assert prepared.approval is not None
    rejected = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:reject",
        json={"reason": "Batch window is closing"},
        headers=await auth_headers(db_client, "SecOps"),
    )
    assert rejected.json()["data"]["approval"]["decision_instruction"] is None
    [(_, decision)] = signalled
    assert decision.instruction == ""


async def test_approving_ignores_an_instruction(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],  # noqa: F811
) -> None:
    _, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    assert prepared.approval is not None
    approved = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:approve",
        json={"reason": "Checked", "instruction": "Do something else"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["data"]["approval"]["decision_instruction"] is None
    assert signalled[0][1].instruction == ""


@pytest.mark.parametrize("kind", ["action_plan", "code_change_needed", "no_plan"])
def test_the_reply_helper_builds_valid_answers(kind: str) -> None:
    from jsonschema import Draft202012Validator

    from app.remediation.planning import PLAN_SCHEMA

    assert not list(Draft202012Validator(PLAN_SCHEMA).iter_errors(reply(kind)))
