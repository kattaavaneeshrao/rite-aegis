"""`aegis-sdlc`: operate the SDLC service.

aegis-sdlc serve                          run the REST API
aegis-sdlc console                        run the local-only live console API (SDLC_CONSOLE_ENABLED=true)
aegis-sdlc sandboxd                       run the sandbox API (the only process with the Docker socket)
aegis-sdlc migrate                        apply database migrations
aegis-sdlc worker                         run the Celery worker
aegis-sdlc beat                           run the Celery beat scheduler
aegis-sdlc generate-signing-key --out P   write a new Ed25519 private key (PEM) to P
aegis-sdlc verify-step-log                recompute the step-log hash chain
aegis-sdlc stop --reason T --by NAME      pause all work (running stages finish; nothing new starts)
aegis-sdlc resume --by NAME               resume all work
aegis-sdlc client add|list|stop|resume    manage the products allowed to send work
aegis-sdlc repo add|list|disallow|set-source|set-build|set-app  manage the repositories each client may use
                                          (repo add --provider gitlab|bitbucket|azure [--host-url https://<host>])
aegis-sdlc repo github-check OWNER NAME   check the GitHub App on a repository: installation, base branch protection
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import sqlalchemy as sa
import typer
import uvicorn
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.config import get_sandboxd_settings, get_settings
from aegis_sdlc.core.database import create_engine, create_session_factory
from aegis_sdlc.core.domain import GitProvider
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.core.logs import configure_logging
from aegis_sdlc.db import migrate as migrations
from aegis_sdlc.integrations.app_address import check_app_url
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.repositories import supervisor_memory as memory
from aegis_sdlc.security.keys import generate_private_key_pem
from aegis_sdlc.services import control, repo_registry, usage
from aegis_sdlc.services.step_log import verify_chain
from aegis_sdlc.tasks.dispatch import CeleryDispatcher
from aegis_sdlc.workspace.detect import BuildOverride
from aegis_sdlc.workspace.preview import MAX_PAGES, PreviewProfile

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)


@app.callback()
def _logs() -> None:
    """Warnings and errors go to stderr as text; what a command prints goes to stdout."""
    configure_logging("WARNING", "text")


client_app = typer.Typer(no_args_is_help=True, add_completion=False, help="Manage clients.")
repo_app = typer.Typer(no_args_is_help=True, add_completion=False, help="Manage allowed repositories.")
item_app = typer.Typer(no_args_is_help=True, add_completion=False, help="Look at work items (read only).")
events_app = typer.Typer(no_args_is_help=True, help="The events sent to clients.")
lessons_app = typer.Typer(
    no_args_is_help=True, add_completion=False, help="Read and delete the lessons the Supervisor kept."
)
app.add_typer(client_app, name="client")
app.add_typer(repo_app, name="repo")
app.add_typer(item_app, name="item")
app.add_typer(lessons_app, name="lessons")
app.add_typer(events_app, name="events")


@events_app.command("parked")
def events_parked() -> None:
    """Work items whose events delivery gave up on (72 hours or 50 failed attempts), longest parked first."""

    async def read(session: AsyncSession) -> list[events_repo.ParkedItem]:
        return await events_repo.parked_items(session)

    rows = _in_session(read)
    if not rows:
        typer.echo("no parked events")
        return
    for row in rows:
        typer.echo(
            f"{row.work_item_id} {row.client_id:<16} {row.events:>4} events  parked {row.parked_at:%Y-%m-%d %H:%M}"
            f"  {row.attempts} attempts  {row.last_error or ''}"
        )


@events_app.command("replay")
def events_replay(
    work_item_id: Annotated[str, typer.Argument(help="the work item's id (from `events parked`)")],
) -> None:
    """Deliver a work item's parked events again, in order (once the client can take them)."""
    try:
        item_id = uuid.UUID(work_item_id)
    except ValueError:
        raise _fail("not a work item id") from None

    async def replay(session: AsyncSession) -> int:
        return await events_repo.replay_item(session, item_id, datetime.now(UTC))

    count = _in_session(replay)
    if count == 0:
        raise _fail(f"no undelivered events for {work_item_id}")
    typer.echo(f"{count} events of {work_item_id} will be delivered again")


