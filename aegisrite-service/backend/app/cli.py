"""Admin commands, run inside the backend container:  python -m app.cli <command>

import-pack --product P --file F         import a pack file (aegis-pack/1) into an application's
            --reason TEXT [--by EMAIL]  rules and actions (audited); the console's Catalog
                                        does the same. Nothing loads by itself
export-pack --product P                 write the pack file from its sources in the repository
                                        (backend/packs/<product>/, packs/<product>/knowledge/)
seed-people --file F [--by EMAIL]       add the people in a JSON list [{email, name, roles}] ('-'
                                        reads standard input); anyone already here is left alone
first-admin                             with no active Admin, add ADMIN_EMAIL from .env as one
                                        (audited); they choose a password at first sign-in.
                                        The backend runs it as it starts
add-environment --product P             add an environment for Aegis to watch (audited); its
         --environment E --reason TEXT  logs are read once its System Map has a saved Loki
         [--by EMAIL]                   (story M-04); an existing one is left as it is
killswitch --on|--off --reason TEXT     turn the kill switch on or off (audited); turning
           [--by EMAIL]                 it off re-evaluates every held incident. For
                                        break-glass use: the console has the button
set-mode --product P --environment E    set an environment's mode (audited); Autonomous
         --mode shadow|supervised|      only where fixes go to the product (story M-11).
                autonomous              The console's environment setup does the same
         --reason TEXT [--by EMAIL]
generate-signing-key --out PATH         create the Ed25519 key that signs action tokens,
                                        for LOCAL_STACK (decision E5); never overwrites
sign-out --email EMAIL --reason TEXT    end every console session of one person, at once
         [--by EMAIL]                   (audited)
product-id --product P                  print a product's registry id, which the knowledge
                                        base knows it by (make kb-load, story 18)
backfill-kb [--limit N] [--dry-run]    write past RESOLVED/CLOSED incidents (diagnosis, cause, fix,
            [--product P] --reason T    PR link) into the knowledge base; once per incident, N per
            [--by EMAIL]                run (default 50), audited; --dry-run sends nothing
register-product --product P --name N   register an application to monitor (decision G37):
         [--by EMAIL]                   the product and an empty action allow-list; its
                                        environments are added next; safe to run again
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from sqlalchemy import select

from app.core.database import async_session_factory
from app.core.errors import AppError
from app.core.logging import setup_logging
from app.core.redis import get_redis
from app.executor.signing import generate_private_key_pem
from app.knowledge.admin import KnowledgeAdmin
from app.models.product import Product
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_repo import IncidentRepository
from app.schemas.audit import AuditActor
from app.services.environments import add_environment
from app.services.governance_service import SETTABLE_MODES, set_environment_mode
from app.services.incident_control import release_held_incidents
from app.services.kb_backfill import DEFAULT_LIMIT, backfill
from app.services.killswitch_service import set_killswitch
from app.services.packs import (
    PACKS_DIR,
    PackError,
    import_pack,
    pack_file_from_sources,
    pack_file_path,
    read_pack_file,
    write_pack_file,
)
from app.services.people import add_person, ensure_first_admin
from app.services.product_registry import RegistryError, register_product
from app.services.sessions import SessionStore


def _actor(by: str | None) -> AuditActor:
    return AuditActor.user(by) if by else AuditActor.system("aegis-cli")


async def _set_killswitch(on: bool, reason: str, by: str | None) -> str:
    async with async_session_factory() as session:
        await set_killswitch(session, on=on, reason=reason, actor=_actor(by))
        held = [] if on else await IncidentRepository(session).list_held()
    if on:
        return "Kill switch is ON: no action runs anywhere; detection continues."
    signalled = await release_held_incidents(held)
    return f"Kill switch is OFF; {signalled} held incident(s) asked to re-evaluate."


async def _set_mode(product: str, environment: str, mode: str, reason: str, by: str | None) -> str:
    async with async_session_factory() as session:
        previous = await set_environment_mode(
            session,
            product=product,
            environment=environment,
            mode=mode,
            actor=_actor(by),
            reason=reason,
        )
    return f"{product.upper()}/{environment.upper()} is now {mode} (was {previous})."


async def _sign_out(email: str, reason: str, by: str | None) -> str:
    ended = await SessionStore(get_redis()).revoke_all(email, "revoked")
    async with async_session_factory() as session:
        await AuditRepository(session).append_block(
            "AUTH_SESSIONS_REVOKED",
            {"email": email.lower(), "sessions_ended": ended},
            actor=_actor(by),
            target_type="auth",
            target_id=email.lower(),
            reason=reason,
        )
        await session.commit()
    return f"Ended {ended} session(s) of {email.lower()}."


async def _add_environment(product: str, environment: str, reason: str, by: str | None) -> str:
    async with async_session_factory() as session:
        try:
            added = await add_environment(
                session, product, environment, actor=_actor(by), reason=reason
            )
        except RegistryError as exc:
            sys.exit(f"Not added: {exc}")
        await session.commit()
    where = f"{added.product}/{added.environment}"
    if not added.created:
        return f"{where} already exists; nothing changed"
    return (
        f"{where} added, Supervised. Add its Loki and Action endpoint to its System Map in the "
        "console and save it for Aegis to read its logs and send approved fixes."
    )


def _generate_signing_key(out: Path) -> str:
    if out.exists():
        raise SystemExit(f"{out} already exists; delete it first to replace the key")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Readable by the owner only.
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(generate_private_key_pem())
    return (
        f"Wrote a new Ed25519 signing key to {out}. Keep it out of git; never use it in production."
    )


async def _product_id(product: str) -> str:
    async with async_session_factory() as session:
        found = (
            await session.execute(select(Product.id).where(Product.key == product.upper()))
        ).scalar_one_or_none()
    if found is None:
        sys.exit(f"{product.upper()} is not in the product registry")
    return str(found)


async def _register_product(product: str, name: str, by: str | None) -> str:
    try:
        done = await register_product(async_session_factory, product, name, actor=_actor(by))
    except RegistryError as exc:
        sys.exit(f"Not registered: {exc}")
    if not (done.created or done.control_created):
        return f"{done.product} is already registered"
    return (
        f"{done.product} registered. Next: its environments and their System Maps, its pack"
        " (make import-pack) or rules in the Catalog, its allowed actions under Governance,"
        " then make kb-load (docs/runbooks/adding-an-application.md)"
    )


async def _import_pack(product: str, file: Path, reason: str, by: str | None) -> str:
    try:
        pack = read_pack_file(json.loads(file.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        sys.exit(f"Not imported: {file} can't be read: {exc}")
    except PackError as exc:
        sys.exit(f"Not imported: {exc}")
    async with async_session_factory() as session:
        try:
            changes = await import_pack(session, product, pack, actor=_actor(by), reason=reason)
        except PackError as exc:
            sys.exit(f"Not imported: {exc}")
        await session.commit()
    said = "; ".join(changes) if changes else "nothing changed"
    return f"{pack.product} pack {pack.version} imported: {said}"


async def _backfill_kb(
    limit: int, dry_run: bool, product: str | None, reason: str, by: str | None
) -> str:
    async with async_session_factory() as session:
        done = await backfill(
            session,
            KnowledgeAdmin(),
            actor=_actor(by),
            reason=reason,
            limit=limit,
            dry_run=dry_run,
            product=product,
        )
    lines = [
        f"{'Would write' if dry_run else 'Wrote'} {len(done.written)} incident(s) to the "
        f"knowledge base (limit {done.limit}); {done.already_in_kb} were there already, "
        f"{len(done.skipped_no_detail)} had nothing to write, {done.remaining} remain."
    ]
    lines += [f"  {key}" for key in done.written]
    if done.error:
        sys.exit("\n".join(lines) + f"\nStopped at {done.failed[0]}: {done.error}")
    return "\n".join(lines)


def _export_pack(product: str) -> str:
    directory = PACKS_DIR / product.lower()
    try:
        document = pack_file_from_sources(directory)
    except PackError as exc:
        sys.exit(f"Not written: {exc}")
    path = pack_file_path(directory)
    write_pack_file(document, path)
    return f"Wrote {path} ({len(document['faults'])} rules, {len(document['actions'])} actions)"


async def _first_admin() -> str:
    async with async_session_factory() as session:
        done = await ensure_first_admin(session)
        await session.commit()
    return done or "An active Admin exists; nothing changed"


async def _seed_people(file: str, by: str | None) -> str:
    """People who may sign in, from a JSON list [{"email", "name", "roles": [...]}] ('-' reads
    standard input). Someone already here is left as they are."""
    try:
        text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
        wanted = json.loads(text)
    except (OSError, ValueError) as exc:
        sys.exit(f"Could not read the people file: {exc}")
    if not isinstance(wanted, list):
        sys.exit("The people file must be a JSON list of {email, name, roles}")
    added: list[str] = []
    kept: list[str] = []
    async with async_session_factory() as session:
        for entry in wanted:
            email = str(entry.get("email", "")).strip()
            try:
                await add_person(
                    session,
                    email=email,
                    name=str(entry.get("name") or email.split("@", 1)[0]),
                    roles=[str(r) for r in entry.get("roles", [])],
                    actor=_actor(by),
                    reason="Set up with the demo",
                )
                await session.commit()
                added.append(email)
            except AppError as exc:
                await session.rollback()
                if exc.code != "PERSON_EXISTS":
                    sys.exit(f"{email} was not added: {exc.message}")
                kept.append(email)
    return f"{len(added)} added ({', '.join(added) or 'none'}), {len(kept)} already here"


def _reason(text: str) -> str:
    if len(text.strip()) < 3:
        sys.exit("Give a reason of at least 3 characters")
    return text.strip()


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    import_pack_cmd = commands.add_parser("import-pack", help="import a pack file")
    import_pack_cmd.add_argument("--product", required=True)
    import_pack_cmd.add_argument("--file", required=True, type=Path)
    import_pack_cmd.add_argument("--reason", required=True, help="why; written to the audit ledger")
    import_pack_cmd.add_argument(
        "--by", help="email of the person acting (default: system:aegis-cli)"
    )
    export = commands.add_parser("export-pack", help="write a pack file from its sources")
    export.add_argument("--product", required=True)
    commands.add_parser("first-admin", help="add the first Admin from .env if none is active")
    add_env = commands.add_parser("add-environment", help="add an environment for Aegis to watch")
    add_env.add_argument("--product", required=True)
    add_env.add_argument("--environment", required=True)
    add_env.add_argument("--reason", required=True, help="why; written to the audit ledger")
    add_env.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")

    killswitch = commands.add_parser("killswitch", help="turn the kill switch on or off")
    state = killswitch.add_mutually_exclusive_group(required=True)
    state.add_argument("--on", action="store_true")
    state.add_argument("--off", action="store_true")
    killswitch.add_argument("--reason", required=True, help="why; written to the audit ledger")
    killswitch.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")

    set_mode = commands.add_parser("set-mode", help="set an environment's mode")
    set_mode.add_argument("--product", required=True)
    set_mode.add_argument("--environment", required=True)
    set_mode.add_argument("--mode", required=True, choices=SETTABLE_MODES)
    set_mode.add_argument("--reason", required=True, help="why; written to the audit ledger")
    set_mode.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")

    signing_key = commands.add_parser(
        "generate-signing-key", help="create the local key that signs action tokens"
    )
    signing_key.add_argument("--out", required=True, type=Path)

    sign_out = commands.add_parser("sign-out", help="end every console session of one person")
    sign_out.add_argument("--email", required=True)
    sign_out.add_argument("--reason", required=True, help="why; written to the audit ledger")
    sign_out.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")

    product_id = commands.add_parser("product-id", help="print a product's registry id")
    product_id.add_argument("--product", required=True)

    register = commands.add_parser("register-product", help="register an application to monitor")
    register.add_argument("--product", required=True, help="registry key, e.g. RITESYNC")
    register.add_argument("--name", required=True, help="display name, e.g. RiteSync")
    register.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")
    seed = commands.add_parser("seed-people", help="add the people in a JSON file ('-' for stdin)")
    seed.add_argument("--file", required=True, help='a JSON list of {"email", "name", "roles"}')
    seed.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")
    backfill_cmd = commands.add_parser(
        "backfill-kb", help="write past resolved and closed incidents into the knowledge base"
    )
    backfill_cmd.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    backfill_cmd.add_argument("--dry-run", action="store_true")
    backfill_cmd.add_argument("--product", help="only this application's incidents")
    backfill_cmd.add_argument("--reason", required=True)
    backfill_cmd.add_argument("--by", help="email of the person acting (default: system:aegis-cli)")
    args = parser.parse_args()

    setup_logging()
    if args.command == "import-pack":
        message = asyncio.run(_import_pack(args.product, args.file, _reason(args.reason), args.by))
        sys.stdout.write(message + "\n")
    elif args.command == "export-pack":
        sys.stdout.write(_export_pack(args.product) + "\n")
    elif args.command == "first-admin":
        sys.stdout.write(asyncio.run(_first_admin()) + "\n")
    elif args.command == "add-environment":
        message = asyncio.run(
            _add_environment(args.product, args.environment, _reason(args.reason), args.by)
        )
        sys.stdout.write(message + "\n")
    elif args.command == "killswitch":
        message = asyncio.run(_set_killswitch(args.on, _reason(args.reason), args.by))
        sys.stdout.write(message + "\n")
    elif args.command == "set-mode":
        try:
            message = asyncio.run(
                _set_mode(args.product, args.environment, args.mode, _reason(args.reason), args.by)
            )
        except AppError as exc:
            sys.exit(f"Mode not changed: {exc.message}")
        sys.stdout.write(message + "\n")
    elif args.command == "generate-signing-key":
        sys.stdout.write(_generate_signing_key(args.out) + "\n")
    elif args.command == "sign-out":
        try:
            message = asyncio.run(_sign_out(args.email, _reason(args.reason), args.by))
        except AppError as exc:
            sys.exit(f"Not signed out: {exc.message}")
        sys.stdout.write(message + "\n")
    elif args.command == "product-id":
        sys.stdout.write(asyncio.run(_product_id(args.product)) + "\n")
    elif args.command == "backfill-kb":
        message = asyncio.run(
            _backfill_kb(args.limit, args.dry_run, args.product, _reason(args.reason), args.by)
        )
        sys.stdout.write(message + "\n")
    elif args.command == "seed-people":
        sys.stdout.write(asyncio.run(_seed_people(args.file, args.by)) + "\n")
    elif args.command == "register-product":
        sys.stdout.write(asyncio.run(_register_product(args.product, args.name, args.by)) + "\n")


if __name__ == "__main__":
    main()
