"""`aegis-kb`: operate the knowledge service.

aegis-kb migrate                       apply database migrations
aegis-kb serve                         run the REST API
aegis-kb worker                        run the sync worker
aegis-kb load-pack packs/ritesync --product-id <uuid> [--eval]
aegis-kb search "502 bad gateway" --product-id <uuid>
aegis-kb eval packs/ritesync/golden/questions.jsonl --product-id <uuid>
aegis-kb reindex --model Qwen/Qwen3-Embedding-0.6B --dim 1024 [--golden ...] [--activate]
aegis-kb copy-store --from qdrant        copy the index into the configured vector store (after switching databases)
aegis-kb providers [--kind embedder]    list the embedders, rerankers, vector stores ... you can choose from
aegis-kb doctor [--prepare]             check the configured parts one by one (read-only unless --prepare)
aegis-kb export-contracts [--check]
"""

from __future__ import annotations

import asyncio
import json
import signal
import sys
import uuid
from pathlib import Path
from typing import Annotated, Any

import typer
import yaml

from aegis_kb.config import Settings, get_settings
from aegis_kb.domain import CallerContext, SearchRequest, Source, SourceKind
from aegis_kb.observability import configure_logging
from aegis_kb.retrieval import load_vocabulary
from aegis_kb.services import Services, build_services

app = typer.Typer(no_args_is_help=True, add_completion=False, help=__doc__)

ProductOpt = Annotated[str, typer.Option("--product-id", help="product UUID (from the Aegis catalog)")]
GroupsOpt = Annotated[str, typer.Option("--groups", help="comma-separated ACL groups to act as")]


