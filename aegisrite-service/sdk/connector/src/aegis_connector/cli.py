"""``aegis-connector``: the commands an engineer uses to onboard a product.

    aegis-connector list                         connector types that are installed
    aegis-connector validate instance.yaml       check the file, the config and the secret references
    aegis-connector test instance.yaml           run the step-by-step connection test
    aegis-connector run instance.yaml            run it (--once for a single poll)

``validate`` and ``test`` never print a secret. ``run`` writes events as JSON lines to stdout, or to a file
with ``--sink jsonl:PATH``, until interrupted; its cursor is kept in ``--state-dir`` so a restart resumes.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from aegis_connector import registry
from aegis_connector.errors import ConfigError, ConnectorError
from aegis_connector.instance import load_instance, validate_config, with_defaults
from aegis_connector.manifest import resolve_egress
from aegis_connector.results import StepStatus
from aegis_connector.runner import ConnectorRunner, RunnerState
from aegis_connector.secrets import SchemeSecretResolver, resolve_secrets
from aegis_connector.sinks import JsonlSink, MemorySink, Sink, StdoutSink
from aegis_connector.state import FileCursorStore, MemoryCursorStore

_MARKS = {
    StepStatus.OK: "OK  ",
    StepStatus.WARN: "WARN",
    StepStatus.FAIL: "FAIL",
    StepStatus.SKIPPED: "SKIP",
}


def _print_error(error: ConnectorError) -> None:
    print(f"error: {error.message}", file=sys.stderr)
    if error.hint:
        print(f"hint:  {error.hint}", file=sys.stderr)


def _build_sink(spec: str) -> Sink:
    if spec == "stdout":
        return StdoutSink()
    if spec.startswith("jsonl:") and len(spec) > len("jsonl:"):
        return JsonlSink(Path(spec[len("jsonl:") :]))
    raise ConfigError(f"unknown sink {spec!r}", hint="use 'stdout' or 'jsonl:PATH'")


def _cmd_list(_: argparse.Namespace) -> int:
    types = registry.available()
    if not types:
        print("no connector types are installed")
        return 1
    for name in types:
        print(name)
    return 0


def _cmd_validate(args: argparse.Namespace) -> int:
    instance = load_instance(Path(args.file))
    connector_class = registry.load(instance.spec.type)
    manifest = connector_class.describe()
    if manifest.id != instance.spec.type:
        raise ConfigError(
            f"the instance asks for '{instance.spec.type}' but the connector is '{manifest.id}'"
        )
    config = with_defaults(manifest, instance.spec.config)
    validate_config(manifest, config)
    endpoints = resolve_egress(manifest, config)
    resolve_secrets(manifest, instance.spec.secrets, SchemeSecretResolver())
    print(f"OK   {instance.metadata.id} ({manifest.id} {manifest.version}) is valid")
    print(f"     product {instance.metadata.product}, environment {instance.metadata.environment}")
    print(f"     will reach: {', '.join(str(e) for e in endpoints) or 'nothing'}")
    print(f"     secrets: {', '.join(sorted(instance.spec.secrets)) or 'none'} (resolved, not shown)")
    return 0


async def _test(path: Path) -> int:
    instance = load_instance(path)
    connector = registry.load(instance.spec.type)()
    runner = ConnectorRunner(connector, instance, sink=MemorySink(), cursors=MemoryCursorStore())
    try:
        report = await runner.test_connection()
    finally:
        await runner.aclose()
    for step in report.steps:
        line = f"{_MARKS[step.status]} {step.name}"
        if step.detail:
            line += f": {step.detail}"
        print(line)
        if step.status in (StepStatus.FAIL, StepStatus.WARN) and step.hint:
            print(f"       hint: {step.hint}")
    print("\nconnection test " + ("passed" if report.ok else "FAILED"))
    return 0 if report.ok else 1


def _cmd_test(args: argparse.Namespace) -> int:
    return asyncio.run(_test(Path(args.file)))


async def _run(
    path: Path,
    sink_spec: str,
    state_dir: str | None,
    once: bool,
    stop: asyncio.Event | None = None,
) -> int:
    instance = load_instance(path)
    connector = registry.load(instance.spec.type)()
    cursors = FileCursorStore(Path(state_dir)) if state_dir else MemoryCursorStore()
    runner = ConnectorRunner(connector, instance, sink=_build_sink(sink_spec), cursors=cursors)
    try:
        if once:
            outcome = await runner.poll_once()
            more = ", more pending (run again to continue)" if outcome.has_more else ""
            print(f"published {outcome.events_published} event(s){more}", file=sys.stderr)
            return 0
        await runner.run(stop if stop is not None else asyncio.Event())
        if runner.status.state is RunnerState.FAILED:
            print(f"error: {runner.status.last_error}", file=sys.stderr)
            return 1
        return 0
    finally:
        await runner.aclose()


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        return asyncio.run(_run(Path(args.file), args.sink, args.state_dir, args.once))
    except KeyboardInterrupt:
        return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="aegis-connector", description="Onboard and run Aegis connectors.")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("list", help="list the installed connector types").set_defaults(handler=_cmd_list)

    validate = commands.add_parser("validate", help="check an instance file without connecting")
    validate.add_argument("file")
    validate.set_defaults(handler=_cmd_validate)

    test = commands.add_parser("test", help="run the connection test")
    test.add_argument("file")
    test.set_defaults(handler=_cmd_test)

    run = commands.add_parser("run", help="run an instance")
    run.add_argument("file")
    run.add_argument("--once", action="store_true", help="poll one time and exit")
    run.add_argument("--sink", default="stdout", help="stdout (default) or jsonl:PATH")
    run.add_argument("--state-dir", help="keep the cursor here so a restart resumes; omit to start fresh")
    run.set_defaults(handler=_cmd_run)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.handler(args))
    except ConnectorError as error:
        _print_error(error)
        return 2


if __name__ == "__main__":
    sys.exit(main())
