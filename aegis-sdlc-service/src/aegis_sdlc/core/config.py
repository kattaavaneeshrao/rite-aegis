"""Service configuration. Every setting is an environment variable prefixed `SDLC_`.

Nothing that identifies a deployment or holds a secret has a default: a missing value stops the
service at start-up instead of running with a guess.
"""

from __future__ import annotations

import ipaddress
from functools import lru_cache
from pathlib import Path
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aegis_sdlc.sandbox.images import validate_images

AppEnv = Literal["local", "test", "production"]
DEFAULT_SCANNER_IMAGE = "python-3.12"


class Settings(BaseSettings):
    """Typed settings read from `SDLC_*` environment variables."""

    model_config = SettingsConfigDict(env_prefix="SDLC_", extra="ignore", frozen=True)

    database_url: SecretStr
    redis_url: SecretStr
    signing_key_file: Path
    app_env: AppEnv
    # where the Aegis adapter calls; the client's own URLs live in the `clients` table
    aegis_base_url: str
    # the `aud` of every token we send to Aegis: Aegis's id, which Aegis checks as `SDLC_INBOUND_AUDIENCE` (default: its
    # `SDLC_CLIENT_ID`, the same id the events we deliver are addressed to)
    aegis_audience: str = Field(default="aegis", min_length=1)
    signing_key_id: str = Field(default="sdlc-1", min_length=1)
    # `iss` on what we sign, and the `aud` we require on what we receive
    service_id: str = Field(default="aegis-sdlc", min_length=1)
    token_max_lifetime_seconds: int = Field(default=60, gt=0)
    clock_skew_seconds: int = Field(default=30, ge=0)
    jwks_cache_seconds: int = Field(default=300, ge=0)
    # work items accepted per day: per client, and for the whole service (a ceiling over every client)
    daily_work_item_limit_per_client: int = Field(default=20, gt=0)
    daily_work_item_limit: int = Field(default=20, gt=0)
    open_prs_per_repo_limit: int = Field(default=5, gt=0)
    concurrent_work_items: int = Field(default=2, gt=0)
    max_rounds: int = Field(default=3, ge=1, le=3)
    stage_timeout_seconds: int = Field(default=1800, gt=0)
    # the limit for each of the install and the test step of one sandbox run (sandboxd caps it too)
    test_run_timeout_seconds: int = Field(default=900, ge=10)
    # image key (from `SDLC_SANDBOX_IMAGES`) of the run container the scanners run in; it needs `python`
    scanner_image: str = Field(default=DEFAULT_SCANNER_IMAGE, min_length=1)
    scanner_tools_mode: Literal["off", "advisory", "enforce"] = "off"
    reviewer_max_turns: int = Field(default=12, ge=1, le=40)
    reviewer_max_tokens: int = Field(default=200_000, ge=1000)
    reviewer_min_confidence: int = Field(default=80, ge=50, le=100)
    needs_info_remind_hours: int = Field(default=24, gt=0)
    needs_info_timeout_hours: int = Field(default=72, gt=0)
    ci_timeout_hours: int = Field(default=6, gt=0)
    # the deployment check (v5 flow): how long after the merge the app has to show the commit, and the pause between checks
    deploy_timeout_seconds: int = Field(default=3600, gt=0)
    deploy_poll_seconds: int = Field(default=60, gt=0)
    # the local-only live console (`aegis-sdlc console`); delete with src/aegis_sdlc/console. Off unless set to true.
    console_enabled: bool = False
    # the test doubles the console's demo buttons call (harness only); both must be set
    console_demo_aegis_url: str | None = None
    console_demo_github_url: str | None = None
    console_demo_owner: str = Field(default="acme", min_length=1)
    console_demo_repo: str = Field(default="shop-totals", min_length=1)
    max_files_changed: int = Field(default=8, ge=1)
    max_lines_changed: int = Field(default=400, ge=1)
    # the agent turn loop (story 09): budgets of one stage run and the gateway client
    llm_timeout_seconds: float = Field(default=120.0, gt=0)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    # the most tokens the model may write in one turn (Aegis accepts 1 to 16384)
    llm_max_output_tokens: int = Field(default=8192, ge=256, le=16_384)
    # the Aegis agent key the Supervisor calls the gateway as. Its own key is `sdlc_supervisor`; until Aegis has it,
    # a test setup can borrow another agent's key (and so that agent's model, e.g. `sdlc_planner`)
    supervisor_agent_key: Literal[
        "sdlc_supervisor", "sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa"
    ] = "sdlc_supervisor"
    # the same for the Dev Lead (its own key is `sdlc_dev_lead`)
    dev_lead_agent_key: Literal[
        "sdlc_dev_lead", "sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa"
    ] = "sdlc_dev_lead"
    # the most model tokens one work item may use (the Supervisor, the Dev Lead and every agent together)
    max_item_tokens: int = Field(default=2_000_000, ge=10_000)
    # days a work item's LangGraph checkpoints are kept after it ended (the step log and sub ledger stay)
    checkpoint_retention_days: int = Field(default=30, ge=1)
    # private networks a client's deployed app may be on (comma-separated CIDRs, e.g. 10.20.0.0/16): public addresses
    # are always reached, loopback, link-local and cloud metadata addresses never (`integrations.app_address`)
    app_networks: str = ""
    # logs: one JSON object per line (for a log store) or text (for a person at a terminal)
    log_level: str = "INFO"
    log_format: Literal["json", "text"] = "json"
    # who carries out the work: the AI Supervisor's graph, or the earlier v5 pipeline (the off switch; items in flight
    # carry on either way, and an item the pipeline touched starts its graph from its history when switched back)
    orchestrator: Literal["graph", "pipeline"] = "graph"
    # the checks a change must pass on its latest version before its pull request is opened (comma-separated subset of
    # dev_qa, security_scan, reviewer; set by an admin, never by the model or the rules file)
    required_before_pr: str = "dev_qa,security_scan,reviewer"
    # hard limits besides rounds and tokens: Coder runs in one round (crashed ones count), Supervisor decisions per
    # work item, runs of one agent without a new change, and days a work item may sit with nothing happening
    max_coder_runs_per_round: int = Field(default=3, ge=1, le=10)
    max_decisions_per_item: int = Field(default=100, ge=10)
    max_agent_repeats: int = Field(default=3, ge=1)
    stalled_days: int = Field(default=7, ge=1)
    # a work item whose Supervisor or Dev Lead gives no decision for this long (model down, decisions refused) fails
    decider_give_up_hours: int = Field(default=24, ge=1)
    # how long a task waits for a work item's graph lock before it hands its run back to the queue
    graph_lock_timeout_seconds: int = Field(default=120, ge=5)
    agent_max_steps: int = Field(default=40, ge=1)
    agent_max_seconds: int = Field(default=1200, ge=10)
    agent_max_tokens: int = Field(default=400_000, ge=1000)
    agent_tool_timeout_seconds: float = Field(default=120.0, gt=0)
    agent_observation_chars: int = Field(default=6000, ge=500)
    agent_history_chars: int = Field(default=40_000, ge=2000)
    agent_context_chars: int = Field(default=40_000, ge=2000)
    agent_recent_steps: int = Field(default=6, ge=1)
    agent_window_lines: int = Field(default=100, ge=10, le=400)
    agent_max_format_errors: int = Field(default=5, ge=1)
    agent_max_refusals: int = Field(default=10, ge=1)
    # budgets of one Planner / QA agent run (the loop stops the run when any cap is reached)
    planner_max_steps: int = Field(default=30, ge=1)
    planner_max_seconds: int = Field(default=600, ge=10)
    planner_max_tokens: int = Field(default=200_000, ge=1000)
    qa_max_steps: int = Field(default=40, ge=1)
    qa_max_seconds: int = Field(default=900, ge=10)
    qa_max_tokens: int = Field(default=250_000, ge=1000)
    repo_map_tokens: int = Field(default=1500, ge=200)
    # shared with sandboxd (`SDLC_SANDBOX_ALLOW_FIXTURES`): fixture sources are for tests only
    sandbox_allow_fixtures: bool = False
    # where the worker reaches sandboxd; unset until a stage needs the sandbox
    sandbox_url: str | None = None
    sandbox_token: SecretStr | None = None
    # the GitHub App (story 08b). Without an App id and key the publisher is the local no-op host outside production
    # and stays unavailable in production. The key is a mounted secret file, never an environment value.
    github_app_id: int | None = Field(default=None, gt=0)
    github_app_private_key_file: Path | None = None
    # the shared secret GitHub signs webhook deliveries with; unset means no webhook receiver (the poller is used)
    github_webhook_secret: SecretStr | None = None
    # the API root; GitHub Enterprise Server is `https://<host>/api/v3`
    github_api_url: str = "https://api.github.com"
    github_draft_pr: bool = False
    # comma-separated labels put on every pull request
    github_pr_labels: str = "aegis-sdlc"
    # refuse to publish when the base branch is not protected (the token could merge into it otherwise)
    github_require_protected_base: bool = True
    # a "changes requested" review on GitHub starts a rework round (otherwise it is only noted in the console)
    github_review_triggers_rework: bool = False
    github_commit_author_name: str = Field(default="Aegis SDLC", min_length=1, max_length=100)
    github_commit_author_email: str = Field(default="aegis-sdlc@users.noreply.github.com", min_length=3)
    github_http_timeout_seconds: float = Field(default=30.0, gt=0)
    # the longest a request waits out a rate limit before giving up (the stage retry or the next poll goes on)
    github_rate_limit_max_wait_seconds: int = Field(default=60, ge=0)
    # the poller runs every minute; each pull request is looked at this often when there is no webhook ...
    github_poll_seconds: int = Field(default=60, ge=30)
    # ... and this often as a safety net when webhooks are configured
    github_poll_safety_seconds: int = Field(default=900, ge=60)
    github_poll_batch: int = Field(default=25, ge=1, le=200)

    # GitLab (REST v4). The host of a repository is `repositories.host_url`; the token is a project or group access
    # token (scopes api, read_repository, write_repository): per repository from the environment variable
    # `SDLC_GITLAB_TOKEN_<OWNER>_<NAME>` (upper case, other characters as `_`), else this service-wide one.
    gitlab_token: SecretStr | None = None
    # self-managed GitLab or Azure DevOps hosts a repository may name (comma-separated `https://<host>[:port]`);
    # gitlab.com and dev.azure.com are always allowed. A host not listed is refused and never gets a token.
    code_host_urls: str = ""
    gitlab_draft_mr: bool = False
    # ask GitLab to delete the source branch when the merge request is merged
    gitlab_remove_source_branch: bool = True
    # refuse to publish when the target branch is not protected (the token could push or merge into it otherwise)
    gitlab_require_protected_base: bool = True
    gitlab_http_timeout_seconds: float = Field(default=30.0, gt=0)
    gitlab_rate_limit_max_wait_seconds: int = Field(default=60, ge=0)

    # Bitbucket Cloud (REST 2.0). The token is a repository, project or workspace access token (scopes repository,
    # repository:write, pullrequest, pullrequest:write): per repository from `SDLC_BITBUCKET_TOKEN_<OWNER>_<NAME>`, else this one.
    bitbucket_token: SecretStr | None = None
    bitbucket_draft_pr: bool = False
    # ask Bitbucket to delete the source branch when the pull request is merged
    bitbucket_close_source_branch: bool = True
    # refuse to publish when the target branch has no push or merge restriction
    bitbucket_require_protected_base: bool = True
    bitbucket_http_timeout_seconds: float = Field(default=30.0, gt=0)
    bitbucket_rate_limit_max_wait_seconds: int = Field(default=60, ge=0)

    # Azure DevOps Services (REST 7.1). The token is a PAT (scopes Code read & write, Build read): per repository from
    # `SDLC_AZURE_DEVOPS_TOKEN_<OWNER>_<NAME>` (owner is `organization/project`), else this one.
    azure_devops_token: SecretStr | None = None
    azure_devops_draft_pr: bool = False
    # the pull request offers to delete the source branch when it is completed
    azure_devops_delete_source_branch: bool = True
    # refuse to publish when no enabled, blocking branch policy applies to the target branch
    azure_devops_require_branch_policy: bool = True
    azure_devops_http_timeout_seconds: float = Field(default=30.0, gt=0)
    azure_devops_rate_limit_max_wait_seconds: int = Field(default=60, ge=0)

    # Webhook receivers of the other hosts (`/v1/webhooks/<host>`); unset means no receiver for that host (the poller is used).
    # GitLab: the secret token of the webhook (`X-Gitlab-Token`). Bitbucket Cloud: the webhook secret (`X-Hub-Signature`).
    # Azure DevOps: the basic-auth user and password of the service hook (both, the password at least 16 characters).
    gitlab_webhook_secret: SecretStr | None = None
    bitbucket_webhook_secret: SecretStr | None = None
    azure_webhook_user: str | None = None
    azure_webhook_password: SecretStr | None = None

    @field_validator(
        "gitlab_token",
        "bitbucket_token",
        "azure_devops_token",
        "gitlab_webhook_secret",
        "bitbucket_webhook_secret",
        "azure_webhook_user",
        "azure_webhook_password",
        mode="before",
    )
    @classmethod
    def _empty_token_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("github_app_id", "github_app_private_key_file", "github_webhook_secret", mode="before")
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        # compose passes every GITHUB setting, empty when it is not configured
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("sandbox_url")
    @classmethod
    def _sandbox_url(cls, value: str | None) -> str | None:
        if value is not None:
            parts = urlsplit(value)
            if parts.scheme not in ("http", "https") or not parts.netloc:
                raise ValueError("must be an http(s) URL")
        return value

    @model_validator(mode="after")
    def _no_fixtures_in_production(self) -> Self:
        if self.app_env == "production" and self.sandbox_allow_fixtures:
            raise ValueError("sandbox_allow_fixtures must be false in production")
        return self

    @model_validator(mode="after")
    def _reminder_before_timeout(self) -> Self:
        if self.needs_info_remind_hours >= self.needs_info_timeout_hours:
            raise ValueError("needs_info_remind_hours must be less than needs_info_timeout_hours")
        return self

    @model_validator(mode="after")
    def _host_webhooks(self) -> Self:
        for name in ("gitlab_webhook_secret", "bitbucket_webhook_secret", "azure_webhook_password"):
            value: SecretStr | None = getattr(self, name)
            if value is not None and len(value.get_secret_value()) < 16:
                raise ValueError(f"{name} must be at least 16 characters")
        if (self.azure_webhook_user is None) != (self.azure_webhook_password is None):
            raise ValueError("azure_webhook_user and azure_webhook_password must be set together")
        return self

    def webhook_configured(self, provider: str) -> bool:
        """True when `provider` (`github`, `gitlab`, `bitbucket` or `azure`) has a webhook receiver configured."""
        if provider == "github":
            return self.github_webhook_secret is not None
        if provider == "gitlab":
            return self.gitlab_webhook_secret is not None
        if provider == "bitbucket":
            return self.bitbucket_webhook_secret is not None
        if provider == "azure":
            return self.azure_webhook_password is not None
        return False

    @model_validator(mode="after")
    def _github(self) -> Self:
        if (self.github_app_id is None) != (self.github_app_private_key_file is None):
            raise ValueError("github_app_id and github_app_private_key_file must be set together")
        if self.github_webhook_secret is not None:
            if self.github_app_id is None:
                raise ValueError("github_webhook_secret needs the GitHub App (github_app_id)")
            if len(self.github_webhook_secret.get_secret_value()) < 16:
                raise ValueError("github_webhook_secret must be at least 16 characters")
        parts = urlsplit(self.github_api_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("github_api_url must be an http(s) URL")
        if self.app_env == "production" and parts.scheme != "https":
            raise ValueError("github_api_url must be https in production")
        return self

    @property
    def github_configured(self) -> bool:
        """True when a GitHub App id and private key file are set."""
        return self.github_app_id is not None and self.github_app_private_key_file is not None

    @field_validator("code_host_urls")
    @classmethod
    def _https_code_hosts(cls, value: str) -> str:
        for part in (p.strip() for p in value.split(",")):
            if not part:
                continue
            parts = urlsplit(part)
            if (
                parts.scheme != "https"
                or not parts.hostname
                or parts.username is not None
                or parts.password is not None
                or parts.path not in ("", "/")
                or parts.query
                or parts.fragment
            ):
                raise ValueError(f"{part!r} is not https://<host>[:port]")
        return value

    @property
    def code_hosts(self) -> frozenset[str]:
        """The listed self-managed code hosts, as `https://<host>[:port]` in lower case."""
        return frozenset(
            "https://" + urlsplit(p.strip()).netloc.lower()
            for p in self.code_host_urls.split(",")
            if p.strip()
        )

    @field_validator("app_networks")
    @classmethod
    def _cidrs(cls, value: str) -> str:
        for part in (p.strip() for p in value.split(",")):
            if part:
                try:
                    ipaddress.ip_network(part, strict=False)
                except ValueError:
                    raise ValueError(f"{part!r} is not a network like 10.20.0.0/16") from None
        return value

    @property
    def app_network_list(self) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
        """The private networks a deployed app may be on."""
        return tuple(
            ipaddress.ip_network(p.strip(), strict=False) for p in self.app_networks.split(",") if p.strip()
        )

    @field_validator("required_before_pr")
    @classmethod
    def _known_pr_checks(cls, value: str) -> str:
        known = ("dev_qa", "security_scan", "reviewer")
        unknown = [part.strip() for part in value.split(",") if part.strip() and part.strip() not in known]
        if unknown:
            raise ValueError(f"unknown checks {unknown}; choose from {list(known)}")
        return value

    @property
    def run_allowance_seconds(self) -> int:
        """How long a stage run's task may take: its agent, the decisions around it (each up to every attempt of the
        Supervisor's or the Dev Lead's model, 3), and the wait for the work item's graph lock."""
        decisions = 2 * 3 * self.llm_timeout_seconds
        return int(self.stage_timeout_seconds + decisions + self.graph_lock_timeout_seconds + 60)

    @property
    def pr_checks(self) -> tuple[str, ...]:
        """The checks required before a pull request, from the comma-separated setting."""
        return tuple(
            dict.fromkeys(part.strip() for part in self.required_before_pr.split(",") if part.strip())
        )

    @property
    def github_labels(self) -> tuple[str, ...]:
        """The pull-request labels, from the comma-separated setting."""
        return tuple(label.strip() for label in self.github_pr_labels.split(",") if label.strip())

    @model_validator(mode="after")
    def _aegis_url(self) -> Self:
        parts = urlsplit(self.aegis_base_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError("aegis_base_url must be an http(s) URL")
        if self.app_env == "production" and parts.scheme != "https":
            raise ValueError("aegis_base_url must be https in production")
        return self

    @field_validator("database_url")
    @classmethod
    def _async_driver(cls, value: SecretStr) -> SecretStr:
        # the sync driver would block the event loop; refuse it at start-up rather than at first query
        if not value.get_secret_value().startswith("postgresql+asyncpg://"):
            raise ValueError("must start with postgresql+asyncpg://")
        return value


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, read from the environment on first use."""
    return Settings()


class SandboxdSettings(BaseSettings):
    """Settings of sandboxd, the process that owns the Docker socket (`SDLC_SANDBOX_*`).

    Separate from `Settings` because sandboxd has no database, queue or signing key and must not
    be given them.
    """

    model_config = SettingsConfigDict(env_prefix="SDLC_", extra="ignore", frozen=True)

    app_env: AppEnv
    sandbox_token: SecretStr = Field(min_length=16)
    # key -> pinned image reference, as JSON; must include `workspace`
    sandbox_images: dict[str, str]
    sandbox_ws_network: str = Field(default="sdlc-sb-ws", min_length=1)
    sandbox_deps_network: str = Field(default="sdlc-sb-deps", min_length=1)
    sandbox_ws_proxy: str = "http://sdlc-egress-ws:3128"
    sandbox_deps_proxy: str = "http://sdlc-egress-deps:3128"
    # fixture repositories are for tests; sandboxd refuses to run with them in production
    sandbox_allow_fixtures: bool = False
    sandbox_max_workspaces: int = Field(default=10, gt=0)
    sandbox_run_timeout_max: int = Field(default=3600, ge=10)

    @field_validator("sandbox_images")
    @classmethod
    def _pinned_images(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_images(value)

    @model_validator(mode="after")
    def _no_fixtures_in_production(self) -> Self:
        if self.app_env == "production" and self.sandbox_allow_fixtures:
            raise ValueError("sandbox_allow_fixtures must be false in production")
        return self

    @model_validator(mode="after")
    def _distinct_networks(self) -> Self:
        if self.sandbox_ws_network == self.sandbox_deps_network:
            raise ValueError("the workspace and deps networks must differ")
        return self


@lru_cache
def get_sandboxd_settings() -> SandboxdSettings:
    """Return sandboxd's settings, read from the environment on first use."""
    return SandboxdSettings()