def _product(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise typer.BadParameter(f"{value!r} is not a UUID") from exc


def _caller(product: uuid.UUID, groups: str, sensitivity: int = 3) -> CallerContext:
    return CallerContext(
        subject="cli",
        product_ids=frozenset({product}),
        groups=frozenset(g.strip() for g in groups.split(",") if g.strip()),
        max_sensitivity=sensitivity,
        scopes=frozenset({"kb.admin"}),
    )


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


async def _release(ctx: Any, svc: Services) -> None:
    """Close everything a command opened. One closer failing must not skip the rest, or hide the error that matters."""
    for close in reversed(ctx.closers):
        try:
            await close()
        except Exception:  # noqa: S110 - the command is over; its own outcome is what the operator needs
            pass
    await svc.aclose()


@app.callback()
def main(verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False) -> None:
    try:
        level = get_settings().log_level
    except Exception:  # an invalid setting must not stop `providers` or `settings-check` from explaining it
        level = "INFO"
    configure_logging("DEBUG" if verbose else level, json_logs=False)


# ----------------------------------------------------------------------------------- operate


@app.command()
def migrate(
    revision: str = "head",
    url: Annotated[str | None, typer.Option(help="owner/migration database URL")] = None,
) -> None:
    """Apply database migrations (connects as the *owner* role, AEGIS_KB_MIGRATION_DATABASE_URL)."""
    from aegis_kb.db.migrate import upgrade

    upgrade(url or get_settings().migration_database_url, revision)
    typer.echo(f"database is at {revision}")


@app.command()
def serve(host: str = "0.0.0.0", port: int = 8000, workers: int = 1) -> None:  # noqa: S104 - container entry point
    """Run the REST API."""
    import uvicorn

    uvicorn.run(
        "aegis_kb.api.app:create_app_from_env",
        factory=True,
        host=host,
        port=port,
        workers=workers,
        log_config=None,
    )


@app.command()
def worker() -> None:
    """Run the sync worker until SIGTERM/SIGINT."""

    async def go() -> None:
        svc = await build_services(get_settings())
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows: no loop signal handlers; Ctrl+C raises KeyboardInterrupt
                pass
        try:
            await svc.worker().run_forever(stop)
        finally:
            await svc.aclose()

    try:
        _run(go())
    except KeyboardInterrupt:
        pass


@app.command("ensure-store")
def ensure_store() -> None:
    """Create the vector collection/alias and the object bucket if they do not exist (idempotent)."""

    async def go() -> None:
        svc = await build_services(get_settings())
        typer.echo(
            f"vector store ready (generation {svc.store.generation}), embedding model {svc.embedder.model}"
        )
        await svc.aclose()

    _run(go())


# ----------------------------------------------------------------------------------- knowledge


@app.command("load-pack")
def load_pack(
    pack: Path,
    product_id: ProductOpt,
    groups: Annotated[str | None, typer.Option(help="override the pack's default ACL groups")] = None,
    evaluate_after: Annotated[
        bool, typer.Option("--eval", help="run the pack's golden set afterwards")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="re-index every document even if it is unchanged")
    ] = False,
) -> None:
    """Load a product pack: create its sources, sync its files, push its records."""
    from aegis_kb.sources import build_connector, record_to_raw

    pid = _product(product_id)
    manifest = yaml.safe_load((pack / "pack.yaml").read_text(encoding="utf-8"))
    pack = pack.resolve()
    settings = get_settings()
    settings.fs_allowed_roots = [
        *settings.fs_allowed_roots,
        pack,
    ]  # the operator running this CLI approves the pack's own files
    terms: dict[str, list[str]] = {}
    if manifest.get("vocabulary"):
        settings.vocabulary_path = pack / manifest["vocabulary"]
        terms = load_vocabulary(settings.vocabulary_path)

    async def go() -> int:
        from aegis_kb.ingest import sync_source

        svc = await build_services(settings)
        failures = 0
        try:
            existing = {s.name: s for s in await svc.repo.list_sources(pid)}
            for spec in manifest["sources"]:
                acl = (
                    [g.strip() for g in groups.split(",")]
                    if groups
                    else list(spec.get("default_acl_groups", []))
                )
                kind = SourceKind(spec["kind"])
                config = dict(spec.get("config") or {})
                if terms:
                    # The product's own vocabulary, read back by searches (decision G37).
                    config["vocabulary"] = terms
                if kind is SourceKind.FILESYSTEM:
                    config["root"] = str((pack / spec["root"]).resolve())
                source = existing.get(spec["name"])
                if source is None:
                    source = Source(
                        product_id=pid, name=spec["name"], kind=kind, config=config, default_acl_groups=acl
                    )
                    await svc.repo.create_source(source)
                else:
                    source.config, source.default_acl_groups = config, acl
                    await svc.repo.save_source(source)
                    await svc.pipeline.reapply_source_defaults(source, actor="cli")
                if kind in (SourceKind.FILESYSTEM, SourceKind.GIT):
                    report = await sync_source(
                        svc.pipeline,
                        svc.repo,
                        settings,
                        source,
                        build_connector(source, settings.fs_allowed_roots),
                        full=force,
                        actor="cli",
                    )
                    typer.echo(f"{spec['name']}: {dict(report.counters)}")
                    failures += len(report.failures)
                    for f in report.failures:
                        typer.echo(f"  failed: {f}", err=True)
                elif "records" in spec:
                    rec = spec["records"]
                    files = sorted(pack.glob(rec["glob"]))
                    counts: dict[str, int] = {}
                    for path in files:
                        raw = record_to_raw(
                            rec["kind"], json.loads(path.read_text(encoding="utf-8"))
                        ).model_copy(update={"acl_groups": acl})
                        res = await svc.pipeline.ingest(source, raw, force=force, actor="cli")
                        counts[res.outcome.value] = counts.get(res.outcome.value, 0) + 1
                        if res.reason:
                            typer.echo(f"  {res.external_ref}: {res.reason}", err=True)
                            failures += 1
                    typer.echo(f"{spec['name']}: {counts} from {len(files)} files")
            if evaluate_after and manifest.get("golden"):
                failures += await _evaluate(
                    svc,
                    pid,
                    (pack / manifest["golden"]),
                    groups or ",".join(manifest["sources"][0].get("default_acl_groups", [])),
                    gate=False,
                    out=None,
                )
        finally:
            await svc.aclose()
        return failures

    sys.exit(1 if _run(go()) else 0)


@app.command()
def search(
    query: str,
    product_id: ProductOpt,
    groups: GroupsOpt = "aegis-ops",
    top_k: int = 5,
    low: Annotated[bool, typer.Option("--include-low-relevance")] = False,
) -> None:
    """Run one hybrid search as a caller with the given groups."""
    pid = _product(product_id)

    async def go() -> None:
        svc = await build_services(get_settings())
        try:
            res = await svc.retriever.search(
                _caller(pid, groups),
                SearchRequest(product_id=pid, query=query, top_k=top_k, include_low_relevance=low),
            )
        finally:
            await svc.aclose()
        typer.echo(
            f"insufficient_evidence={res.insufficient_evidence} degraded={res.stats.degraded} timings_ms={res.stats.timings_ms}"
        )
        for p in res.passages:
            typer.echo(
                f"[{p.citation_id}] {p.score:.3f} {p.external_ref} :: {p.heading_path}\n    {p.content[:160].replace(chr(10), ' ')}"
            )

    _run(go())


