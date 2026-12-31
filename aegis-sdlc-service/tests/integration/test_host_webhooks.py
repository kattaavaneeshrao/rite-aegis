"""The GitLab, Bitbucket Cloud and Azure DevOps webhooks: every refusal path, dedupe, unknown repositories, what a delivery
sets off in the state machine (same signals as GitHub's), and the poller's rule for hosts that have a webhook."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import cast

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, WorkItemStatus
from aegis_sdlc.integrations.code_hosts import host_webhooks, sync
from aegis_sdlc.integrations.code_hosts.github_api import CheckRun, CiEvidence, PullInfo
from aegis_sdlc.main import create_app
from aegis_sdlc.pipeline.outcomes import Published
from aegis_sdlc.tasks.dispatch import TaskDispatcher
from tests.fakes.harness import Harness

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

SECRET = "w" * 32
HEAD = "a" * 40
OTHER = "b" * 40
MERGE_COMMIT = "c" * 40
Built = tuple[bytes, dict[str, str]]


def _id() -> str:
    # the delivery table is not emptied between tests, so every delivery has its own id
    return f"d-{uuid.uuid4()}"


@dataclass
class Case:
    """One host: how its repository is stored, how it authenticates, and how its events look."""

    provider: str
    url: str
    owner: str
    name: str
    settings: dict[str, object]
    sign: Callable[[bytes, bool], dict[str, str]]
    event: Callable[[str, str, str | int | None], Built]
    """`event(kind, repository, ref)` -> body and headers (without authentication). Kinds: merged, closed, ci_green,
    ci_red, comment. `ref` is the pull request number, or the commit for the CI kinds."""

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


def _gitlab_event(kind: str, repository: str, ref: str | int | None) -> Built:
    event_id = _id()
    headers = {"X-Gitlab-Event-UUID": event_id}
    project = {"path_with_namespace": repository}
    user = {"username": "alice"}
    if kind in ("ci_green", "ci_red"):
        attributes = {"sha": ref, "status": "success" if kind == "ci_green" else "failed"}
        headers["X-Gitlab-Event"] = "Pipeline Hook"
        return json.dumps(
            {"project": project, "user": user, "object_attributes": attributes}
        ).encode(), headers
    if kind == "comment":
        headers["X-Gitlab-Event"] = "Note Hook"
        payload = {
            "project": project,
            "user": user,
            "object_attributes": {"noteable_type": "MergeRequest", "note": "hm"},
            "merge_request": {"iid": ref},
        }
        return json.dumps(payload).encode(), headers
    headers["X-Gitlab-Event"] = "Merge Request Hook"
    action = "merge" if kind == "merged" else "close"
    payload = {"project": project, "user": user, "object_attributes": {"iid": ref, "action": action}}
    return json.dumps(payload).encode(), headers


def _bitbucket_event(kind: str, repository: str, ref: str | int | None) -> Built:
    headers = {"X-Request-UUID": _id()}
    base: dict[str, object] = {"actor": {"nickname": "bob"}, "repository": {"full_name": repository}}
    if kind in ("ci_green", "ci_red"):
        headers["X-Event-Key"] = "repo:commit_status_updated"
        state = "SUCCESSFUL" if kind == "ci_green" else "FAILED"
        base["commit_status"] = {"state": state, "commit": {"hash": ref}}
    else:
        headers["X-Event-Key"] = {
            "merged": "pullrequest:fulfilled",
            "closed": "pullrequest:rejected",
            "comment": "pullrequest:comment_created",
        }[kind]
        base["pullrequest"] = {"id": ref}
        base["comment"] = {"content": {"raw": "hm"}}
    return json.dumps(base).encode(), headers


def _azure_event(kind: str, repository: str, ref: str | int | None) -> Built:
    organization, project, name = repository.split("/")
    resource: dict[str, object] = {"repository": {"name": name, "project": {"name": project}}}
    payload: dict[str, object] = {
        "id": _id(),
        "resource": resource,
        "resourceContainers": {"account": {"baseUrl": f"https://dev.azure.com/{organization}/"}},
    }
    if kind in ("ci_green", "ci_red"):
        payload["eventType"] = "build.complete"
        resource.update(sourceVersion=ref, result="succeeded" if kind == "ci_green" else "failed")
    elif kind == "comment":
        payload["eventType"] = "ms.vss-code.git-pullrequest-comment-event"
        resource.update(
            pullRequest={"pullRequestId": ref}, comment={"content": "hm", "author": {"uniqueName": "d"}}
        )
    else:
        payload["eventType"] = "git.pullrequest.merged" if kind == "merged" else "git.pullrequest.updated"
        resource.update(pullRequestId=ref, closedBy={"uniqueName": "carol"})
    return json.dumps(payload).encode(), {}


def _gitlab_sign(body: bytes, good: bool) -> dict[str, str]:
    return {"X-Gitlab-Token": SECRET if good else "wrong-" + SECRET}


def _bitbucket_sign(body: bytes, good: bool) -> dict[str, str]:
    key = SECRET if good else "wrong-" + SECRET
    return {"X-Hub-Signature": "sha256=" + hmac.new(key.encode(), body, hashlib.sha256).hexdigest()}


def _azure_sign(body: bytes, good: bool) -> dict[str, str]:
    password = SECRET if good else "wrong-" + SECRET
    return {"Authorization": "Basic " + base64.b64encode(f"hook:{password}".encode()).decode()}


CASES = {
    "gitlab": Case(
        "gitlab",
        "/v1/webhooks/gitlab",
        "group/sub",
        "proj",
        {"gitlab_webhook_secret": SecretStr(SECRET)},
        _gitlab_sign,
        _gitlab_event,
    ),
    "bitbucket": Case(
        "bitbucket",
        "/v1/webhooks/bitbucket",
        "acme",
        "shop",
        {"bitbucket_webhook_secret": SecretStr(SECRET)},
        _bitbucket_sign,
        _bitbucket_event,
    ),
    "azure": Case(
        "azure",
        "/v1/webhooks/azure",
        "acme/web",
        "shop",
        {"azure_webhook_user": "hook", "azure_webhook_password": SecretStr(SECRET)},
        _azure_sign,
        _azure_event,
    ),
}
every_host = pytest.mark.parametrize("case", CASES.values(), ids=list(CASES))


class Recorder:
    def __init__(self) -> None:
        self.host: list[tuple[str, str, str, str]] = []

    def enqueue_host_event(self, provider: str, delivery_id: str, event: str, payload_json: str) -> None:
        self.host.append((provider, delivery_id, event, payload_json))


@pytest.fixture
def recorder() -> Recorder:
    return Recorder()


async def _relabel(factory: async_sessionmaker[AsyncSession], case: Case) -> None:
    """The seeded repository (acme/shop) becomes this host's repository."""
    async with factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE repositories SET provider = :p, owner = :o, name = :n"),
            {"p": case.provider, "o": case.owner, "n": case.name},
        )
        await session.execute(sa.text("UPDATE work_items SET repo_full_name = :f"), {"f": case.full_name})


