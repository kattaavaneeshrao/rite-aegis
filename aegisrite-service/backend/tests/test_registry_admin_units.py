"""Parts of editing and deleting applications that need no database: the filter that hides
soft-deleted ones, and stopping the workflows of a deleted scope."""

from typing import Any

import pytest
from sqlalchemy import Select, select
from sqlalchemy.dialects import postgresql
from temporalio.service import RPCError, RPCStatusCode

import app.core.core_client as core_client
from app.models import soft_delete
from app.models.incident import Incident
from app.models.llm_call import LlmCall
from app.models.product import Environment, Product
from app.services import registry_admin


def sql(statement: Select[Any]) -> str:
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    return str(statement.options(*soft_delete._options()).compile(dialect=dialect))


def test_products_and_environments_hide_deleted_rows() -> None:
    assert "products.deleted_at IS NULL" in sql(select(Product))
    joined = sql(select(Environment.key).join(Product, Product.id == Environment.product_id))
    assert "environments.deleted_at IS NULL" in joined and "products.deleted_at IS NULL" in joined


def test_rows_that_name_a_deleted_product_or_environment_are_hidden() -> None:
    incidents = sql(select(Incident.id))
    assert "incidents.product NOT IN (SELECT products.key" in incidents
    assert (
        "(incidents.product, incidents.environment) NOT IN (SELECT products.key, environments.key"
        in incidents
    )
    # a global row, with no product, is never hidden by NULL NOT IN (...)
    assert "incidents.product IS NULL OR" in incidents
    # a table with a product but no environment gets only the product test
    calls = sql(select(LlmCall.id))
    assert "llm_calls.product NOT IN" in calls and "environment" not in calls


def test_every_table_that_names_a_product_by_key_is_filtered() -> None:
    names = {cls.__tablename__ for cls in soft_delete.keyed_models()}
    assert {
        "incidents",
        "approvals",
        "action_runs",
        "fix_records",
        "signal_lines",
        "llm_calls",
    } <= names
    assert not names & {"products", "environments", "audit_blocks"}


class _Handle:
    def __init__(self, outcome: Exception | None) -> None:
        self.outcome = outcome

    async def terminate(self, *, reason: str) -> None:
        if self.outcome:
            raise self.outcome


class _Client:
    def __init__(self, outcomes: dict[str, Exception | None]) -> None:
        self.outcomes = outcomes

    def get_workflow_handle(self, workflow_id: str) -> _Handle:
        return _Handle(self.outcomes[workflow_id])


async def test_workflows_are_stopped_and_ended_ones_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcomes: dict[str, Exception | None] = {
        "incident:A:E:U01:x": None,
        "approval:1": RPCError("workflow already completed", RPCStatusCode.NOT_FOUND, b""),
        "incident:A:E:U01:y": RPCError("busy", RPCStatusCode.UNAVAILABLE, b""),
    }

    async def client() -> _Client:
        return _Client(outcomes)

    monkeypatch.setattr(core_client, "get_core_client", client)
    assert await registry_admin.stop_workflows(list(outcomes), "A deleted") == (1, 1)


async def test_nothing_is_stopped_when_core_is_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    async def down() -> None:
        raise OSError("connection refused")

    monkeypatch.setattr(core_client, "get_core_client", down)
    assert await registry_admin.stop_workflows(["a", "b"], "x") == (0, 2)
    assert await registry_admin.stop_workflows([], "x") == (0, 0)


def test_a_failed_stop_is_said_in_the_answer() -> None:
    done = registry_admin.Deleted(kind="kept_as_history", key="A", incidents=2, workflows=["w"])
    answer = registry_admin.describe(done, (0, 1))
    assert answer["workflows_stopped"] == 0 and answer["incidents_kept"] == 2
    assert "could not be stopped" in answer["notes"][-1]