async def _evaluate(
    svc: Services, pid: uuid.UUID, golden_path: Path, groups: str, *, gate: bool, out: Path | None
) -> int:
    from aegis_kb.evaluation import Gates, evaluate, load_golden

    report = await evaluate(
        svc.retriever,
        svc.matcher,
        _caller(pid, groups, 2),
        pid,
        load_golden(golden_path),
        embed_model=svc.embedder.model,
    )
    typer.echo(report.model_dump_json(indent=2, exclude={"misses"}))
    for m in report.misses[:10]:
        typer.echo(f"  miss {m.id}: recall={m.recall_at_10:.2f} first_hit={m.first_hit} top={m.top[:3]}")
    if out:
        out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    problems = report.failures(Gates())
    for p in problems:
        typer.echo(f"GATE: {p}", err=True)
    return len(problems) if gate else 0


@app.command("eval")
def eval_cmd(
    golden: Path,
    product_id: ProductOpt,
    groups: GroupsOpt = "aegis-ops",
    gate: Annotated[bool, typer.Option(help="exit non-zero when a TRD 10.6 gate fails")] = True,
    out: Annotated[Path | None, typer.Option(help="write the full JSON report here")] = None,
) -> None:
    """Evaluate retrieval on a golden set (Recall@10, MRR@10, similar-fix hit@5, refusals)."""
    pid = _product(product_id)

    async def go() -> int:
        svc = await build_services(get_settings())
        try:
            return await _evaluate(svc, pid, golden, groups, gate=gate, out=out)
        finally:
            await svc.aclose()

    sys.exit(1 if _run(go()) else 0)


@app.command()
def calibrate(
    golden: Path,
    product_id: ProductOpt,
    groups: GroupsOpt = "aegis-ops",
) -> None:
    """Measure where to put AEGIS_KB_MIN_DENSE_SCORE (the relevance bar used when no reranker is enabled)."""
    from aegis_kb.evaluation import load_golden
    from aegis_kb.evaluation.calibrate import calibrate as run_calibration

    pid = _product(product_id)

    async def go() -> None:
        svc = await build_services(get_settings())
        try:
            result = await run_calibration(
                svc.retriever,
                _caller(pid, groups, 2),
                pid,
                load_golden(golden),
                k=svc.settings.min_relevant_passages,
            )
        finally:
            await svc.aclose()
        typer.echo(result.summary())

    _run(go())


