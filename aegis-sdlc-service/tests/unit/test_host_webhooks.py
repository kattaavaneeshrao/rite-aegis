"""`git/host_webhooks.py`: verification of the three hosts, delivery ids and the mapping of each event to a `Hook`; the settings."""

from __future__ import annotations

import base64
import hashlib
import hmac
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts import host_webhooks as hooks
from aegis_sdlc.integrations.code_hosts.webhooks import Hook

SHA = "a" * 40
SECRET = "s" * 24


def _basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


# ---- verification -------------------------------------------------------------------------------


def test_gitlab_token_must_equal_the_secret() -> None:
    assert hooks.verify_gitlab(SECRET, SECRET)
    assert not hooks.verify_gitlab(SECRET, None)
    assert not hooks.verify_gitlab(SECRET, "")
    assert not hooks.verify_gitlab(SECRET, SECRET + "x")
    assert not hooks.verify_gitlab(SECRET, SECRET[:-1])


def test_bitbucket_signature_is_the_hmac_of_the_exact_body() -> None:
    body = b'{"a": 1}'
    good = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()

    assert hooks.verify_bitbucket(SECRET.encode(), body, good)
    assert not hooks.verify_bitbucket(SECRET.encode(), b'{"a": 2}', good)
    assert not hooks.verify_bitbucket(b"other-secret-other-secret", body, good)
    assert not hooks.verify_bitbucket(SECRET.encode(), body, None)
    assert not hooks.verify_bitbucket(SECRET.encode(), body, good.removeprefix("sha256="))


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Basic",
        "Basic !!!not-base64",
        "Bearer abc",
        _basic("hook", "wrong-password-wrong"),
        _basic("other", SECRET),
        _basic("", ""),
        "Basic " + base64.b64encode(b"no-colon").decode(),
    ],
)
def test_azure_basic_auth_needs_both_user_and_password(header: str | None) -> None:
    assert not hooks.verify_azure("hook", SECRET, header)


def test_azure_basic_auth_accepts_the_configured_pair() -> None:
    assert hooks.verify_azure("hook", SECRET, _basic("hook", SECRET))
    assert hooks.verify_azure("hook", SECRET, _basic("hook", SECRET).replace("Basic", "basic"))
    # a password may contain a colon
    assert hooks.verify_azure("hook", "pass:word-pass:word", _basic("hook", "pass:word-pass:word"))


def test_delivery_ids_are_prefixed_and_fall_back_to_a_body_hash() -> None:
    assert hooks.delivery_id("gitlab", "1234-abcd-5678", b"x") == "gitlab:1234-abcd-5678"
    assert hooks.delivery_id("bitbucket", "{1234-abcd-5678}", b"x") == "bitbucket:1234-abcd-5678"
    fallback = hooks.delivery_id("azure", None, b"body")
    assert fallback == "azure:" + hashlib.sha256(b"body").hexdigest()
    assert hooks.delivery_id("azure", "bad id!", b"body") == fallback
    # the same id from two hosts is two deliveries
    assert hooks.delivery_id("gitlab", "1234-abcd-5678", b"") != hooks.delivery_id(
        "azure", "1234-abcd-5678", b""
    )


# ---- GitLab -------------------------------------------------------------------------------------


def _gitlab(**attributes: object) -> dict[str, object]:
    return {
        "user": {"username": "alice"},
        "project": {"path_with_namespace": "group/sub/proj"},
        "object_attributes": attributes,
    }


@pytest.mark.parametrize(
    ("action", "mapped"), [("merge", "closed"), ("close", "closed"), ("reopen", "reopened")]
)
def test_gitlab_merge_request_actions(action: str, mapped: str) -> None:
    hook = hooks.parse_hook("gitlab", "Merge Request Hook", _gitlab(iid=7, action=action))

    assert hook == Hook("merge_request", mapped, "group/sub/proj", "alice", pr_number=7, provider="gitlab")


def test_gitlab_update_counts_only_when_the_branch_moved() -> None:
    assert hooks.parse_hook("gitlab", "Merge Request Hook", _gitlab(iid=7, action="update")) is None
    moved = hooks.parse_hook("gitlab", "Merge Request Hook", _gitlab(iid=7, action="update", oldrev=SHA))
    assert moved is not None and moved.action == "synchronize"
    assert hooks.parse_hook("gitlab", "Merge Request Hook", _gitlab(iid=7, action="open")) is None