@pytest.fixture
async def client(
    settings: Settings, seeded: str, recorder: Recorder, session_factory: async_sessionmaker[AsyncSession]
) -> AsyncIterator[Callable[[Case], httpx.AsyncClient]]:
    apps: list[FastAPI] = []
    clients: list[httpx.AsyncClient] = []

    def make(case: Case) -> httpx.AsyncClient:
        app = create_app(settings.model_copy(update=case.settings), cast(TaskDispatcher, recorder))
        apps.append(app)
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        clients.append(http)
        return http

    yield make
    for http in clients:
        await http.aclose()
    for app in apps:
        await app.state.engine.dispose()


async def _post(
    http: httpx.AsyncClient, case: Case, body: bytes, headers: dict[str, str], *, good: bool | None = True
) -> httpx.Response:
    sent = dict(headers)
    if good is not None:
        sent.update(case.sign(body, good))
    return await http.post(case.url, content=body, headers=sent)


# ---- refusals -----------------------------------------------------------------------------------


@every_host
async def test_a_valid_merged_delivery_is_accepted_and_queued_once(
    client: Callable[[Case], httpx.AsyncClient],
    recorder: Recorder,
    session_factory: async_sessionmaker[AsyncSession],
    case: Case,
) -> None:
    await _relabel(session_factory, case)
    body, headers = case.event("merged", case.full_name, 7)

    response = await _post(client(case), case, body, headers)

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "accepted"}
    assert len(recorder.host) == 1
    provider, delivery, _, payload = recorder.host[0]
    assert provider == case.provider and delivery.startswith(f"{case.provider}:")
    assert payload.encode() == body