@item_app.command("checkpoints")
def item_checkpoints(work_item_id: Annotated[str, typer.Argument(help="the work item's id")]) -> None:
    """List the LangGraph checkpoints of a work item: its graph and its agents' own threads, oldest first."""

    async def read(session: AsyncSession) -> list[tuple[str, str, str, str, str]]:
        rows = await session.execute(
            sa.text(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, coalesce(metadata->>'step', ''), "
                "coalesce(metadata->>'source', '') FROM checkpoints "
                "WHERE thread_id = :id OR thread_id LIKE :prefix ORDER BY thread_id, checkpoint_id"
            ),
            {"id": work_item_id, "prefix": f"{work_item_id}:%"},
        )
        return [(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    try:
        rows = _in_session(read)
    except ProgrammingError:
        raise _fail("no checkpoints yet: the graph has not run on this database") from None
    if not rows:
        typer.echo("no checkpoints for this work item (none yet, or deleted after the retention period)")
        return
    for thread, namespace, checkpoint, step, source in rows:
        where = "graph" if thread == work_item_id else "agent " + thread.removeprefix(f"{work_item_id}:")
        typer.echo(f"{where:<40} {namespace or '-':<24} step {step:>4} {source:<8} {checkpoint}")


@lessons_app.command("list")
def lessons_list(
    repository: Annotated[str | None, typer.Option(help="only this repository's (owner/name)")] = None,
    incident: Annotated[str | None, typer.Option(help="only this incident's")] = None,
    limit: Annotated[int, typer.Option(help="how many, newest first")] = 100,
) -> None:
    """List the lessons the Supervisor kept from resolved work items, newest first."""
    scope, key = (
        (memory.REPOSITORY, repository)
        if repository
        else (memory.INCIDENT, incident)
        if incident
        else (None, None)
    )

    async def read(session: AsyncSession) -> list[memory.Lesson]:
        return await memory.listed(session, scope=scope, key=key, limit=limit)

    try:
        rows = _in_session(read)
    except ProgrammingError:
        raise _fail("no lessons table: run the migrations") from None
    if not rows:
        typer.echo("no lessons kept")
        return
    for row in rows:
        typer.echo(f"{row.id:>6} {row.created_at:%Y-%m-%d} {row.scope:<10} {row.key:<30} {row.lesson}")


@lessons_app.command("delete")
def lessons_delete(
    lesson_id: Annotated[int, typer.Argument(help="the lesson's id (from `lessons list`)")],
) -> None:
    """Delete one kept lesson (the Supervisor no longer reads it)."""

    async def remove(session: AsyncSession) -> bool:
        return await memory.delete(session, lesson_id)

    if not _in_session(remove):
        raise _fail(f"no lesson {lesson_id}")
    typer.echo(f"lesson {lesson_id} deleted")


@app.command()
def tokens(
    since: Annotated[str, typer.Option(help="from this day on (YYYY-MM-DD, UTC)")],
) -> None:
    """Model tokens used since a day, by client, repository, agent (or decider) and model, most first."""
    try:
        start = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        raise _fail("--since must be a day as YYYY-MM-DD") from None

    async def read(session: AsyncSession) -> list[usage.TokenUse]:
        return await usage.token_use(session, start)

    rows = _in_session(read)
    if not rows:
        typer.echo("no model tokens recorded since then")
        return
    typer.echo(f"{'client':<16} {'repository':<32} {'agent':<18} {'model':<24} {'tokens':>12}")
    for row in rows:
        typer.echo(f"{row.client:<16} {row.repository:<32} {row.agent:<18} {row.model:<24} {row.tokens:>12}")
    typer.echo(f"{'total':<93} {sum(r.tokens for r in rows):>12}")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="interface to bind")] = "0.0.0.0",  # noqa: S104 container default
    port: Annotated[int, typer.Option(help="port to listen on")] = 8000,
) -> None:
    """Run the REST API."""
    uvicorn.run("aegis_sdlc.main:create_app", factory=True, host=host, port=port)


