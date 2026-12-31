"""`git/sync.py` and `git/github.py` (story 08b) on the database, with GitHub mocked by an httpx transport.

Covers: merged and closed pull requests reach the state machine as `PrMerged` / `PrClosed`; CI for a commit that is not
the item's head is never read and never counted; a review starts a rework round only for a trusted reviewer and only when
the setting is on; `open_or_update` opens a pull request, updates it on a later round, and refuses an unprotected base.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, WorkItemStatus
from aegis_sdlc.integrations.code_hosts import sync
from aegis_sdlc.integrations.code_hosts.github import GitHubMergeRequests
from aegis_sdlc.integrations.code_hosts.github_api import TOKEN_PERMISSIONS, AppCredentials, GitHubApi
from aegis_sdlc.integrations.code_hosts.port import MergeRequestSpec, PublishRefused
from aegis_sdlc.integrations.code_hosts.webhooks import Hook
from aegis_sdlc.pipeline.outcomes import CiResult, Published
from aegis_sdlc.pipeline.signals import record_git_signal
from aegis_sdlc.repositories import workspaces as workspaces_repo
from tests.fakes.harness import Harness
from tests.fakes.sandbox import FakeSandboxClient

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

HEAD = "a" * 40
OLD = "b" * 40
MOVED = "c" * 40
BASE_COMMIT = "d" * 40
TOKEN = "ghs_SYNCTESTTOKEN0123456789abcdef"
PULLS = "/repos/acme/shop/pulls"


class GitHubState:
    """A mock GitHub: one pull request (#7 of acme/shop), its CI, and a log of what was asked."""

    def __init__(self) -> None:
        self.head = HEAD
        self.state = "open"
        self.merged = False
        self.protected = True
        self.existing_pull = False
        self.check_runs: dict[str, list[dict[str, object]]] = {}
        self.reviews: dict[int, dict[str, object]] = {}
        self.requests: list[tuple[str, str, object]] = []

    def asked(self, method: str, path: str) -> list[object]:
        return [body for m, p, body in self.requests if (m, p) == (method, path)]

    def ci_paths(self) -> list[str]:
        return [path for _, path, _ in self.requests if "/commits/" in path]

    def pull_json(self) -> dict[str, object]:
        return {
            "number": 7,
            "html_url": "https://github.com/acme/shop/pull/7",
            "state": self.state,
            "merged": self.merged,
            "merged_by": {"login": "alice"} if self.merged else None,
            "head": {"sha": self.head, "ref": "aegis/inc-1", "repo": {"full_name": "acme/shop"}},
            "base": {"ref": "main"},
            "draft": False,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        body: object = json.loads(request.content) if request.content else None
        self.requests.append((method, path, body))
        if path.endswith("/installation"):
            return httpx.Response(200, json={"id": 77})
        if path.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": TOKEN,
                    "expires_at": (datetime.now(UTC) + timedelta(minutes=50)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "permissions": dict(TOKEN_PERMISSIONS),
                    "repositories": [{"name": "shop"}],
                },
            )
        if "/commits/" in path:
            sha = path.split("/commits/")[1].split("/")[0]
            if path.endswith("/check-runs"):
                runs = self.check_runs.get(sha, [])
                return httpx.Response(200, json={"total_count": len(runs), "check_runs": runs})
            if path.endswith("/check-suites"):
                return httpx.Response(200, json={"total_count": 0, "check_suites": []})
            return httpx.Response(200, json={"total_count": 0, "statuses": []})
        if path == "/repos/acme/shop/branches/main":
            return httpx.Response(200, json={"protected": self.protected})
        if path == PULLS and method == "GET":
            return httpx.Response(200, json=[self.pull_json()] if self.existing_pull else [])
        if path == PULLS and method == "POST":
            self.existing_pull = True
            return httpx.Response(201, json=self.pull_json())
        if path == f"{PULLS}/7":
            return httpx.Response(200, json=self.pull_json())
        if path.startswith(f"{PULLS}/7/reviews/"):
            review = self.reviews.get(int(path.rsplit("/", 1)[1]))
            return httpx.Response(200, json=review) if review else httpx.Response(404, json={"message": "no"})
        if path.endswith("/labels"):
            return httpx.Response(200, json=[])
        if path.endswith("/comments"):
            return httpx.Response(201, json={})
        return httpx.Response(404, json={"message": "not mocked"})


@pytest.fixture
def github() -> GitHubState:
    return GitHubState()


@pytest.fixture
def api(github: GitHubState, tmp_path: Path, settings: Settings) -> GitHubApi:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "app.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return GitHubApi(settings, AppCredentials(1, pem), transport=httpx.MockTransport(github.handle))


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


async def _waiting(harness: Harness, head: str | None = HEAD) -> uuid.UUID:
    """An item whose pull request #7 is open and whose published commit is `head`."""
    harness.stages.script = {
        (Stage.PUBLISHER, 1): Published(
            branch="aegis/inc-1",
            pr_number=7,
            pr_url="https://github.com/acme/shop/pull/7",
            first=True,
            head_sha=head,
        )
    }
    item_id = await harness.accept()
    await harness.drain()
    item = await harness.item(item_id)
    assert (item.status, item.pr_number, item.head_sha) == (WorkItemStatus.PR_OPEN, 7, head)
    return item_id


async def _sync(harness: Harness, api: GitHubApi, item_id: uuid.UUID) -> str:
    result = await sync.sync_pull_request(
        harness.factory,
        api,
        work_item_id=item_id,
        settings=harness.settings,
        dispatcher=harness.dispatcher,
    )
    # what the pull request said is kept for the item's graph: the Supervisor decides on it when the graph wakes
    await harness.wake()
    return result


# ---- merged and closed ------------------------------------------------------------------------


async def test_a_merged_pull_request_is_recorded_as_merged(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    item_id = await _waiting(harness)
    github.state, github.merged = "closed", True

    assert await _sync(harness, api, item_id) == "merged"

    assert (await harness.item(item_id)).status == WorkItemStatus.MERGED
    assert (await harness.events(item_id))[-1][0] == "merged"
    assert github.ci_paths() == []


async def test_a_pull_request_closed_without_merging_is_recorded_as_closed(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    item_id = await _waiting(harness)
    github.state = "closed"

    assert await _sync(harness, api, item_id) == "closed"

    assert (await harness.item(item_id)).status == WorkItemStatus.CLOSED
    assert (await harness.events(item_id))[-1][0] == "closed"


# ---- stale CI ---------------------------------------------------------------------------------


async def test_a_ci_signal_for_another_commit_is_ignored_by_the_state_machine(harness: Harness) -> None:
    item_id = await _waiting(harness)
    item = await harness.item(item_id)
    assert item.repository_id is not None
    before = await harness.decisions(item_id)

    for state in ("green", "red"):
        await record_git_signal(
            harness.factory,
            repository_id=item.repository_id,
            pr_number=7,
            signal=CiResult(state=state, head_sha=OLD),
            settings=harness.settings,
            dispatcher=harness.dispatcher,
        )
    await harness.drain()

    after = await harness.item(item_id)
    assert (after.status, after.round) == (WorkItemStatus.PR_OPEN, 1)
    new = [d for d in await harness.decisions(item_id) if d not in before]
    assert new == ["ignored: CI result for another commit"] * 2


async def test_ci_of_the_current_head_finishes_the_item_and_ci_of_an_old_commit_is_never_read(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    item_id = await _waiting(harness)
    github.check_runs[OLD] = [{"name": "t", "status": "completed", "conclusion": "failure"}]
    github.check_runs[HEAD] = [{"name": "t", "status": "completed", "conclusion": "success"}]

    assert await _sync(harness, api, item_id) == "ci_green"

    assert (await harness.item(item_id)).status == WorkItemStatus.DONE
    asked = github.ci_paths()
    assert asked and all(f"/commits/{HEAD}/" in path for path in asked)


async def test_a_branch_moved_on_github_is_not_read_for_ci_and_does_not_rework(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    item_id = await _waiting(harness)
    github.head = MOVED
    github.check_runs[MOVED] = [{"name": "t", "status": "completed", "conclusion": "failure"}]

    assert await _sync(harness, api, item_id) == "head_moved"
    assert await _sync(harness, api, item_id) == "head_moved"
    await harness.drain()

    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.PR_OPEN, 1)
    assert github.ci_paths() == []
    # the note is written once per change, not on every read
    notes = [e for e in await harness.events(item_id) if e[1].get("outcome") == "head_moved"]
    assert len(notes) == 1


async def test_a_webhook_for_a_commit_that_is_nobodys_head_is_stale(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    await _waiting(harness)
    hook = Hook(event="check_run", action="completed", repository="acme/shop", head_sha=OLD)

    results = await sync.handle_hook(
        harness.factory, api, hook, settings=harness.settings, dispatcher=harness.dispatcher
    )
    await harness.wake()

    assert results == ["stale"]
    assert github.requests == []


async def test_an_item_without_a_recorded_head_never_reads_ci(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    item_id = await _waiting(harness, head=None)

    assert await _sync(harness, api, item_id) == "no_head"
    assert github.ci_paths() == []


# ---- reviews ----------------------------------------------------------------------------------


async def _reviewable(harness: Harness, api: GitHubApi, github: GitHubState) -> uuid.UUID:
    """An item in `DONE` (CI green, waiting for a person), the only state in which `ChangesRequested` is applied."""
    item_id = await _waiting(harness)
    github.check_runs[HEAD] = [{"name": "t", "status": "completed", "conclusion": "success"}]
    assert await _sync(harness, api, item_id) == "ci_green"
    assert (await harness.item(item_id)).status == WorkItemStatus.DONE
    return item_id


def _on_github(
    github: GitHubState,
    association: str | None,
    *,
    state: str = "CHANGES_REQUESTED",
    body: str = "please rename the variable",
    review_id: int = 1,
) -> None:
    """What GitHub itself says about review `review_id`."""
    github.reviews[review_id] = {
        "state": state,
        "body": body,
        "author_association": association,
        "user": {"login": "reviewer"},
    }


def _review(association: str | None, state: str = "changes_requested", review_id: int | None = 1) -> Hook:
    return Hook(
        event="pull_request_review",
        action="submitted",
        repository="acme/shop",
        sender="reviewer",
        pr_number=7,
        review_state=state,
        review_body="please rename the variable",
        review_association=association,
        review_id=review_id,
    )


async def _handle(harness: Harness, api: GitHubApi, hook: Hook) -> list[str]:
    results = await sync.handle_hook(
        harness.factory, api, hook, settings=harness.settings, dispatcher=harness.dispatcher
    )
    await harness.wake()
    await harness.drain()
    return results


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    "association", ["NONE", "CONTRIBUTOR", "FIRST_TIMER", "FIRST_TIME_CONTRIBUTOR", "owner", None]
)
async def test_a_review_from_a_non_member_never_starts_a_rework_round(
    harness: Harness, api: GitHubApi, github: GitHubState, association: str | None, enabled: bool
) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": enabled})
    item_id = await _reviewable(harness, api, github)
    _on_github(github, association)

    results = await _handle(harness, api, _review(association))

    assert results == ["changes_requested"]
    item = await harness.item(item_id)
    assert (item.status, item.round) == (WorkItemStatus.DONE, 1)
    # the console still sees the review
    assert any(e[1].get("outcome") == "changes_requested" for e in await harness.events(item_id))


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
async def test_a_members_review_does_not_rework_while_the_setting_is_off(
    harness: Harness, api: GitHubApi, github: GitHubState, association: str
) -> None:
    assert harness.settings.github_review_triggers_rework is False
    item_id = await _reviewable(harness, api, github)
    _on_github(github, association)

    assert await _handle(harness, api, _review(association)) == ["changes_requested"]

    assert (await harness.item(item_id)).round == 1


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
async def test_a_members_review_starts_a_rework_round_when_the_setting_is_on(
    harness: Harness, api: GitHubApi, github: GitHubState, association: str
) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _reviewable(harness, api, github)
    _on_github(github, association)

    assert await _handle(harness, api, _review(association)) == ["changes_requested_rework"]

    item = await harness.item(item_id)
    assert item.round == 2


@pytest.mark.parametrize(
    "github_says",
    [
        {"association": "NONE"},  # the payload claimed OWNER
        {"association": "OWNER", "state": "APPROVED"},  # the payload claimed changes requested
        {"association": "OWNER", "state": "COMMENTED"},
        None,  # GitHub has no such review
    ],
)
async def test_a_forged_review_payload_never_starts_a_rework_round(
    harness: Harness, api: GitHubApi, github: GitHubState, github_says: dict[str, str] | None
) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _reviewable(harness, api, github)
    if github_says is not None:
        _on_github(github, github_says["association"], state=github_says.get("state", "CHANGES_REQUESTED"))

    # the queued payload says an owner requested changes
    assert await _handle(harness, api, _review("OWNER")) == ["changes_requested"]

    assert (await harness.item(item_id)).round == 1


async def test_a_review_payload_without_a_review_id_never_starts_a_rework_round(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _reviewable(harness, api, github)
    _on_github(github, "OWNER")

    assert await _handle(harness, api, _review("OWNER", review_id=None)) == ["changes_requested"]

    assert (await harness.item(item_id)).round == 1


async def test_the_rework_comment_is_the_text_github_holds_not_the_queued_one(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _reviewable(harness, api, github)
    _on_github(github, "OWNER", body="rename the variable to total")
    forged = _review("OWNER")  # its body says "please rename the variable"

    assert await _handle(harness, api, forged) == ["changes_requested_rework"]

    assert github.asked("GET", f"{PULLS}/7/reviews/1") == [None]
    assert (await harness.item(item_id)).round == 2
    assert "rename the variable to total" in str(await harness.events(item_id))
    assert "please rename the variable" not in str(await harness.events(item_id))


async def test_an_approval_never_starts_a_rework_round(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _reviewable(harness, api, github)

    assert await _handle(harness, api, _review("OWNER", state="approved")) == ["approved"]

    assert (await harness.item(item_id)).round == 1


async def test_a_members_review_while_ci_is_still_running_is_shown_but_not_applied(
    harness: Harness, api: GitHubApi, github: GitHubState
) -> None:
    """Characterisation: the state machine applies `ChangesRequested` only in `DONE`, not in `PR_OPEN`."""
    harness.settings = harness.settings.model_copy(update={"github_review_triggers_rework": True})
    item_id = await _waiting(harness)
    _on_github(github, "OWNER")

    assert await _handle(harness, api, _review("OWNER")) == ["changes_requested_rework"]

    assert (await harness.item(item_id)).round == 1


# ---- open_or_update ---------------------------------------------------------------------------


def _spec(
    item_id: uuid.UUID,
    *,
    branch: str = "aegis/inc-1",
    title: str = "Fix the total",
    previous_head_sha: str | None = None,
    round: int = 1,
) -> MergeRequestSpec:
    return MergeRequestSpec(
        work_item_id=str(item_id),
        repo_full_name="acme/shop",
        base_branch="main",
        branch_name=branch,
        title=title,
        commit_message="Fix the total",
        body="details",
        diff="",
        incident_id="INC-1",
        paths=("shop/total.py",),
        previous_head_sha=previous_head_sha,
        round=round,
    )


async def _host(
    harness: Harness, api: GitHubApi, sandbox: FakeSandboxClient, item_id: uuid.UUID
) -> GitHubMergeRequests:
    await sandbox.create_workspace(item_id)
    async with harness.factory() as session, session.begin():
        await workspaces_repo.insert_if_missing(session, item_id)
        await workspaces_repo.set_base_commit(session, item_id, BASE_COMMIT)
    return GitHubMergeRequests(harness.settings, api, sandbox, harness.factory)


async def test_open_or_update_opens_then_updates_the_pull_request(
    harness: Harness, api: GitHubApi, github: GitHubState, sandbox: FakeSandboxClient
) -> None:
    item_id = await harness.accept()
    host = await _host(harness, api, sandbox, item_id)
    first_head = "e" * 40
    sandbox.push_head = first_head
    github.head = first_head

    opened = await host.open_or_update(_spec(item_id))

    assert (opened.number, opened.head_sha, opened.branch) == (7, first_head, "aegis/inc-1")
    created = github.asked("POST", PULLS)
    assert len(created) == 1
    body = created[0]
    assert isinstance(body, dict)
    assert (body["head"], body["base"]) == ("aegis/inc-1", "main")
    assert "Aegis incident `INC-1`" in str(body["body"])
    assert github.asked("POST", "/repos/acme/shop/issues/7/labels")
    first_push = sandbox.push_requests[-1][1]
    assert (first_push.expected_remote_head, first_push.base_commit, first_push.token) == (
        None,
        BASE_COMMIT,
        TOKEN,
    )

    # round 2: a new commit on the same branch updates the open pull request and adds a comment
    second_head = "f" * 40
    sandbox.push_head = second_head
    github.head = second_head
    updated = await host.open_or_update(_spec(item_id, previous_head_sha=first_head, round=2, title="Fix v2"))

    assert (updated.number, updated.head_sha) == (7, second_head)
    assert len(github.asked("POST", PULLS)) == 1
    patched = github.asked("PATCH", f"{PULLS}/7")
    assert len(patched) == 1
    patch = patched[0]
    assert isinstance(patch, dict) and patch["title"] == "Fix v2"
    assert github.asked("POST", "/repos/acme/shop/issues/7/comments")
    assert sandbox.push_requests[-1][1].expected_remote_head == first_head


async def test_a_base_branch_without_protection_is_refused_before_anything_is_pushed(
    harness: Harness, api: GitHubApi, github: GitHubState, sandbox: FakeSandboxClient
) -> None:
    item_id = await harness.accept()
    host = await _host(harness, api, sandbox, item_id)
    github.protected = False

    with pytest.raises(PublishRefused) as refused:
        await host.open_or_update(_spec(item_id))

    assert refused.value.reason == "base_not_protected"
    assert sandbox.push_requests == []
    assert all(m == "GET" or "/pulls" not in p for m, p, _ in github.requests)


@pytest.mark.parametrize("branch", ["main", "feature/x", "aegis", "aegis/../main", "aegis/x.lock"])
async def test_a_branch_outside_aegis_is_refused_before_anything_is_pushed(
    harness: Harness, api: GitHubApi, github: GitHubState, sandbox: FakeSandboxClient, branch: str
) -> None:
    item_id = await harness.accept()
    host = await _host(harness, api, sandbox, item_id)

    with pytest.raises(PublishRefused) as refused:
        await host.open_or_update(_spec(item_id, branch=branch))

    assert refused.value.reason == "branch_not_allowed"
    assert sandbox.push_requests == [] and github.requests == []


async def test_a_closed_pull_request_of_the_branch_is_not_updated(
    harness: Harness, api: GitHubApi, github: GitHubState, sandbox: FakeSandboxClient
) -> None:
    item_id = await harness.accept()
    host = await _host(harness, api, sandbox, item_id)
    github.existing_pull, github.state = True, "closed"

    with pytest.raises(PublishRefused) as refused:
        await host.open_or_update(_spec(item_id))

    assert refused.value.reason == "pull_request_closed"
    assert github.asked("PATCH", f"{PULLS}/7") == [] and github.asked("POST", PULLS) == []


async def test_the_installation_token_is_not_in_any_log_of_the_run(
    harness: Harness,
    api: GitHubApi,
    github: GitHubState,
    sandbox: FakeSandboxClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    item_id = await harness.accept()
    host = await _host(harness, api, sandbox, item_id)
    github.head = sandbox.push_head = "e" * 40
    caplog.set_level("DEBUG")

    await host.open_or_update(_spec(item_id))

    assert TOKEN not in caplog.text
    assert all(TOKEN not in json.dumps(body) for _, _, body in github.requests if body is not None)