@every_host
@pytest.mark.parametrize("good", [False, None])
async def test_a_wrong_or_missing_secret_is_refused_before_anything_else(
    client: Callable[[Case], httpx.AsyncClient],
    recorder: Recorder,
    session_factory: async_sessionmaker[AsyncSession],
    case: Case,
    good: bool | None,
) -> None:
    await _relabel(session_factory, case)
    body, headers = case.event("merged", case.full_name, 7)

    response = await _post(client(case), case, body, headers, good=good)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"
    assert recorder.host == []


async def test_a_body_changed_after_signing_is_refused_by_bitbucket(
    client: Callable[[Case], httpx.AsyncClient], recorder: Recorder
) -> None:
    case = CASES["bitbucket"]
    body, headers = case.event("merged", case.full_name, 7)
    signature = case.sign(body, True)
    tampered, _ = case.event("merged", case.full_name, 8)

    response = await client(case).post(case.url, content=tampered, headers={**headers, **signature})

    assert response.status_code == 401
    assert recorder.host == []


@every_host
async def test_without_its_secret_the_endpoint_does_not_exist(
    settings: Settings, seeded: str, recorder: Recorder, case: Case
) -> None:
    app = create_app(settings, cast(TaskDispatcher, recorder))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            body, headers = case.event("merged", case.full_name, 7)
            response = await _post(http, case, body, headers)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "webhook_not_configured"
        assert recorder.host == []
    finally:
        await app.state.engine.dispose()


async def test_one_hosts_secret_does_not_open_another_hosts_endpoint(
    client: Callable[[Case], httpx.AsyncClient], recorder: Recorder
) -> None:
    gitlab = CASES["gitlab"]
    bitbucket = CASES["bitbucket"]
    http = client(gitlab)
    body, headers = bitbucket.event("merged", bitbucket.full_name, 7)

    response = await http.post(bitbucket.url, content=body, headers={**headers, **bitbucket.sign(body, True)})

    assert response.status_code == 404
    assert recorder.host == []


@every_host
async def test_a_duplicate_delivery_is_acknowledged_and_not_queued_again(
    client: Callable[[Case], httpx.AsyncClient],
    recorder: Recorder,
    session_factory: async_sessionmaker[AsyncSession],
    case: Case,
) -> None:
    await _relabel(session_factory, case)
    body, headers = case.event("merged", case.full_name, 7)
    http = client(case)

    first = await _post(http, case, body, headers)
    second = await _post(http, case, body, headers)

    assert first.json()["data"]["status"] == "accepted"
    assert second.json()["data"]["status"] == "duplicate"
    assert len(recorder.host) == 1


@every_host
async def test_an_unknown_repository_is_ignored(
    client: Callable[[Case], httpx.AsyncClient],
    recorder: Recorder,
    session_factory: async_sessionmaker[AsyncSession],
    case: Case,
) -> None:
    await _relabel(session_factory, case)
    stranger = case.full_name.replace(case.name, "elsewhere")
    body, headers = case.event("merged", stranger, 7)

    response = await _post(client(case), case, body, headers)

    assert response.status_code == 200
    assert response.json()["data"] == {"status": "ignored"}
    assert recorder.host == []


@every_host
async def test_a_repository_of_another_host_is_ignored(
    client: Callable[[Case], httpx.AsyncClient], recorder: Recorder, case: Case
) -> None:
    # the seeded repository (acme/shop) is a GitHub one: a delivery of another host with that name is not for it
    body, headers = case.event("merged", "acme/shop" if case.provider == "bitbucket" else case.full_name, 7)

    response = await _post(client(case), case, body, headers)

    assert response.json()["data"] == {"status": "ignored"}
    assert recorder.host == []


@every_host
async def test_an_event_the_service_does_nothing_for_is_ignored_and_junk_is_refused(
    client: Callable[[Case], httpx.AsyncClient],
    recorder: Recorder,
    session_factory: async_sessionmaker[AsyncSession],
    case: Case,
) -> None:
    await _relabel(session_factory, case)
    http = client(case)
    body, headers = case.event("merged", case.full_name, 7)
    headers = {k: ("Push Hook" if k == "X-Gitlab-Event" else v) for k, v in headers.items()}
    if case.provider == "bitbucket":
        headers["X-Event-Key"] = "repo:push"
    if case.provider == "azure":
        body = body.replace(b"git.pullrequest.merged", b"git.push")

    ignored = await _post(http, case, body, headers)
    not_json = await _post(http, case, b"not json", {})
    not_object = await _post(http, case, b"[1]", {})

    assert ignored.status_code == 200
    assert ignored.json()["data"] == {"status": "ignored"}
    assert not_json.status_code == 400
    assert not_object.status_code == 400
    assert recorder.host == []


