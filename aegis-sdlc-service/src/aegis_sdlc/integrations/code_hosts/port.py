"""The port to the place where the fix becomes a merge request, and a local implementation.

`aegis_sdlc.integrations.code_hosts.github.GitHubMergeRequests` (story 08b) implements `MergeRequestHost` with an installation token
that is scoped to one repository and never reaches the workspace. The port has no merge method on purpose: nothing
in this service can merge, whatever host sits behind it (invariant 4). `LocalMergeRequestHost` stands in for tests
and local runs: it pushes nothing, opens nothing and only answers with a stable reference, so the lifecycle can be
exercised end to end.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class MergeRequestSpec:
    """What a host needs to publish a fix. `diff` is the redacted diff; a real host pushes the work tree."""

    work_item_id: str
    repo_full_name: str
    base_branch: str
    branch_name: str
    title: str
    commit_message: str
    body: str
    diff: str
    labels: tuple[str, ...] = ("aegis-sdlc",)
    incident_id: str = ""
    # the files the push may carry: exactly the changed paths of the reviewed diff, nothing else in the tree
    paths: tuple[str, ...] = ()
    # the commit this item's branch was last published at (None on the first publish); a push goes on top of it
    previous_head_sha: str | None = None
    round: int = 1


@dataclass(frozen=True)
class MergeRequestRef:
    """Where the merge request is."""

    branch: str
    number: int
    url: str
    # the commit the branch is at after this publish; CI results for any other commit are stale
    head_sha: str = ""


class PublishRefused(Exception):
    """The host will not publish this change, and trying again cannot help (the publisher fails the item).

    Args:
        reason: A stable code (`branch_not_allowed`, `base_not_protected`, `app_not_installed`, `branch_moved`,
            `pull_request_closed`, ...).
        detail: Explanation safe to log and to show.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class MergeRequestHost(Protocol):
    """Publishes a branch and opens or updates its merge request. It never merges."""

    async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
        """Create the merge request, or update the one for `spec.branch_name` (a rework round pushes again)."""
        ...


@dataclass
class LocalMergeRequestHost:
    """No-op host for tests and local runs: remembers what it was given, in this process only."""

    opened: dict[str, MergeRequestSpec] = field(default_factory=dict)

    async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
        """Record the spec and return a `local://` reference (one merge request per branch)."""
        self.opened[spec.branch_name] = spec
        return MergeRequestRef(
            branch=spec.branch_name,
            number=1,
            url=f"local://{spec.repo_full_name}/pull/1?branch={spec.branch_name}",
            head_sha=hashlib.sha1(spec.diff.encode(), usedforsecurity=False).hexdigest(),
        )