def test_gitlab_pipeline_reads_ci_for_its_commit() -> None:
    hook = hooks.parse_hook("gitlab", "Pipeline Hook", _gitlab(sha=SHA, status="failed"))

    assert hook is not None
    assert (hook.head_sha, hook.pr_number, hook.provider) == (SHA, None, "gitlab")
    assert hooks.parse_hook("gitlab", "Pipeline Hook", _gitlab(sha="nope", status="failed")) is None


def test_gitlab_comments_by_people_are_review_notes_and_system_notes_are_not() -> None:
    payload = _gitlab(noteable_type="MergeRequest", note="looks odd")
    payload["merge_request"] = {"iid": 7}
    hook = hooks.parse_hook("gitlab", "Note Hook", payload)
    assert hook is not None
    assert (hook.event, hook.review_state, hook.review_body, hook.review_association) == (
        "pull_request_review",
        "commented",
        "looks odd",
        None,
    )

    system = _gitlab(noteable_type="MergeRequest", note="merged", system=True)
    system["merge_request"] = {"iid": 7}
    assert hooks.parse_hook("gitlab", "Note Hook", system) is None
    issue = _gitlab(noteable_type="Issue", note="x")
    issue["merge_request"] = {"iid": 7}
    assert hooks.parse_hook("gitlab", "Note Hook", issue) is None


def test_gitlab_approval_is_an_approved_note() -> None:
    hook = hooks.parse_hook("gitlab", "Merge Request Hook", _gitlab(iid=7, action="approved"))

    assert hook is not None and hook.review_state == "approved"


def test_gitlab_without_a_project_or_for_other_events_maps_to_nothing() -> None:
    assert hooks.parse_hook("gitlab", "Merge Request Hook", {"object_attributes": {"iid": 7}}) is None
    assert hooks.parse_hook("gitlab", "Push Hook", _gitlab(iid=7)) is None
    assert hooks.repository_of("gitlab", {}) is None


# ---- Bitbucket ----------------------------------------------------------------------------------


def _bitbucket(**extra: object) -> dict[str, object]:
    return {"actor": {"nickname": "bob"}, "repository": {"full_name": "acme/shop"}, **extra}


@pytest.mark.parametrize(
    ("event", "mapped"),
    [
        ("pullrequest:fulfilled", "closed"),
        ("pullrequest:rejected", "closed"),
        ("pullrequest:updated", "synchronize"),
    ],
)
def test_bitbucket_pull_request_events(event: str, mapped: str) -> None:
    hook = hooks.parse_hook("bitbucket", event, _bitbucket(pullrequest={"id": 7}))

    assert hook == Hook("pull_request", mapped, "acme/shop", "bob", pr_number=7, provider="bitbucket")
    assert hooks.parse_hook("bitbucket", "pullrequest:created", _bitbucket(pullrequest={"id": 7})) is None


def test_bitbucket_commit_status_reads_ci_for_its_commit() -> None:
    payload = _bitbucket(commit_status={"state": "FAILED", "commit": {"hash": SHA}})

    hook = hooks.parse_hook("bitbucket", "repo:commit_status_updated", payload)

    assert hook is not None and (hook.head_sha, hook.provider) == (SHA, "bitbucket")


@pytest.mark.parametrize(
    ("event", "state"),
    [
        ("pullrequest:approved", "approved"),
        ("pullrequest:changes_request_created", "changes_requested"),
        ("pullrequest:comment_created", "commented"),
    ],
)
def test_bitbucket_reviews(event: str, state: str) -> None:
    payload = _bitbucket(pullrequest={"id": 7}, comment={"content": {"raw": "rename it"}})

    hook = hooks.parse_hook("bitbucket", event, payload)

    assert hook is not None
    assert (hook.event, hook.review_state, hook.review_body, hook.review_association) == (
        "pull_request_review",
        state,
        "rename it",
        None,
    )


# ---- Azure DevOps -------------------------------------------------------------------------------


def _azure(event: str, **resource: object) -> dict[str, object]:
    repository = {
        "name": "shop",
        "project": {"name": "web"},
        "remoteUrl": "https://acme@dev.azure.com/acme/web/_git/shop",
    }
    return {
        "eventType": event,
        "resource": {"repository": repository, **resource},
        "resourceContainers": {"account": {"baseUrl": "https://dev.azure.com/acme/"}},
    }