@every_host
async def test_an_oversized_body_is_refused(
    client: Callable[[Case], httpx.AsyncClient], recorder: Recorder, case: Case
) -> None:
    body = b'{"pad": "' + b"a" * (2 * 1024 * 1024) + b'"}'

    response = await _post(client(case), case, body, {})

    assert response.status_code == 413
    assert recorder.host == []


# ---- what a delivery sets off -------------------------------------------------------------------


class FakeReader:
    """What the host's API says: one pull request (#7) and CI per commit."""

    def __init__(self) -> None:
        self.head = HEAD
        self.state = "open"
        self.merged = False
        self.ci: dict[str, tuple[CheckRun, ...]] = {}
        self.pulls_read = 0
        self.ci_read: list[str] = []

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        self.pulls_read += 1
        return PullInfo(
            number=number,
            url="https://host.test/pr/7",
            state=self.state,
            merged=self.merged,
            merged_by="carol" if self.merged else None,
            head_sha=self.head,
            head_ref="aegis/inc-1",
            head_repo=None,
            base_ref="main",
            draft=False,
            merge_commit_sha=MERGE_COMMIT if self.merged else None,
        )

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        self.ci_read.append(sha)
        return CiEvidence(check_runs=self.ci.get(sha, ()))


def _runs(conclusion: str) -> tuple[CheckRun, ...]:
    return (CheckRun("pipeline", "completed", conclusion),)


async def _waiting(harness: Harness, case: Case) -> uuid.UUID:
    """An item whose pull request #7 (of this host's repository) is open at commit HEAD."""
    harness.stages.script = {
        (Stage.PUBLISHER, 1): Published(
            branch="aegis/inc-1", pr_number=7, pr_url="https://host.test/pr/7", first=True, head_sha=HEAD
        )
    }
    item_id = await harness.accept()
    await harness.drain()
    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN
    # intake only knows GitHub names: the repository becomes this host's once the item is waiting
    await _relabel(harness.factory, case)
    return item_id


async def _deliver(harness: Harness, case: Case, reader: FakeReader, kind: str, ref: str | int) -> list[str]:
    """Post a delivery to the route, then run what it queued the way the task does."""
    body, headers = case.event(kind, case.full_name, ref)
    recorded = Recorder()
    app = create_app(harness.settings.model_copy(update=case.settings), cast(TaskDispatcher, recorded))
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            response = await _post(http, case, body, headers)
        assert response.json()["data"]["status"] == "accepted", response.text
    finally:
        await app.state.engine.dispose()
    (provider, _, event, payload) = recorded.host[0]
    hook = host_webhooks.parse_hook(provider, event, json.loads(payload))
    assert hook is not None
    results = await sync.handle_hook(
        harness.factory, reader, hook, settings=harness.settings, dispatcher=harness.dispatcher
    )
    # the signal is kept for the item's graph: the Supervisor decides on it when the graph wakes
    await harness.wake()
    return results


@every_host
async def test_a_merged_delivery_reaches_the_state_machine_as_merged(harness: Harness, case: Case) -> None:
    item_id = await _waiting(harness, case)
    reader = FakeReader()
    reader.state, reader.merged = "closed", True

    assert await _deliver(harness, case, reader, "merged", 7) == ["merged"]

    assert (await harness.item(item_id)).status == WorkItemStatus.MERGED
    merged = [data for kind, data in await harness.events(item_id) if kind == "merged"]
    assert merged and merged[-1]["merged_by"] == "carol"
    # the state came from the host's API (which also knows the merge commit), not from the payload
    assert reader.pulls_read == 1 and reader.ci_read == []


@every_host
async def test_a_closed_delivery_reaches_the_state_machine_as_closed(harness: Harness, case: Case) -> None:
    item_id = await _waiting(harness, case)
    reader = FakeReader()
    reader.state = "closed"

    assert await _deliver(harness, case, reader, "closed", 7) == ["closed"]

    assert (await harness.item(item_id)).status == WorkItemStatus.CLOSED
    assert (await harness.events(item_id))[-1][0] == "closed"


