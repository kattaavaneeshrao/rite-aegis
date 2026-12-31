"""SQLAlchemy 2.0 typed models.

The Alembic revision in `migrations/versions` is hand-written and spells every constraint out;
an integration test compares it with this metadata so they cannot drift.
"""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from aegis_sdlc.core.domain import (
    EventType,
    GitProvider,
    RepoHost,
    Stage,
    StageRunStatus,
    StepKind,
    WorkItemStatus,
)
from aegis_sdlc.core.json_types import JsonValue


def _in_list(column: str, values: list[str]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    """Declarative base for every table."""


_NOW = sa.text("now()")
_TS = sa.TIMESTAMP(timezone=True)
_UUID_PK = sa.text("gen_random_uuid()")


class Client(Base):
    """A product that sends us work (for now only Aegis)."""

    __tablename__ = "clients"

    id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    name: Mapped[str] = mapped_column(sa.Text)
    webhook_url: Mapped[str] = mapped_column(sa.Text)
    jwks_url: Mapped[str] = mapped_column(sa.Text)
    enabled: Mapped[bool] = mapped_column(server_default=sa.true())
    stopped: Mapped[bool] = mapped_column(server_default=sa.false())
    stop_reason: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class Repository(Base):
    """A repository a client may have work done in."""

    __tablename__ = "repositories"
    __table_args__ = (
        sa.CheckConstraint(_in_list("host", [h.value for h in RepoHost]), name="ck_repositories_host"),
        sa.CheckConstraint(
            _in_list("provider", [p.value for p in GitProvider]), name="ck_repositories_provider"
        ),
        sa.UniqueConstraint("client_id", "host", "owner", "name", name="uq_repositories_client_repo"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    client_id: Mapped[str] = mapped_column(sa.ForeignKey("clients.id"))
    host: Mapped[str] = mapped_column(sa.Text)
    owner: Mapped[str] = mapped_column(sa.Text)
    name: Mapped[str] = mapped_column(sa.Text)
    default_base_branch: Mapped[str] = mapped_column(sa.Text)
    # the code host: `github` (the App), `gitlab`, `bitbucket` or `azure`; `host` stays `github` for every row (its constraint is older)
    provider: Mapped[str] = mapped_column(sa.Text, default="github", server_default="github")
    # the host: `https://gitlab.com` or a self-managed GitLab, `https://bitbucket.org`, `https://dev.azure.com`; unset for GitHub
    host_url: Mapped[str | None] = mapped_column(sa.Text)
    allowed: Mapped[bool] = mapped_column(server_default=sa.true())
    installation_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    protected_paths: Mapped[list[str]] = mapped_column(pg.JSONB, server_default=sa.text("'[]'::jsonb"))
    # where workspaces are filled from: `fixture:<name>` (tests) or `https://github.com/<owner>/<repo>`
    source: Mapped[str | None] = mapped_column(sa.Text)
    # a `BuildOverride` (image, install, test, format) that wins over detection; set with `repo set-build`
    build_override: Mapped[dict[str, JsonValue] | None] = mapped_column(pg.JSONB)
    # the app profile that Pre QA and Post QA test: the base URL; only its scheme and host may be reached
    app_url: Mapped[str | None] = mapped_column(sa.Text)
    # optional: a URL whose body contains the deployed commit
    app_version_url: Mapped[str | None] = mapped_column(sa.Text)
    # whether the app tool may send methods other than GET and HEAD
    app_write_allowed: Mapped[bool] = mapped_column(server_default=sa.false())
    # optional: the name of an environment variable that holds an `Authorization` header value
    app_auth_env: Mapped[str | None] = mapped_column(sa.Text)
    # a `PreviewProfile` (image, install, start, url, paths): the tester screenshots these pages of the app built
    # from base and from the change; set with `repo set-preview`
    preview: Mapped[dict[str, JsonValue] | None] = mapped_column(pg.JSONB)
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class RepositoryApp(Base):
    """The app profile of one environment of a repository (the `app_*` columns of the repository are the default)."""

    __tablename__ = "repository_apps"
    __table_args__ = (
        sa.UniqueConstraint("repository_id", "environment", name="uq_repository_apps_environment"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    repository_id: Mapped[uuid.UUID] = mapped_column(sa.ForeignKey("repositories.id"))
    environment: Mapped[str] = mapped_column(sa.Text)
    app_url: Mapped[str] = mapped_column(sa.Text)
    app_version_url: Mapped[str | None] = mapped_column(sa.Text)
    app_write_allowed: Mapped[bool] = mapped_column(server_default=sa.false())
    app_auth_env: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class WorkItem(Base):
    """One approved code fix on its way to a pull request."""

    __tablename__ = "work_items"
    __table_args__ = (
        sa.UniqueConstraint("client_id", "idempotency_key", name="uq_work_items_client_idempotency"),
        # an approval starts one work item (rows from before this rule that repeat an approval have it false)
        sa.Index(
            "uq_work_items_client_approval",
            "client_id",
            "approval_id",
            unique=True,
            postgresql_where=sa.text("approval_claimed"),
        ),
        sa.CheckConstraint(
            _in_list("status", [s.value for s in WorkItemStatus]), name="ck_work_items_status"
        ),
        sa.CheckConstraint(
            "next_status IS NULL OR " + _in_list("next_status", [s.value for s in WorkItemStatus]),
            name="ck_work_items_next_status",
        ),
        sa.CheckConstraint("round BETWEEN 0 AND 3", name="ck_work_items_round"),
        sa.Index("ix_work_items_repository_status", "repository_id", "status"),
        sa.Index("ix_work_items_created_at", "created_at"),
        sa.Index("ix_work_items_queued", "queued_at", postgresql_where=sa.text("next_status IS NOT NULL")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    client_id: Mapped[str] = mapped_column(sa.ForeignKey("clients.id"))
    idempotency_key: Mapped[str] = mapped_column(sa.Text)
    # hex SHA-256 of the canonical request JSON: the same key with another body is a conflict
    request_hash: Mapped[str] = mapped_column(sa.Text)
    incident_id: Mapped[str] = mapped_column(sa.Text)
    diagnosis_id: Mapped[str] = mapped_column(sa.Text)
    plan_id: Mapped[str] = mapped_column(sa.Text)
    approval_id: Mapped[str] = mapped_column(sa.Text)
    # whether this item holds its approval (false only on older rows that repeat one); the unique index covers these
    approval_claimed: Mapped[bool] = mapped_column(default=True, server_default=sa.true())
    approver: Mapped[str] = mapped_column(sa.Text)
    requester: Mapped[str] = mapped_column(sa.Text)
    repository_id: Mapped[uuid.UUID | None] = mapped_column(
        pg.UUID(as_uuid=True), sa.ForeignKey("repositories.id")
    )
    repo_full_name: Mapped[str] = mapped_column(sa.Text)
    # the `host` the request named (github, gitlab, bitbucket, azure); intake checks it against the repository's provider
    repo_host: Mapped[str | None] = mapped_column(sa.Text)
    # the environment of the repository the request named; its app profile is the one Pre QA, Post QA and the deployment check use
    environment: Mapped[str | None] = mapped_column(sa.Text)
    base_branch: Mapped[str] = mapped_column(sa.Text)
    acceptance_check: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text)
    round: Mapped[int] = mapped_column(server_default=sa.text("0"))
    reproducible: Mapped[bool | None] = mapped_column()
    not_reproducible_reason: Mapped[str | None] = mapped_column(sa.Text)
    branch_name: Mapped[str | None] = mapped_column(sa.Text)
    pr_number: Mapped[int | None] = mapped_column()
    pr_url: Mapped[str | None] = mapped_column(sa.Text)
    # the commit the pull request's branch was last published at; a CI result for any other commit is stale
    head_sha: Mapped[str | None] = mapped_column(sa.Text)
    # what CI last said about `head_sha` (`running`, `green` or `red`), so a step note is written once per change
    ci_state: Mapped[str | None] = mapped_column(sa.Text)
    # when the poller last looked at the pull request (bulk-updated, so it never bumps `version`)
    git_polled_at: Mapped[datetime | None] = mapped_column(_TS)
    # rejection or failure reason code, and its detail
    reason: Mapped[str | None] = mapped_column(sa.Text)
    reason_detail: Mapped[str | None] = mapped_column(sa.Text)
    # the status the item waits to enter; only `admit` turns it into `status` (slot limit, stops)
    next_status: Mapped[str | None] = mapped_column(sa.Text)
    queued_at: Mapped[datetime | None] = mapped_column(_TS)
    # created separately (use_alter): stage_runs also points back at work_items
    current_stage_run_id: Mapped[uuid.UUID | None] = mapped_column(
        pg.UUID(as_uuid=True),
        sa.ForeignKey("stage_runs.id", use_alter=True, name="fk_work_items_current_stage_run"),
    )
    # what changed, why and which tests were added; replaced as a whole, never mutated in place
    summary: Mapped[dict[str, JsonValue] | None] = mapped_column(pg.JSONB)
    findings: Mapped[list[JsonValue] | None] = mapped_column(pg.JSONB)
    # the `BuildPlan` the tester last detected for this item
    build_plan: Mapped[dict[str, JsonValue] | None] = mapped_column(pg.JSONB)
    # when `intake.check` was last sent (at creation, then by the tick), so a re-send is not repeated every tick
    intake_dispatched_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    updated_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW, onupdate=sa.func.now())
    version: Mapped[int] = mapped_column(server_default=sa.text("1"))
    # a run the Supervisor deferred: `admit` leaves the item queued until then
    wait_until: Mapped[datetime | None] = mapped_column(_TS)
    # the last Supervisor or Dev Lead decision written on the item (a step run again does not write it twice)
    last_decision_id: Mapped[str | None] = mapped_column(sa.Text)
    # since when the item waits for its Supervisor's or Dev Lead's model; cleared by the next decision
    decider_waiting_since: Mapped[datetime | None] = mapped_column(_TS)
    # when the Supervisor or the Dev Lead last decided (a signal taken later was not acted on yet)
    last_decision_at: Mapped[datetime | None] = mapped_column(_TS)
    # when the item's graph is to be woken again (its decider's model gave no decision); sent by the tick when due
    wake_at: Mapped[datetime | None] = mapped_column(_TS)

    # optimistic lock: a stale writer gets StaleDataError instead of overwriting a newer state
    __mapper_args__ = {"version_id_col": version, "eager_defaults": True}


class StageRun(Base):
    """One execution of a stage for a work item (a retry or a new round is a new row)."""

    __tablename__ = "stage_runs"
    __table_args__ = (
        sa.CheckConstraint(_in_list("stage", [s.value for s in Stage]), name="ck_stage_runs_stage"),
        sa.CheckConstraint(
            _in_list("status", [s.value for s in StageRunStatus]), name="ck_stage_runs_status"
        ),
        sa.Index("ix_stage_runs_work_item_dispatched", "work_item_id", "dispatched_at"),
        sa.Index("ix_stage_runs_deadline", "deadline_at", postgresql_where=sa.text("status = 'running'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    stage: Mapped[str] = mapped_column(sa.Text)
    round: Mapped[int] = mapped_column()
    attempt: Mapped[int] = mapped_column(server_default=sa.text("1"))
    status: Mapped[str] = mapped_column(sa.Text)
    dispatched_at: Mapped[datetime] = mapped_column(_TS)
    started_at: Mapped[datetime | None] = mapped_column(_TS)
    deadline_at: Mapped[datetime | None] = mapped_column(_TS)
    finished_at: Mapped[datetime | None] = mapped_column(_TS)
    result: Mapped[dict[str, JsonValue] | None] = mapped_column(pg.JSONB)


class Question(Base):
    """A question the service asked the client, and the answer once it arrives."""

    __tablename__ = "questions"
    __table_args__ = (
        # at most one open question per work item
        sa.Index(
            "uq_questions_one_open",
            "work_item_id",
            unique=True,
            postgresql_where=sa.text("answered_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    stage: Mapped[str] = mapped_column(sa.Text)
    round: Mapped[int] = mapped_column()
    question: Mapped[str] = mapped_column(sa.Text)
    # the status to queue once the question is answered
    resume_status: Mapped[str] = mapped_column(sa.Text)
    asked_at: Mapped[datetime] = mapped_column(_TS)
    answered_at: Mapped[datetime | None] = mapped_column(_TS)
    answer: Mapped[str | None] = mapped_column(sa.Text)
    answered_by: Mapped[str | None] = mapped_column(sa.Text)
    reminders_sent: Mapped[int] = mapped_column(server_default=sa.text("0"))
    last_reminded_at: Mapped[datetime | None] = mapped_column(_TS)


class WorkItemEvent(Base):
    """Outbox row: an event to deliver to the client, retried until delivered."""

    __tablename__ = "work_item_events"
    __table_args__ = (
        sa.CheckConstraint(_in_list("type", [t.value for t in EventType]), name="ck_work_item_events_type"),
        sa.Index(
            "ix_work_item_events_pending",
            "next_attempt_at",
            postgresql_where=sa.text("delivered_at IS NULL"),
        ),
    )

    event_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    client_id: Mapped[str] = mapped_column(sa.ForeignKey("clients.id"))
    type: Mapped[str] = mapped_column(sa.Text)
    payload: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB)
    occurred_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    delivered_at: Mapped[datetime | None] = mapped_column(_TS)
    attempts: Mapped[int] = mapped_column(server_default=sa.text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    # set when the work item's events were parked (delivery gave up); cleared by an operator's replay
    parked_at: Mapped[datetime | None] = mapped_column(_TS)


class RequestNonce(Base):
    """A `jti` already seen, so a captured request cannot be replayed."""

    __tablename__ = "request_nonces"
    __table_args__ = (sa.Index("ix_request_nonces_expires_at", "expires_at"),)

    jti: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    client_id: Mapped[str] = mapped_column(sa.Text)
    expires_at: Mapped[datetime] = mapped_column(_TS)


class StepLogRow(Base):
    """One entry of the hash-chained step log."""

    __tablename__ = "step_log"
    __table_args__ = (
        sa.CheckConstraint(_in_list("kind", [k.value for k in StepKind]), name="ck_step_log_kind"),
        sa.UniqueConstraint("hash", name="uq_step_log_hash"),
        sa.Index("ix_step_log_incident_key", "incident_key"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=True)
    work_item_id: Mapped[uuid.UUID | None] = mapped_column(
        pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id")
    )
    stage: Mapped[str] = mapped_column(sa.Text)
    round: Mapped[int] = mapped_column()
    kind: Mapped[str] = mapped_column(sa.Text)
    input: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB)
    rationale: Mapped[str] = mapped_column(sa.Text)
    decision: Mapped[str] = mapped_column(sa.Text)
    output: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB)
    at: Mapped[datetime] = mapped_column(_TS)
    prev_hash: Mapped[str] = mapped_column(sa.Text)
    hash: Mapped[str] = mapped_column(sa.Text)
    # the Aegis incident key (the work item's incident_id), so the audit ledger can be read per incident
    incident_key: Mapped[str | None] = mapped_column(sa.Text)


class Control(Base):
    """Operator switches. The migration inserts the single `global` row."""

    __tablename__ = "control"

    key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    stopped: Mapped[bool] = mapped_column()
    reason: Mapped[str | None] = mapped_column(sa.Text)
    changed_by: Mapped[str | None] = mapped_column(sa.Text)
    changed_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class Workspace(Base):
    """The sandbox workspace of a work item: at most one, released when the item ends."""

    __tablename__ = "workspaces"

    work_item_id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"), primary_key=True
    )
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    base_commit: Mapped[str | None] = mapped_column(sa.Text)
    released_at: Mapped[datetime | None] = mapped_column(_TS)


class Revision(Base):
    """One accepted proposal: the complete edit set against base, as a diff."""

    __tablename__ = "revisions"
    __table_args__ = (sa.UniqueConstraint("work_item_id", "number", name="uq_revisions_work_item_number"),)

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    round: Mapped[int] = mapped_column()
    number: Mapped[int] = mapped_column()
    summary: Mapped[str] = mapped_column(sa.Text)
    # [{path, action, added, removed}]
    files: Mapped[list[JsonValue]] = mapped_column(pg.JSONB)
    # redacted, at most 1 MB
    diff: Mapped[str] = mapped_column(sa.Text)
    findings: Mapped[list[JsonValue]] = mapped_column(pg.JSONB)
    accepted: Mapped[bool] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class TestRun(Base):
    """One sandbox test run of one side of a work item. A finished `base` row is the cached baseline."""

    __test__ = False  # not a pytest class, despite the name
    __tablename__ = "test_runs"
    __table_args__ = (
        sa.CheckConstraint(_in_list("side", ["base", "work"]), name="ck_test_runs_side"),
        sa.CheckConstraint(_in_list("status", ["finished", "error"]), name="ck_test_runs_status"),
        sa.Index("ix_test_runs_work_item_side", "work_item_id", "side", "base_commit"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    stage_run_id: Mapped[uuid.UUID | None] = mapped_column(
        pg.UUID(as_uuid=True), sa.ForeignKey("stage_runs.id")
    )
    side: Mapped[str] = mapped_column(sa.Text)
    base_commit: Mapped[str] = mapped_column(sa.Text)
    # the latest accepted revision a work run saw; null for base
    revision_number: Mapped[int | None] = mapped_column()
    plan: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB)
    status: Mapped[str] = mapped_column(sa.Text)
    install_exit_code: Mapped[int | None] = mapped_column()
    exit_code: Mapped[int | None] = mapped_column()
    timed_out: Mapped[bool] = mapped_column(server_default=sa.false())
    # counts and up to 500 failing ids, for people
    summary: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB)
    # every parsed test id with its status: what a cached base is compared against
    results: Mapped[dict[str, JsonValue] | None] = mapped_column(pg.JSONB)
    # redacted
    output_tail: Mapped[str] = mapped_column(sa.Text, server_default="")
    started_at: Mapped[datetime] = mapped_column(_TS)
    finished_at: Mapped[datetime] = mapped_column(_TS)


class Screenshot(Base):
    """One page of the app built from one side of a work item, as the tester saw it: the PNG, or why there is none."""

    __tablename__ = "screenshots"
    __table_args__ = (
        sa.CheckConstraint(_in_list("side", ["base", "work"]), name="ck_screenshots_side"),
        sa.Index("ix_screenshots_work_item", "work_item_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        pg.UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=_UUID_PK
    )
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    stage_run_id: Mapped[uuid.UUID | None] = mapped_column(
        pg.UUID(as_uuid=True), sa.ForeignKey("stage_runs.id")
    )
    side: Mapped[str] = mapped_column(sa.Text)
    # the page's place in the preview profile, and its path
    ordinal: Mapped[int] = mapped_column()
    page_path: Mapped[str] = mapped_column(sa.Text)
    # the HTTP status the page answered with, and its title
    page_status: Mapped[int | None] = mapped_column()
    title: Mapped[str | None] = mapped_column(sa.Text)
    # set when there is no PNG (the app did not start, the page failed) or when the page loaded with an error
    error: Mapped[str | None] = mapped_column(sa.Text)
    png: Mapped[bytes | None] = mapped_column(sa.LargeBinary)
    sha256: Mapped[str | None] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class GithubDelivery(Base):
    """A webhook delivery already received (by the host's delivery id), so a redelivery is not handled twice."""

    __tablename__ = "github_deliveries"
    __table_args__ = (sa.Index("ix_github_deliveries_received_at", "received_at"),)

    delivery_id: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    event: Mapped[str] = mapped_column(sa.Text)
    repository: Mapped[str] = mapped_column(sa.Text)
    received_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    # the code host that sent it; the ids of the other hosts are stored as `<provider>:<id>`
    provider: Mapped[str] = mapped_column(sa.Text, default="github", server_default="github")


class InboxSignal(Base):
    """An outside signal kept for a work item's graph until the Supervisor sees it (`taken_at` set then)."""

    __tablename__ = "item_inbox"
    __table_args__ = (
        sa.Index("ix_item_inbox_waiting", "work_item_id", "id", postgresql_where=sa.text("taken_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=True)
    work_item_id: Mapped[uuid.UUID] = mapped_column(pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id"))
    signal: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB)
    received_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)
    taken_at: Mapped[datetime | None] = mapped_column(_TS)
    # with the graph switched off: when the v5 flow applied it (it is never applied twice)
    handed_over_at: Mapped[datetime | None] = mapped_column(_TS)


class SupervisorLesson(Base):
    """A lesson the Supervisor kept when a work item ended, for later work items of the same repository or incident."""

    __tablename__ = "supervisor_memory"
    __table_args__ = (
        sa.CheckConstraint(_in_list("scope", ["repository", "incident"]), name="ck_supervisor_memory_scope"),
        sa.Index("ix_supervisor_memory_key", "scope", "key", "id"),
    )

    id: Mapped[int] = mapped_column(sa.BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(sa.Text)
    key: Mapped[str] = mapped_column(sa.Text)
    lesson: Mapped[str] = mapped_column(sa.Text)
    work_item_id: Mapped[uuid.UUID | None] = mapped_column(
        pg.UUID(as_uuid=True), sa.ForeignKey("work_items.id")
    )
    created_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW)


class SubLedger(Base):
    """The consolidated record of one incident, rebuilt after each committed decision."""

    __tablename__ = "sub_ledger"
    __table_args__ = (
        sa.CheckConstraint(
            _in_list("status", ["open", "resolved", "closed", "reopened", "failed"]),
            name="ck_sub_ledger_status",
        ),
    )

    # one record per (client, incident): two clients may use the same incident key
    client_id: Mapped[str] = mapped_column(sa.ForeignKey("clients.id"), primary_key=True)
    incident_key: Mapped[str] = mapped_column(sa.Text, primary_key=True)
    # problem, attempts, per-stage outcome, pull request, deployment, post QA, final status and closure
    data: Mapped[dict[str, JsonValue]] = mapped_column(pg.JSONB, server_default=sa.text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(sa.Text, server_default="open")
    updated_at: Mapped[datetime] = mapped_column(_TS, server_default=_NOW, onupdate=sa.func.now())
