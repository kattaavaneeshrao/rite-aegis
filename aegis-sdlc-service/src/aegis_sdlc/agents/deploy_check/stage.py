"""The deployment checker: CI is green on the merge commit and the deployed app shows that commit.

One run is one check. A check that is not satisfied yet answers `NotYet`, and the orchestrator runs the stage again
after `SDLC_DEPLOY_POLL_SECONDS` (`DEPLOYING` holds no work slot). The deadline is `SDLC_DEPLOY_TIMEOUT_SECONDS`
after the first check; the first check's time rides in the `NotYet` outcomes. No model is involved.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.app_address import app_client
from aegis_sdlc.integrations.app_http import AppProfile, AppRequestRefused, app_request, load_app_profile
from aegis_sdlc.integrations.app_probe import probe_app, version_path
from aegis_sdlc.integrations.code_hosts.ci import summarize
from aegis_sdlc.integrations.code_hosts.github_api import CiEvidence, PullInfo
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import GITHUB, CodeHosts, resolve_reader, split_full_name
from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import Deployed, Failed, NotDeployed, NotYet, StageOutcome

MIN_SHA_CHARS = 7
_EVIDENCE_CHARS = 400


class DeployGitHub(Protocol):
    """The two reads the check needs (`git.github_api.GitHubApi` and `git.gitlab_api.GitLabApi` have both)."""

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo: ...

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence: ...


class DeployCheckerStage:
    """Checks one deployment per run.

    Args:
        github: The host reads (merge commit, CI evidence): one client, or `CodeHosts` to pick by repository.
        factory: Session factory (the repository's app profile is read from it).
        settings: Provides the deadline and the poll interval.
        http_factory: Builds the HTTP client used for the app; one per run.
        clock: The current time (tests move it).
    """

    stage = Stage.DEPLOY_CHECKER

    def __init__(
        self,
        github: DeployGitHub | CodeHosts,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        http_factory: Callable[[], httpx.AsyncClient] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._github = github
        self._factory = factory
        self._settings = settings
        self._http_factory = http_factory or (lambda: app_client(settings.app_network_list))
        self._clock = clock

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Make one check and report `Deployed`, `NotDeployed`, or `NotYet` while there is time left."""
        item = ctx.work_item
        if item.pr_number is None:
            return Failed(reason="no_pull_request")
        async with self._factory() as session:
            row = await session.get(WorkItem, item.id)
            repository_id = row.repository_id if row is not None else None
            environment = row.environment if row is not None else None
            profile = (
                await load_app_profile(session, repository_id, environment)
                if repository_id is not None
                else None
            )
            repository = await session.get(Repository, repository_id) if repository_id is not None else None
        provider = repository.provider if repository is not None else GITHUB
        reader = resolve_reader(self._github, provider, repository.host_url if repository else None)
        if profile is None:
            return NotDeployed(reason="no_app_profile")
        if reader is None:
            return Failed(reason="provider_not_configured")
        try:
            owner, name = split_full_name(provider, item.repo_full_name)
        except PublishRefused:
            return Failed(reason="bad_repository")
        pull = await reader.get_pull(owner, name, item.pr_number)
        sha = (pull.merge_commit_sha or "").lower()
        if not pull.merged or len(sha) < MIN_SHA_CHARS:
            return NotDeployed(reason="no_merge_commit")

        now = self._clock()
        since = _first_check(ctx, now)
        ci = summarize(await reader.ci_evidence(owner, name, sha))
        if ci.verdict == "red":
            return NotDeployed(reason=f"ci_failed: {ci.detail}")
        if ci.verdict != "green":
            missing = (
                "CI is still running" if ci.verdict == "running" else "CI has not reported on the commit"
            )
            return self._wait(missing, since, now)

        async with self._http_factory() as http:
            shown, how = await _app_shows_commit(profile, http, sha)
        if shown is None:
            return NotDeployed(reason=f"bad_version_url: {how}")
        if not shown:
            return self._wait(how, since, now)
        evidence = f"CI green on {sha[:12]}; {how}; at {now.isoformat()}"
        return Deployed(head_sha=sha, evidence=evidence[:_EVIDENCE_CHARS])

    def _wait(self, missing: str, since: datetime, now: datetime) -> StageOutcome:
        if now >= since + timedelta(seconds=self._settings.deploy_timeout_seconds):
            return NotDeployed(reason=f"deploy_not_confirmed: {missing}")
        return NotYet(waiting_for=missing, since=since.isoformat())


def _first_check(ctx: StageContext, now: datetime) -> datetime:
    """When the first check of this deployment ran: the earliest `NotYet` of the item, else now."""
    times: list[datetime] = []
    for past in ctx.previous_outcomes:
        if past.stage == Stage.DEPLOY_CHECKER and isinstance(past.outcome, NotYet):
            try:
                moment = datetime.fromisoformat(past.outcome.since)
            except ValueError:
                continue
            times.append(moment if moment.tzinfo else moment.replace(tzinfo=UTC))
    return min(times) if times else now


async def _app_shows_commit(
    profile: AppProfile, http: httpx.AsyncClient, sha: str
) -> tuple[bool | None, str]:
    """Whether the app shows the commit: (True, evidence), (False, what is missing), (None, why the URL is bad).

    A deployed app that is crashed or still restarting is waited for like a stale version, but the reason says
    so: it is not answering at all, which is not the same as showing an older commit.
    """
    shown, how = await _check_version(profile, http, sha)
    if shown is False:
        probe = await probe_app(profile, http)
        if not probe.up:
            return False, f"the deployed app is not answering yet ({probe.detail})"
    return shown, how


async def _check_version(profile: AppProfile, http: httpx.AsyncClient, sha: str) -> tuple[bool | None, str]:
    short = sha[:MIN_SHA_CHARS]
    if profile.version_url:
        path = version_path(profile, profile.version_url)
        if path is None:
            return None, "the version URL is not on the app's host"
        try:
            answer = await app_request(profile, http, "GET", path)
        except AppRequestRefused as refused:
            return False, f"the version URL could not be read: {refused}"
        if not 200 <= answer.status < 300:
            return False, f"the version URL answered {answer.status}"
        # any 7..40 character prefix of the commit contains its first seven characters
        if short in answer.body.lower():
            return True, f"the version URL shows {short}"
        return False, f"the version URL does not show {short} yet"
    try:
        answer = await app_request(profile, http, "GET", "/")
    except AppRequestRefused as refused:
        return False, f"the app could not be reached: {refused}"
    if 200 <= answer.status < 300:
        return True, f"the app answered {answer.status}"
    return False, f"the app answered {answer.status}"