@app.command()
def console(
    host: Annotated[str, typer.Option(help="interface to bind (keep it loopback)")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="port to listen on")] = 8095,
) -> None:
    """Run the local-only live console API (no sign-in; needs SDLC_CONSOLE_ENABLED=true)."""
    if not get_settings().console_enabled:
        raise _fail(
            "the console is off: set SDLC_CONSOLE_ENABLED=true to run it (local testing only, no sign-in)"
        )
    if host not in {"127.0.0.1", "localhost", "::1"}:
        typer.echo(
            f"warning: {host} is not loopback; the console has NO sign-in, so anyone who can reach it controls the service",
            err=True,
        )
    uvicorn.run("aegis_sdlc.console.app:create_console_app", factory=True, host=host, port=port)


@app.command()
def sandboxd(
    host: Annotated[str, typer.Option(help="interface to bind")] = "0.0.0.0",  # noqa: S104 container default
    port: Annotated[int, typer.Option(help="port to listen on")] = 8080,
) -> None:
    """Run the sandbox API. Needs the Docker socket; never expose it beyond the control network."""
    try:
        get_sandboxd_settings()
    except ValidationError as exc:
        # name the failing settings, never their values (the token is one)
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
        raise _fail(f"sandboxd settings are invalid: {problems}") from exc
    uvicorn.run("aegis_sdlc.sandbox.api:create_sandbox_app", factory=True, host=host, port=port)


@app.command()
def migrate(revision: Annotated[str, typer.Option(help="target revision")] = "head") -> None:
    """Apply database migrations."""
    migrations.upgrade(get_settings().database_url.get_secret_value(), revision)
    typer.echo(f"database is at {revision}")


@app.command()
def worker(concurrency: Annotated[int, typer.Option(help="worker processes")] = 2) -> None:
    """Run the Celery worker."""
    from aegis_sdlc.celery_app import celery_app

    celery_app.worker_main(["worker", "--loglevel=INFO", f"--concurrency={concurrency}"])


@app.command()
def beat() -> None:
    """Run the Celery beat scheduler (timeouts, reminders and the outbox sweep)."""
    from aegis_sdlc.celery_app import celery_app

    # the image runs as an unprivileged user that cannot write to the working directory, where beat keeps its schedule
    schedule = os.environ.get("SDLC_BEAT_SCHEDULE_FILE", "/tmp/celerybeat-schedule")  # noqa: S108
    celery_app.start(["beat", "--loglevel=INFO", "--schedule", schedule])


@app.command("generate-signing-key")
def generate_signing_key(
    out: Annotated[Path, typer.Option("--out", help="where to write the PEM file")],
) -> None:
    """Write a new Ed25519 private key; refuses to overwrite an existing file."""
    pem = generate_private_key_pem()
    # O_EXCL: never replace a key that is already in use; 0600: owner only
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        typer.echo(f"{out} already exists; refusing to overwrite it", err=True)
        raise typer.Exit(code=1) from exc
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    typer.echo(f"wrote {out}")


async def _verify() -> tuple[bool, int | None]:
    engine = create_engine(get_settings())
    try:
        async with create_session_factory(engine)() as session:
            return await verify_chain(session)
    finally:
        await engine.dispose()


@app.command("verify-step-log")
def verify_step_log() -> None:
    """Recompute the step-log hash chain; exits 1 and names the first bad row if it is broken."""
    ok, first_bad = asyncio.run(_verify())
    if ok:
        typer.echo("step log chain is intact")
        return
    typer.echo(f"step log chain is broken at row {first_bad}", err=True)
    raise typer.Exit(code=1)


