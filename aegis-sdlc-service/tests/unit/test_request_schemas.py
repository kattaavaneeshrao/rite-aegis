from __future__ import annotations

import pytest
from pydantic import ValidationError

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services.intake import request_hash
from tests.support import valid_request


def _parse(**overrides: JsonValue) -> WorkItemRequest:
    return WorkItemRequest.model_validate(valid_request(**overrides))


def test_valid_request_parses() -> None:
    request = _parse()
    assert request.repository.owner == "acme"
    assert request.base_branch == "main"


@pytest.mark.parametrize("branch", ["main", "release/1.2", "feature/x_y-z", "v1.0.0", "a" * 255])
def test_ordinary_branch_names_pass(branch: str) -> None:
    assert _parse(base_branch=branch).base_branch == branch


@pytest.mark.parametrize(
    "branch",
    ["", "-main", "--upload-pack=x", "a..b", "/main", "main/", "a//b", "x.lock", "main.", ".hidden", "a/.b",
     "has space", "a~1", "a^", "a:b", "a?b", "a*b", "a[b", "a\\b", "a@{b", "a" * 256],
)  # fmt: skip
def test_unsafe_branch_names_are_refused(branch: str) -> None:
    with pytest.raises(ValidationError):
        _parse(base_branch=branch)


@pytest.mark.parametrize("owner", ["acme", "a", "Acme-Corp", "a1-b2", "x" * 39])
def test_github_owners_pass(owner: str) -> None:
    assert _parse(repository={"host": "github", "owner": owner, "name": "shop"})


@pytest.mark.parametrize(
    "owner", ["", "-acme", "acme-", "ac--me", "ac me", "a/b", "x" * 40, "ac_me", "ac.me"]
)
def test_invalid_owners_are_refused(owner: str) -> None:
    with pytest.raises(ValidationError):
        _parse(repository={"host": "github", "owner": owner, "name": "shop"})


@pytest.mark.parametrize("name", ["shop", "my.repo", "my_repo-2", ".github", "x" * 100])
def test_github_repository_names_pass(name: str) -> None:
    assert _parse(repository={"host": "github", "owner": "acme", "name": name})


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a b", "x" * 101, "sho;p"])
def test_invalid_repository_names_are_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        _parse(repository={"host": "github", "owner": "acme", "name": name})


@pytest.mark.parametrize("field", ["incident_id", "diagnosis_id", "plan_id", "approval_id"])
@pytest.mark.parametrize("value", ["", "a b", "a/b", "x" * 65, "é"])
def test_references_are_restricted(field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        _parse(**{field: value})


@pytest.mark.parametrize("field", ["approver", "requester"])
def test_people_are_1_to_200_characters(field: str) -> None:
    assert _parse(**{field: "x" * 200})
    for bad in ("", "x" * 201):
        with pytest.raises(ValidationError):
            _parse(**{field: bad})


def test_acceptance_check_is_1_to_4000_characters() -> None:
    assert _parse(acceptance_check="x" * 4000)
    for bad in ("", "x" * 4001):
        with pytest.raises(ValidationError):
            _parse(acceptance_check=bad)


def test_unknown_fields_are_forbidden_everywhere() -> None:
    with pytest.raises(ValidationError, match="extra"):
        _parse(surprise=1)
    with pytest.raises(ValidationError, match="extra"):
        _parse(repository={"host": "github", "owner": "acme", "name": "shop", "ref": "x"})


def test_missing_fields_are_refused() -> None:
    body = valid_request()
    del body["plan_id"]
    with pytest.raises(ValidationError):
        WorkItemRequest.model_validate(body)


def test_request_hash_ignores_key_order_but_not_content() -> None:
    forward = valid_request()
    backward = dict(reversed(list(forward.items())))
    assert request_hash(WorkItemRequest.model_validate(forward)) == request_hash(
        WorkItemRequest.model_validate(backward)
    )
    assert request_hash(_parse()) != request_hash(_parse(plan_id="PLAN-2"))
    assert len(request_hash(_parse())) == 64