@app.command()
def reindex(
    model: Annotated[str, typer.Option(help="new embedding model id")],
    dim: Annotated[int, typer.Option(help="its output dimension (0: ask the model)")],
    version: Annotated[int, typer.Option(help="embed_version to stamp (increase on every change)")] = 2,
    embed_url: Annotated[str | None, typer.Option(help="its endpoint (default: AEGIS_KB_EMBED_URL)")] = None,
    query_template: Annotated[
        str | None, typer.Option(help="e.g. 'Instruct: ...\\nQuery: {query}' for Qwen3-Embedding")
    ] = None,
    golden: Annotated[
        Path | None, typer.Option(help="evaluate the new generation on this golden set first")
    ] = None,
    product_id: Annotated[str | None, typer.Option("--product-id")] = None,
    groups: GroupsOpt = "aegis-ops",
    activate: Annotated[bool, typer.Option(help="switch reads to the new generation if it passes")] = False,
    drop_old: Annotated[bool, typer.Option(help="delete the previous generation after switching")] = False,
) -> None:
    """Migrate to another embedding model: build, evaluate, then atomically switch (TRD 10.2)."""
    from aegis_kb import providers
    from aegis_kb.embedding import CachedEmbedder
    from aegis_kb.evaluation import Gates, evaluate, load_golden
    from aegis_kb.ingest.reindex import build_generation
    from aegis_kb.retrieval import Retriever, SimilarIncidentMatcher
    from aegis_kb.vectorstore.base import generation_name

    async def go() -> int:
        svc = await build_services(get_settings())
        s = svc.settings
        ctx = providers.BuildContext(prepare=False)
        try:
            # the new model is built by the same provider as the current one, with the new model's settings
            changes: dict[str, Any] = {"embed_model": model, "embed_dim": dim, "embed_version": version}
            if embed_url:
                # only when asked: any update marks the field as set by the user, which would stop a hosted provider
                # using its own default URL and send its API key to the TEI default instead
                changes["embed_url"] = embed_url
            if query_template:
                changes["embed_query_template"] = query_template
            new_settings = s.model_copy(update=changes)
            inner = await providers.build("embedder", s.embed_backend, new_settings, ctx)
            if inner.dim == 0:  # --dim 0: ask the new model
                await inner.embed_query("dimension probe")
            new_embedder = CachedEmbedder(inner, svc.cache)
            dim_now = new_embedder.dim
            name = generation_name(svc.store.generation, model, version)
            typer.echo(f"building generation {name} ({dim_now} dimensions) from {svc.store.generation} ...")
            result = await build_generation(
                svc.store,
                new_embedder,
                name=name,
                progress=lambda n: typer.echo(f"\r  {n} chunks", nl=False),
            )
            typer.echo(f"copied {result.points} chunks in {result.seconds}s")
            if golden:
                if not product_id:
                    raise typer.BadParameter("--golden needs --product-id")
                pid = _product(product_id)
                new_settings = new_settings.model_copy(update={"embed_dim": dim_now})
                retriever = Retriever(
                    new_settings,
                    store=result.generation,
                    embedder=new_embedder,
                    reranker=svc.reranker,
                    audit=svc.audit,
                )
                matcher = SimilarIncidentMatcher(new_settings, store=result.generation, embedder=new_embedder)
                report = await evaluate(
                    retriever, matcher, _caller(pid, groups, 2), pid, load_golden(golden), embed_model=model
                )
                typer.echo(report.model_dump_json(indent=2, exclude={"misses"}))
                problems = report.failures(Gates())
                if problems:
                    for p in problems:
                        typer.echo(f"GATE: {p}", err=True)
                    typer.echo(
                        "not switching: the new generation does not meet the gates (it stays available for inspection)",
                        err=True,
                    )
                    return 2
            if activate:
                old = svc.store.generation
                await svc.store.activate_generation(result.generation)
                typer.echo(
                    f"reads now use {svc.store.generation}. Set AEGIS_KB_EMBED_MODEL={model}, _EMBED_VERSION={version}, _EMBED_DIM={dim_now} on every service."
                )
                if drop_old:
                    await svc.store.drop_generation(old)
                    typer.echo(f"dropped {old}")
            else:
                typer.echo("not activated (pass --activate to switch reads)")
            return 0
        finally:
            await _release(ctx, svc)

    sys.exit(_run(go()))


@app.command("copy-store")
def copy_store_cmd(
    source: Annotated[str, typer.Option("--from", help="the vector store to copy from, for example qdrant")],
    allow_non_empty: Annotated[
        bool, typer.Option("--allow-non-empty", help="copy into a target that already holds chunks")
    ] = False,
) -> None:
    """Copy the whole index from another vector database into the one now configured.

    Use it after changing AEGIS_KB_VECTOR_BACKEND: the new database starts empty and the metadata database still
    remembers every document as indexed, so a normal sync skips them. Nothing is re-read from a source and nothing is
    redacted again; chunks are copied through the embedding cache, so it costs no model calls for text already embedded.
    The source's own settings (for example AEGIS_KB_QDRANT_URL) must be reachable from where you run it."""
    from aegis_kb import providers
    from aegis_kb.ingest.reindex import copy_store

    async def go() -> int:
        settings = get_settings()
        if source.strip().lower() == settings.vector_backend.strip().lower():
            raise typer.BadParameter(
                "--from names the store that is already configured; point it at the old one"
            )
        svc = await build_services(settings)
        ctx = providers.BuildContext(prepare=False)
        try:
            # the resolved settings (the embedding model's real vector size), not the raw ones: with EMBED_DIM unset the
            # raw size is 0 and a store cannot be opened with it
            old = await providers.build("vector_store", source, svc.settings, ctx)
            typer.echo(
                f"copying {await old.count()} chunks from {source} ({old.generation}) to {settings.vector_backend} ..."
            )
            typer.echo(
                "stop the sync workers and uploads first: the copy is verified against the source afterwards"
            )
            result = await copy_store(
                old,
                svc.store,
                svc.embedder,
                progress=lambda n: typer.echo(f"\r  {n} chunks", nl=False),
                require_empty=not allow_non_empty,
            )
            typer.echo(
                f"\ncopied {result.points} chunks in {result.seconds}s; the target now holds {await svc.store.count()}"
            )
            return 0
        finally:
            await _release(ctx, svc)

    sys.exit(_run(go()))