def _in_session[T](work: Callable[[AsyncSession], Awaitable[T]]) -> T:
    """Run `work` in one transaction on its own engine and commit if it returns."""

    async def go() -> T:
        engine = create_engine(get_settings())
        try:
            async with create_session_factory(engine)() as session, session.begin():
                return await work(session)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code=1)


def _bad_parameter(check: Callable[[str], str], value: str) -> str:
    try:
        return check(value)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


def _http_url(value: str) -> str:
    return _bad_parameter(repo_registry.http_url, value)


def _app_url(value: str) -> str:
    return _bad_parameter(repo_registry.app_url, value)


def _optional_app_url(value: str | None) -> str | None:
    return None if value is None else _app_url(value)


@client_app.command("add")
def client_add(
    client_id: Annotated[
        str, typer.Argument(help="short id, also the `iss` of its tokens (for example aegis)")
    ],
    name: Annotated[str, typer.Argument(help="display name")],
    webhook_url: Annotated[str, typer.Argument(help="where signed events are POSTed", callback=_http_url)],
    jwks_url: Annotated[str, typer.Argument(help="where its public keys are published", callback=_http_url)],
) -> None:
    """Register a client."""

    async def work(session: AsyncSession) -> None:
        await clients_repo.add(
            session, client_id=client_id, name=name, webhook_url=webhook_url, jwks_url=jwks_url
        )

    try:
        _in_session(work)
    except IntegrityError as exc:
        raise _fail(f"client {client_id} already exists") from exc
    typer.echo(f"added client {client_id}")


@client_app.command("list")
def client_list() -> None:
    """List clients."""

    async def work(session: AsyncSession) -> list[str]:
        return [
            f"{c.id}	{c.name}	{'stopped: ' + (c.stop_reason or '') if c.stopped else 'running'}"
            f"	{'enabled' if c.enabled else 'disabled'}"
            for c in await clients_repo.list_all(session)
        ]

    for line in _in_session(work):
        typer.echo(line)


async def _change_stop(client_id: str | None, *, stopped: bool, by: str, reason: str | None) -> bool:
    engine = create_engine(get_settings())
    try:
        factory = create_session_factory(engine)
        dispatcher = CeleryDispatcher()
        if client_id is None:
            await control.set_global_stop(
                factory, stopped=stopped, by=by, reason=reason, dispatcher=dispatcher
            )
            return True
        return await control.set_client_stop(
            factory, client_id=client_id, stopped=stopped, by=by, reason=reason, dispatcher=dispatcher
        )
    finally:
        await engine.dispose()


def _set_stopped(client_id: str, *, stopped: bool, reason: str | None) -> None:
    if not asyncio.run(_change_stop(client_id, stopped=stopped, by="operator", reason=reason)):
        raise _fail(f"no client {client_id}")
    typer.echo(f"client {client_id} {'stopped' if stopped else 'resumed'}")


@app.command()
def stop(
    reason: Annotated[str, typer.Option(help="why, kept in the step log")],
    by: Annotated[str, typer.Option(help="who is stopping the service")],
) -> None:
    """Pause all work: running stages finish, nothing new starts. Intake, answers and signals carry on."""
    asyncio.run(_change_stop(None, stopped=True, by=by, reason=reason))
    typer.echo("all work is stopped")


@app.command()
def resume(by: Annotated[str, typer.Option(help="who is resuming the service")]) -> None:
    """Resume all work and ask the orchestrator to admit what waited."""
    asyncio.run(_change_stop(None, stopped=False, by=by, reason=None))
    typer.echo("all work is running")


@client_app.command("stop")
def client_stop(
    client_id: Annotated[str, typer.Argument()],
    reason: Annotated[str, typer.Option(help="why, shown to operators")] = "stopped by operator",
) -> None:
    """Stop a client's intake."""
    _set_stopped(client_id, stopped=True, reason=reason)


@client_app.command("resume")
def client_resume(client_id: Annotated[str, typer.Argument()]) -> None:
    """Resume a stopped client."""
    _set_stopped(client_id, stopped=False, reason=None)


