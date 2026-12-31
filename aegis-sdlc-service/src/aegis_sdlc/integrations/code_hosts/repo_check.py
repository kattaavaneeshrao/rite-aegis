"""Checking that the service can work on a repository, in plain words (`POST /v1/repositories/check`, `repo github-check`).

The same four questions for every code host: can the service reach the repository (GitHub: the App is installed and can
make a one-repository token; GitLab, Bitbucket, Azure DevOps: the configured token sees it), does the base branch exist,
is it protected (so the service's token cannot merge into it), and can CI results for its latest commit be read.
Nothing here returns or logs a token.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

from aegis_sdlc.integrations.code_hosts.ci import summarize
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import CodeHost, CodeHosts

logger = logging.getLogger(__name__)

ACCESS = "access"
BASE_BRANCH = "base_branch"
BASE_PROTECTED = "base_protected"
CI_VISIBLE = "ci_visible"


@dataclass(frozen=True)
class CheckResult:
    """One thing that was checked."""

    name: str
    ok: bool
    detail: str


class _BranchReader(Protocol):
    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None: ...


def _explain(exc: Exception) -> str:
    if isinstance(exc, PublishRefused):
        return exc.detail or exc.reason.replace("_", " ")
    if isinstance(exc, GitHubError):
        # the message is cut and holds no token (see `rest_host`)
        return f"the code host answered {exc.status}: {exc.message}" if exc.status else exc.message
    logger.warning("repository check failed", extra={"context": {"error": type(exc).__name__}})
    return f"the code host could not be reached ({type(exc).__name__})"


def _access_ok(provider: str) -> str:
    if provider == "github":
        return "The Aegis GitHub App is installed on the repository and can make a one-repository token."
    return f"The service's {provider} token can see the repository."


async def check_repository(
    hosts: CodeHosts, *, provider: str, owner: str, name: str, host_url: str | None, base_branch: str
) -> list[CheckResult]:
    """Run the checks in order; the first failed access check ends the list (the others could not be answered).

    Args:
        hosts: The code host clients of this request.
        provider: `github`, `gitlab`, `bitbucket` or `azure`.
        owner: The owner as the provider spells it (GitLab group, Azure `organization/project`, ...).
        name: The repository.
        host_url: The normalized host URL (None for GitHub).
        base_branch: The branch pull requests target.
    """
    host: CodeHost | None = hosts.code_host(provider, host_url)
    if host is None:
        what = (
            "the GitHub App is not set up on this service (SDLC_GITHUB_APP_ID and SDLC_GITHUB_APP_PRIVATE_KEY_FILE)"
            if provider == "github"
            else f"{provider} is not usable with this host URL"
        )
        return [CheckResult(ACCESS, False, f"The service cannot reach {owner}/{name}: {what}.")]

    results: list[CheckResult] = []
    try:
        await host.clone_credentials(owner, name)  # issues and drops a token; nothing is kept or shown
    except Exception as exc:
        return [CheckResult(ACCESS, False, _explain(exc))]
    results.append(CheckResult(ACCESS, True, _access_ok(provider)))

    head: str | None = None
    try:
        reader: _BranchReader | None = host if hasattr(host, "branch_head") else None  # type: ignore[assignment]
        if reader is None:
            results.append(
                CheckResult(BASE_BRANCH, False, "This code host cannot tell whether the branch exists.")
            )
        else:
            head = await reader.branch_head(owner, name, base_branch)
            if head is None:
                results.append(
                    CheckResult(BASE_BRANCH, False, f"The repository has no branch called {base_branch}.")
                )
            else:
                results.append(CheckResult(BASE_BRANCH, True, f"The branch {base_branch} exists."))
    except Exception as exc:
        results.append(CheckResult(BASE_BRANCH, False, _explain(exc)))

    try:
        if await host.branch_is_protected(owner, name, base_branch):
            results.append(CheckResult(BASE_PROTECTED, True, f"{base_branch} is protected."))
        else:
            results.append(
                CheckResult(
                    BASE_PROTECTED,
                    False,
                    f"{base_branch} is not protected, so the service's token could merge into it. "
                    "Turn on branch protection (a required review) before using this repository.",
                )
            )
    except Exception as exc:
        results.append(CheckResult(BASE_PROTECTED, False, _explain(exc)))

    if head is None:
        results.append(
            CheckResult(CI_VISIBLE, False, "CI was not checked because the base branch was not found.")
        )
        return results
    try:
        verdict = summarize(await host.ci_evidence(owner, name, head))
    except Exception as exc:
        results.append(CheckResult(CI_VISIBLE, False, _explain(exc)))
        return results
    if verdict.verdict == "none":
        results.append(
            CheckResult(
                CI_VISIBLE,
                False,
                f"No CI results are visible on the latest commit of {base_branch}. The service waits for CI "
                "on the pull request, so set up CI, or check that the token may read it.",
            )
        )
    else:
        results.append(
            CheckResult(
                CI_VISIBLE,
                True,
                f"CI results can be read (the latest commit of {base_branch} is {verdict.verdict}).",
            )
        )
    return results
