"""`contracts/sdlc-service.v1.yaml` is valid OpenAPI 3.1 and says what the code does."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml
from openapi_spec_validator import validate
from pydantic import BaseModel

from aegis_sdlc.api.envelope import ErrorDetail
from aegis_sdlc.core.domain import EventType, RejectionReason, WorkItemStatus
from aegis_sdlc.integrations.clients.aegis import AegisApprovalData
from aegis_sdlc.schemas import event_data
from aegis_sdlc.schemas.events import ClientReference, EventEnvelope
from aegis_sdlc.schemas.incidents import (
    AuditEntryResponse,
    AuditLedgerPage,
    ClosureRequest,
    SubLedgerResponse,
)
from aegis_sdlc.schemas.repositories import (
    AppProfileRequest,
    CheckOutcome,
    CheckRepositoryRequest,
    CheckRepositoryResponse,
    RegisterRepositoryRequest,
    RegisterRepositoryResponse,
    RemoveRepositoryRequest,
    RemoveRepositoryResponse,
    RepositoryCheckResult,
)
from aegis_sdlc.schemas.work_items import (
    AnswerRequest,
    CancelRequest,
    ChangesRequestedRequest,
    EnvironmentResolvedRequest,
    QuestionResponse,
    RepositoryRef,
    RevertRequest,
    ScreenshotResponse,
    StepResponse,
    WorkItemRequest,
    WorkItemResponse,
)

CONTRACTS_DIR = Path(
    os.environ.get("SDLC_CONTRACTS_DIR") or Path(__file__).resolve().parents[2] / "contracts"
)
CONTRACT = CONTRACTS_DIR / "sdlc-service.v1.yaml"
MODELS: list[type[BaseModel]] = [
    WorkItemRequest,
    RepositoryRef,
    AppProfileRequest,
    RegisterRepositoryRequest,
    CheckRepositoryRequest,
    RemoveRepositoryRequest,
    RepositoryCheckResult,
    CheckOutcome,
    CheckRepositoryResponse,
    RegisterRepositoryResponse,
    RemoveRepositoryResponse,
    WorkItemResponse,
    EventEnvelope,
    ClientReference,
    ErrorDetail,
    AegisApprovalData,
    AnswerRequest,
    CancelRequest,
    ChangesRequestedRequest,
    EnvironmentResolvedRequest,
    RevertRequest,
    QuestionResponse,
    StepResponse,
    ScreenshotResponse,
    AuditEntryResponse,
    AuditLedgerPage,
    SubLedgerResponse,
    ClosureRequest,
    *event_data.EVENT_DATA.values(),
]


@pytest.fixture(scope="module")
def contract() -> dict[str, Any]:
    document = yaml.safe_load(CONTRACT.read_text())
    assert isinstance(document, dict)
    return document


def test_contract_is_valid_openapi_3_1(contract: dict[str, Any]) -> None:
    assert contract["openapi"].startswith("3.1")
    validate(contract)


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_schema_matches_the_pydantic_model(contract: dict[str, Any], model: type[BaseModel]) -> None:
    generated = model.model_json_schema(ref_template="#/components/schemas/{model}")
    generated.pop("$defs", None)
    assert contract["components"]["schemas"][model.__name__] == generated


def test_shared_definitions_match_too(contract: dict[str, Any]) -> None:
    schemas = contract["components"]["schemas"]
    for model in MODELS:
        defs = model.model_json_schema(ref_template="#/components/schemas/{model}").get("$defs", {})
        for name, definition in defs.items():
            assert schemas[name] == definition, name


def test_enums_in_the_contract_are_the_domain_enums(contract: dict[str, Any]) -> None:
    schemas = contract["components"]["schemas"]
    assert schemas["WorkItemStatus"]["enum"] == [s.value for s in WorkItemStatus]
    assert schemas["EventType"]["enum"] == [t.value for t in EventType]


def test_every_rejection_reason_is_documented(contract: dict[str, Any]) -> None:
    text = CONTRACT.read_text()
    for reason in RejectionReason:
        assert reason.value in text, reason


def test_contract_covers_both_directions(contract: dict[str, Any]) -> None:
    assert {
        "/v1/work-items",
        "/v1/work-items/{work_item_id}",
        "/v1/work-items/{work_item_id}/events",
        "/v1/events",
        "/v1/work-items/{work_item_id}/answers",
        "/v1/work-items/{work_item_id}/cancel",
        "/v1/work-items/{work_item_id}/changes-requested",
        "/v1/work-items/{work_item_id}/environment-resolved",
        "/v1/work-items/{work_item_id}/steps",
        "/v1/work-items/{work_item_id}/questions",
        "/v1/incidents/{incident_key}/audit-ledger",
        "/v1/incidents/{incident_key}/sub-ledger",
        "/v1/incidents/{incident_key}/closure",
        "/v1/repositories/register",
        "/v1/repositories/check",
        "/v1/repositories/remove",
    } <= set(contract["paths"])
    assert "/api/v1/sdlc/approvals/{approval_id}" in contract["paths"]
    assert "workItemEvent" in contract["webhooks"]


def test_every_event_type_has_a_documented_data_schema(contract: dict[str, Any]) -> None:
    schemas = contract["components"]["schemas"]
    text = CONTRACT.read_text()
    for event_type, model in event_data.EVENT_DATA.items():
        assert model.__name__ in schemas
        assert f"| `{event_type.value}` | `{model.__name__}` |" in text


def test_every_conflict_code_of_the_new_endpoints_is_documented() -> None:
    text = CONTRACT.read_text()
    for code in (
        "no_open_question",
        "question_mismatch",
        "already_finished",
        "not_done",
        "not_environment_issue",
    ):
        assert code in text, code