@repo_app.command("add")
def repo_add(
    client_id: Annotated[str, typer.Argument()],
    owner: Annotated[
        str,
        typer.Argument(
            help="GitHub owner; GitLab group (subgroups as group/sub); Bitbucket workspace; Azure DevOps organization/project"
        ),
    ],
    name: Annotated[str, typer.Argument(help="repository (GitLab: project) name")],
    default_base_branch: Annotated[str, typer.Argument(help="for example main")],
    provider: Annotated[
        GitProvider, typer.Option(help="the code host: github (the App), gitlab, bitbucket or azure")
    ] = GitProvider.GITHUB,
    host_url: Annotated[
        str | None,
        typer.Option(
            help="gitlab: https://<host> of a self-managed GitLab (default https://gitlab.com); azure: the host "
            "(default https://dev.azure.com); bitbucket: only https://bitbucket.org"
        ),
    ] = None,
) -> None:
    """Allow a repository of a client on GitHub, GitLab, Bitbucket Cloud or Azure DevOps."""
    if provider is GitProvider.GITHUB and host_url is not None:
        raise _fail("--host-url is only for --provider gitlab, bitbucket or azure")
    try:
        resolved_host = repo_registry.stored_host_url(
            provider.value, owner, name, host_url, get_settings().code_hosts
        )
    except ValueError as exc:
        raise _fail(str(exc).replace("host_url:", "--host-url:", 1)) from exc

    async def work(session: AsyncSession) -> None:
        await clients_repo.add_repository(
            session,
            client_id=client_id,
            owner=owner,
            name=name,
            default_base_branch=default_base_branch,
            provider=provider.value,
            host_url=resolved_host,
        )

    try:
        _in_session(work)
    except IntegrityError as exc:
        raise _fail(f"unknown client {client_id}, or {owner}/{name} is already registered") from exc
    typer.echo(f"allowed {owner}/{name} for {client_id}" + (f" on {resolved_host}" if resolved_host else ""))


@repo_app.command("set-app")
def repo_set_app(
    client_id: Annotated[str, typer.Argument()],
    owner: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Argument()],
    url: Annotated[
        str,
        typer.Option(
            help="the app's base URL: its scheme and host are the only ones the app tool reaches",
            callback=_app_url,
        ),
    ],
    version_url: Annotated[
        str | None,
        typer.Option(
            help="optional: a URL whose body contains the deployed commit", callback=_optional_app_url
        ),
    ] = None,
    allow_writes: Annotated[
        bool,
        typer.Option("--allow-writes/--read-only", help="let the app tool send POST, PUT, PATCH and DELETE"),
    ] = False,
    auth_env: Annotated[
        str | None,
        typer.Option(
            help="optional: the name of an environment variable holding an Authorization header value"
        ),
    ] = None,
    environment: Annotated[
        str | None,
        typer.Option(
            help="set the profile of this environment (for example staging); without it the default profile, "
            "used by work items that name no environment or one without a profile"
        ),
    ] = None,
) -> None:
    """Set the deployed app that Pre QA and Post QA test. Replaces the whole profile: omitted options are cleared."""
    if auth_env is not None and not repo_registry.ENV_VAR_NAME.fullmatch(auth_env):
        raise _fail("--auth-env must be an environment variable name, for example ACME_APP_AUTH")
    # the app-address rules hold for an operator too (SDLC_APP_NETWORKS lists the private networks allowed)
    networks = get_settings().app_network_list
    for checked in (url, version_url):
        if checked is not None:
            try:
                asyncio.run(check_app_url(checked, networks))
            except ValueError as exc:
                raise _fail(str(exc)) from None

    async def work(session: AsyncSession) -> bool:
        if environment is not None:
            row = await clients_repo.find_repository(session, client_id=client_id, owner=owner, name=name)
            if row is None:
                return False
            await clients_repo.upsert_repository_app(
                session,
                repository_id=row.id,
                environment=environment,
                url=url,
                version_url=version_url,
                write_allowed=allow_writes,
                auth_env=auth_env,
            )
            return True
        return await clients_repo.set_repository_app_profile(
            session,
            client_id=client_id,
            owner=owner,
            name=name,
            url=url,
            version_url=version_url,
            write_allowed=allow_writes,
            auth_env=auth_env,
        )

    if not _in_session(work):
        raise _fail(f"{owner}/{name} is not registered for {client_id}")
    mode = "writes allowed" if allow_writes else "read only"
    where = f" in {environment}" if environment is not None else ""
    typer.echo(f"{owner}/{name} for {client_id} now tests the app{where} at {url} ({mode})")