# ----------------------------------------------------------------------------------- contracts


@app.command("export-contracts")
def export_contracts(
    out: Annotated[Path, typer.Option(help="the repository's schemas/ directory")] = Path("../../schemas"),
    check: Annotated[bool, typer.Option(help="only verify the committed files are current (CI)")] = False,
) -> None:
    """Write (or with --check, verify) the OpenAPI document and record JSON Schemas."""
    from aegis_kb.contracts import check_contracts, write_contracts

    if check:
        stale = check_contracts(out)
        if stale:
            typer.echo(
                "contracts are out of date: "
                + ", ".join(stale)
                + "\nrun `aegis-kb export-contracts` and commit the result",
                err=True,
            )
            raise typer.Exit(1)
        typer.echo("contracts are current")
        return
    for p in write_contracts(out):
        typer.echo(f"wrote {p}")


@app.command()
def settings_check() -> None:
    """Print the effective configuration (secrets masked) and fail on invalid settings."""
    s = Settings()
    data = s.redacted()
    data["providers"] = s.selected_providers()
    typer.echo(json.dumps(data, indent=2, default=str))


@app.command("providers")
def providers_cmd(
    kind: Annotated[
        str | None, typer.Option(help="only this kind: embedder, reranker, vector_store, ...")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="machine-readable output")] = False,
) -> None:
    """List every provider you can select, which one is selected now, and the variables that configure it."""
    from aegis_kb import providers
    from aegis_kb.config import ENV_PREFIX

    try:
        current = Settings()
        providers.load_plugins(current.plugins)
        selected = {k: v.strip().lower() for k, v in current.selected_providers().items()}
    except Exception:  # a broken environment must not stop you reading the list that would fix it
        selected = {}
    kinds = [k for k in providers.KINDS if kind in (None, k)]
    if kind and not kinds:
        raise typer.BadParameter(f"unknown kind {kind!r}; the kinds are {', '.join(providers.KINDS)}")
    rows: list[dict[str, Any]] = []
    for k in kinds:
        for p in providers.providers(k):
            rows.append(
                {
                    "kind": k,
                    "name": p.name,
                    "selected": selected.get(k) == p.name,
                    "installed": p.installed,
                    "dev_only": p.dev_only,
                    "install": f"pip install 'aegis-kb[{p.extra}]'" if p.extra and not p.installed else None,
                    "variables": [f"{ENV_PREFIX}{v}" for v in p.settings],
                    "summary": p.summary,
                }
            )
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    for k in kinds:
        typer.echo(f"\n{k.replace('_', ' ')}  (select with {ENV_PREFIX}{providers.SELECTOR[k]})")
        for r in (r for r in rows if r["kind"] == k):
            mark = "*" if r["selected"] else " "
            flags = ("  [dev only]" if r["dev_only"] else "") + (
                f"  [needs: {r['install']}]" if r["install"] else ""
            )
            typer.echo(f" {mark} {r['name']:<10} {r['summary']}{flags}")
            if r["variables"]:
                typer.echo(f"     {' '.join(r['variables'])}")


@app.command()
def doctor(
    prepare: Annotated[
        bool, typer.Option(help="also create the vector collection/tables and the object bucket if missing")
    ] = False,
) -> None:
    """Check each configured part on its own: models answer with the right dimension, stores are reachable."""
    from aegis_kb.doctor import render, run_doctor

    settings = get_settings()
    chosen = ", ".join(f"{k.replace('_', ' ')}={v}" for k, v in settings.selected_providers().items())
    typer.echo(f"selected: {chosen}")
    checks = _run(run_doctor(settings, prepare=prepare))
    typer.echo(render(checks))
    if any(c.failed for c in checks):
        raise typer.Exit(1)