def test_azure_repository_is_organization_project_repo() -> None:
    assert hooks.repository_of("azure", _azure("git.pullrequest.merged")) == "acme/web/shop"
    old = _azure("x")
    old["resourceContainers"] = {"account": {"baseUrl": "https://acme.visualstudio.com/"}}
    assert hooks.repository_of("azure", old) == "acme/web/shop"
    fallback = _azure("x")
    fallback.pop("resourceContainers")
    assert hooks.repository_of("azure", fallback) == "acme/web/shop"
    unknown = _azure("x")
    unknown.pop("resourceContainers")
    unknown["resource"] = {"repository": {"name": "shop", "project": {"name": "web"}}}
    assert hooks.repository_of("azure", unknown) is None


def test_azure_merged_and_updated_pull_requests() -> None:
    merged = hooks.parse_hook(
        "azure",
        "",
        _azure("git.pullrequest.merged", pullRequestId=7, closedBy={"uniqueName": "carol@acme.test"}),
    )
    updated = hooks.parse_hook("azure", "", _azure("git.pullrequest.updated", pullRequestId=7))

    assert merged == Hook(
        "pull_request", "closed", "acme/web/shop", "carol@acme.test", pr_number=7, provider="azure"
    )
    assert updated is not None and updated.action == "synchronize"
    assert hooks.parse_hook("azure", "", _azure("git.pullrequest.created", pullRequestId=7)) is None


def test_azure_build_reads_ci_for_the_source_commit_of_a_pull_request_build() -> None:
    merge_commit = "b" * 40
    plain = hooks.parse_hook("azure", "", _azure("build.complete", sourceVersion=SHA, result="failed"))
    pr_build = hooks.parse_hook(
        "azure",
        "",
        _azure(
            "build.complete",
            sourceVersion=merge_commit,
            triggerInfo={"pr.sourceSha": SHA},
            result="succeeded",
        ),
    )

    assert plain is not None and plain.head_sha == SHA
    assert pr_build is not None and pr_build.head_sha == SHA


def test_azure_comment_is_a_review_note() -> None:
    event = _azure("ms.vss-code.git-pullrequest-comment-event")
    resource = event["resource"]
    assert isinstance(resource, dict)
    resource["pullRequest"] = {"pullRequestId": 7}
    resource["comment"] = {"content": "why?", "author": {"uniqueName": "dan@acme.test"}}

    hook = hooks.parse_hook("azure", "", event)

    assert hook is not None
    assert (hook.pr_number, hook.sender, hook.review_state, hook.review_body) == (
        7,
        "dan@acme.test",
        "commented",
        "why?",
    )
    resource["comment"] = {"content": "x", "commentType": "system"}
    assert hooks.parse_hook("azure", "", event) is None


def test_an_unknown_provider_maps_to_nothing() -> None:
    assert hooks.parse_hook("github", "pull_request", {}) is None
    assert hooks.repository_of("github", {}) is None


# ---- settings -----------------------------------------------------------------------------------


def _settings(tmp_path: Path, **extra: object) -> Settings:
    return Settings.model_validate(
        {
            "database_url": "postgresql+asyncpg://u:p@db/x",
            "redis_url": "redis://r/0",
            "signing_key_file": tmp_path / "k.pem",
            "app_env": "test",
            "aegis_base_url": "http://aegis.test",
            **extra,
        }
    )


def test_a_webhook_is_configured_per_host(tmp_path: Path) -> None:
    none = _settings(tmp_path)
    assert [none.webhook_configured(p) for p in ("github", "gitlab", "bitbucket", "azure")] == [False] * 4

    some = _settings(
        tmp_path,
        gitlab_webhook_secret=SECRET,
        azure_webhook_user="hook",
        azure_webhook_password=SECRET,
    )
    assert [some.webhook_configured(p) for p in ("github", "gitlab", "bitbucket", "azure")] == [
        False,
        True,
        False,
        True,
    ]
    assert some.gitlab_webhook_secret == SecretStr(SECRET)


def test_empty_webhook_settings_are_unset(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path,
        gitlab_webhook_secret="",
        bitbucket_webhook_secret=" ",
        azure_webhook_user="",
        azure_webhook_password="",
    )

    assert not any(settings.webhook_configured(p) for p in ("gitlab", "bitbucket", "azure"))


@pytest.mark.parametrize(
    "extra",
    [
        {"gitlab_webhook_secret": "short"},
        {"bitbucket_webhook_secret": "short"},
        {"azure_webhook_user": "hook", "azure_webhook_password": "short"},
        {"azure_webhook_user": "hook"},
        {"azure_webhook_password": SECRET},
    ],
)
def test_weak_or_half_configured_webhook_settings_are_refused(
    tmp_path: Path, extra: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _settings(tmp_path, **extra)