@repo_app.command("set-preview")
def repo_set_preview(
    client_id: Annotated[str, typer.Argument()],
    owner: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Argument()],
    start: Annotated[
        str | None,
        typer.Option(
            help="run in the background in the test container (no network), for example "
            "'npm run preview -- --port 4173'"
        ),
    ] = None,
    url: Annotated[
        str | None, typer.Option(help="where the started app answers there: http://127.0.0.1:<port>")
    ] = None,
    paths: Annotated[
        list[str] | None,
        typer.Option("--path", help=f"a page to screenshot, for example /orders (1 to {MAX_PAGES}; repeat)"),
    ] = None,
    image: Annotated[
        str, typer.Option(help="the run image key (SDLC_SANDBOX_IMAGES) with the app's runtime and a browser")
    ] = "browser",
    install: Annotated[
        str | None,
        typer.Option(
            help="optional: run first in the install container (package mirrors only), for example 'npm ci'"
        ),
    ] = None,
    clear: Annotated[
        bool, typer.Option("--clear", help="stop taking screenshots for this repository")
    ] = False,
) -> None:
    """Set the pages the tester screenshots, from base and from a passing change. Replaces the whole profile."""
    preview: dict[str, JsonValue] | None = None
    if not clear:
        try:
            profile = PreviewProfile(
                image=image, install=install, start=start or "", url=url or "", paths=paths or []
            )
        except ValidationError as exc:
            # name the option a person typed: the profile's `paths` is the repeated `--path`
            problems = "; ".join(
                f"--{'path' if e['loc'][0] == 'paths' else e['loc'][0]}: {e['msg']}" for e in exc.errors()
            )
            raise _fail(problems) from exc
        preview = profile.model_dump(mode="json")

    async def work(session: AsyncSession) -> bool:
        return await clients_repo.set_repository_preview(
            session, client_id=client_id, owner=owner, name=name, preview=preview
        )

    if not _in_session(work):
        raise _fail(f"{owner}/{name} is not registered for {client_id}")
    if preview is None:
        typer.echo(f"{owner}/{name} for {client_id}: no screenshots")
    else:
        typer.echo(f"{owner}/{name} for {client_id} screenshots {', '.join(paths or [])} of the app at {url}")


@repo_app.command("list")
def repo_list(
    client_id: Annotated[str | None, typer.Option("--client", help="only this client")] = None,
) -> None:
    """List repositories."""

    async def work(session: AsyncSession) -> list[str]:
        return [
            f"{r.client_id}	{r.owner}/{r.name}	{r.default_base_branch}	{'allowed' if r.allowed else 'disallowed'}"
            for r in await clients_repo.list_repositories(session, client_id)
        ]

    for line in _in_session(work):
        typer.echo(line)


@repo_app.command("disallow")
def repo_disallow(
    client_id: Annotated[str, typer.Argument()],
    owner: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Argument()],
) -> None:
    """Stop allowing a repository. Items already accepted are not affected."""

    async def work(session: AsyncSession) -> bool:
        return await clients_repo.disallow_repository(session, client_id=client_id, owner=owner, name=name)

    if not _in_session(work):
        raise _fail(f"{owner}/{name} is not registered for {client_id}")
    typer.echo(f"disallowed {owner}/{name} for {client_id}")