@every_host
async def test_a_forged_merge_claim_is_not_believed_when_the_host_says_otherwise(
    harness: Harness, case: Case
) -> None:
    item_id = await _waiting(harness, case)
    reader = FakeReader()  # still open

    results = await _deliver(harness, case, reader, "merged", 7)

    assert results != ["merged"]
    assert (await harness.item(item_id)).status == WorkItemStatus.PR_OPEN


@every_host
async def test_a_green_pipeline_finishes_the_item(harness: Harness, case: Case) -> None:
    item_id = await _waiting(harness, case)
    reader = FakeReader()
    reader.ci[HEAD] = _runs("success")

    assert await _deliver(harness, case, reader, "ci_green", HEAD) == ["ci_green"]

    assert (await harness.item(item_id)).status == WorkItemStatus.DONE
    assert reader.ci_read == [HEAD]


@every_host
async def test_a_red_pipeline_starts_a_rework_round(harness: Harness, case: Case) -> None:
    item_id = await _waiting(harness, case)
    reader = FakeReader()
    reader.ci[HEAD] = _runs("failure")

    assert await _deliver(harness, case, reader, "ci_red", HEAD) == ["ci_red"]

    item = await harness.item(item_id)
    assert item.round == 2


@every_host
async def test_a_pipeline_for_a_commit_that_is_nobodys_head_is_stale_and_reads_nothing(
    harness: Harness, case: Case
) -> None:
    await _waiting(harness, case)
    reader = FakeReader()

    assert await _deliver(harness, case, reader, "ci_green", OTHER) == ["stale"]

    assert reader.pulls_read == 0 and reader.ci_read == []


@every_host
async def test_a_comment_is_shown_as_a_note_and_never_starts_rework(harness: Harness, case: Case) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _waiting(harness, case)

    assert await _deliver(harness, case, FakeReader(), "comment", 7) == ["commented"]

    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 1)
    notes = [d["summary"] for k, d in await harness.events(item_id) if d.get("outcome") == "in_review"]
    assert notes and "commented on" in str(notes[-1]) and "GitHub" not in str(notes[-1])


@every_host
async def test_a_delivery_for_a_pull_request_nobody_watches_is_ignored(harness: Harness, case: Case) -> None:
    await _waiting(harness, case)
    reader = FakeReader()

    assert await _deliver(harness, case, reader, "closed", 99) == ["ignored"]

    assert reader.pulls_read == 0


# ---- the poller ---------------------------------------------------------------------------------


async def _age(harness: Harness, item_id: uuid.UUID, seconds: int) -> None:
    async with harness.factory() as session, session.begin():
        await session.execute(
            sa.text("UPDATE work_items SET git_polled_at = :t WHERE id = :id"),
            {"t": datetime.now(UTC) - timedelta(seconds=seconds), "id": item_id},
        )


async def _polled(harness: Harness, reader: FakeReader) -> int:
    reader.pulls_read = 0
    await sync.poll_pull_requests(
        harness.factory, reader, settings=harness.settings, dispatcher=harness.dispatcher
    )
    return reader.pulls_read


@every_host
async def test_the_poller_leaves_a_host_with_a_webhook_to_the_safety_interval(
    harness: Harness, case: Case
) -> None:
    item_id = await _waiting(harness, case)
    reader = FakeReader()

    # no webhook: due after the normal interval (60 s)
    await _age(harness, item_id, 120)
    assert await _polled(harness, reader) == 1

    # webhook configured: 120 s old is not due, 1000 s old (past the 900 s safety net) is
    harness.settings = harness.settings.model_copy(update=case.settings)
    await _age(harness, item_id, 120)
    assert await _polled(harness, reader) == 0
    await _age(harness, item_id, 1000)
    assert await _polled(harness, reader) == 1


async def test_a_webhook_for_one_host_does_not_slow_the_poller_for_the_others(harness: Harness) -> None:
    gitlab = CASES["gitlab"]
    item_id = await _waiting(harness, CASES["bitbucket"])
    reader = FakeReader()
    harness.settings = harness.settings.model_copy(update=gitlab.settings)

    await _age(harness, item_id, 120)

    assert await _polled(harness, reader) == 1


async def test_a_github_webhook_does_not_slow_the_poller_for_a_host_without_one(harness: Harness) -> None:
    item_id = await _waiting(harness, CASES["azure"])
    reader = FakeReader()
    harness.settings = harness.settings.model_copy(
        update={"github_app_id": 1, "github_webhook_secret": SecretStr(SECRET)}
    )

    await _age(harness, item_id, 120)

    assert await _polled(harness, reader) == 1