@repo_app.command("set-source")
def repo_set_source(
    client_id: Annotated[str, typer.Argument()],
    owner: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Argument()],
    source: Annotated[
        str,
        typer.Argument(
            help="https://github.com/<owner>/<repo>, the project URL on GitLab, Bitbucket or Azure DevOps "
            "(https://dev.azure.com/<org>/<project>/_git/<repo>) or fixture:<name>"
        ),
    ],
) -> None:
    """Set where the repository's workspaces are filled from."""
    try:
        repo_registry.source_url(source)
    except ValueError as exc:
        raise _fail(str(exc)) from exc

    async def work(session: AsyncSession) -> bool:
        return await clients_repo.set_repository_source(
            session, client_id=client_id, owner=owner, name=name, source=source
        )

    try:
        registered = _in_session(work)
    except ValueError as exc:
        raise _fail(str(exc)) from exc
    if not registered:
        raise _fail(f"{owner}/{name} is not registered for {client_id}")
    typer.echo(f"{owner}/{name} for {client_id} now uses {source}")


@repo_app.command("github-check")
def repo_github_check(
    owner: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Argument()],
    base_branch: Annotated[str, typer.Option(help="the branch pull requests target")] = "main",
) -> None:
    """Check the GitHub App on a repository: it is installed, a one-repository token can be made, the base is protected.

    Prints no token. Exits 1 when any check fails.
    """
    from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
    from aegis_sdlc.integrations.code_hosts.repo_check import check_repository

    settings = get_settings()
    if not settings.github_configured:
        raise _fail("SDLC_GITHUB_APP_ID and SDLC_GITHUB_APP_PRIVATE_KEY_FILE are not set")

    async def go() -> list[str]:
        hosts = CodeHosts.from_settings(settings)
        try:
            results = await check_repository(
                hosts, provider="github", owner=owner, name=name, host_url=None, base_branch=base_branch
            )
        finally:
            await hosts.aclose()
        problems: list[str] = []
        for result in results:
            if result.ok:
                typer.echo(f"{result.name}: {result.detail}")
            else:
                problems.append(f"{result.name}: {result.detail}")
        return problems

    problems = asyncio.run(go())
    for problem in problems:
        typer.echo(f"PROBLEM: {problem}", err=True)
    if problems:
        raise typer.Exit(code=1)


@repo_app.command("set-build")
def repo_set_build(
    client_id: Annotated[str, typer.Argument()],
    owner: Annotated[str, typer.Argument()],
    name: Annotated[str, typer.Argument()],
    image: Annotated[
        str | None, typer.Option(help="image key, for example python-3.12 or maven-3.9-jdk-21")
    ] = None,
    test: Annotated[str | None, typer.Option(help="the test command")] = None,
    install: Annotated[str | None, typer.Option(help="the install command (omit for none)")] = None,
    result_format: Annotated[str, typer.Option("--format", help="junit, go-json or exit-code")] = "exit-code",
    clear: Annotated[bool, typer.Option(help="remove the override and detect again")] = False,
) -> None:
    """Set how the repository is installed and tested, instead of detecting it."""
    override: dict[str, JsonValue] | None = None
    if not clear:
        if image is None or test is None:
            raise _fail("give --image and --test, or --clear")
        try:
            # result_format is checked by the model: a typo is refused here, not at the first run
            checked = BuildOverride.model_validate(
                {"image": image, "install": install, "test": test, "format": result_format}
            )
        except ValidationError:
            raise _fail(
                "--format must be junit, go-json or exit-code, and --image and --test must not be empty"
            ) from None
        override = checked.model_dump(mode="json", exclude_none=True)

    async def work(session: AsyncSession) -> bool:
        return await clients_repo.set_repository_build_override(
            session, client_id=client_id, owner=owner, name=name, override=override
        )

    if not _in_session(work):
        raise _fail(f"{owner}/{name} is not registered for {client_id}")
    typer.echo(
        f"{owner}/{name} for {client_id} " + ("is detected again" if clear else "now uses the build override")
    )
