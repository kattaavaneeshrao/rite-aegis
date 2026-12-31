"""Run the scanner program in the sandbox and turn its report into findings.

The program (`payload.py`) runs in a run container: network none, no credentials, read-only root, the
limits every run has. It scans one side of the workspace. Running it on `work` and on `base` tells a
finding the change introduced (blocks) from one the repository already had (advisory).
"""

from __future__ import annotations

import asyncio
import base64
import uuid
import zlib
from collections import Counter
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.outcomes import Finding
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.sandbox.models import RunRequest, RunStatus

REPORT_GLOB = ".sdlc-results/scan.json"
MAX_COMMAND_CHARS = 10_000
MAX_LISTED = 50
type Side = Literal["base", "work"]
type Severity = Literal["blocker", "major", "minor", "info"]
type ToolsMode = Literal["off", "advisory", "enforce"]
EXTERNAL_SCANNERS = ("semgrep", "trivy")
_PAYLOAD = Path(__file__).with_name("payload.py")
_BLOCKING = ("blocker", "major")
_DOWNGRADE: dict[str, Severity] = {"blocker": "minor", "major": "minor", "minor": "info"}


class ScanError(Exception):
    """The scanner could not produce a report (the run failed, or the report was missing or malformed)."""


class RawFinding(BaseModel):
    """One line of the program's report."""

    model_config = ConfigDict(frozen=True)

    scanner: str
    rule: str
    severity: Severity
    path: str
    line: int
    message: str
    fp: str


class ScanReport(BaseModel):
    """The program's report for one side."""

    model_config = ConfigDict(frozen=True)

    version: int
    files: int
    truncated: bool
    findings: list[RawFinding]
    tools: dict[str, Literal["ok", "error", "truncated", "stale"]] = Field(default_factory=dict)


def scan_command() -> str:
    """The shell command that runs the program: compressed, so it fits the run's command limit.

    Raises:
        ScanError: The compressed program does not fit.
    """
    blob = base64.b85encode(zlib.compress(_PAYLOAD.read_bytes(), 9)).decode("ascii")
    command = f"python -I -c 'import base64,zlib;exec(zlib.decompress(base64.b85decode(\"{blob}\")))'"
    if len(command) > MAX_COMMAND_CHARS:
        raise ScanError("the scanner program is too large for a run command")
    return command


def scan_request(side: Side, image: str, timeout_s: int, tools_mode: ToolsMode = "off") -> RunRequest:
    """The sandbox request that scans one side."""
    command = scan_command()
    if tools_mode != "off":
        command += " && python -I /opt/scanner/scan_tools.py --merge /src"
    if len(command) > MAX_COMMAND_CHARS:
        raise ScanError("the scanner program is too large for a run command")
    return RunRequest(
        side=side,
        image=image,
        install=None,
        test=command,
        env={},
        timeout_s=timeout_s,
        result_globs=[REPORT_GLOB],
    )


def parse_report(status: RunStatus, tools_mode: ToolsMode = "off") -> ScanReport:
    """Read the report a finished run left behind.

    Raises:
        ScanError: The run failed, timed out, or left no valid report.
    """
    if status.timed_out:
        raise ScanError("the scan run timed out")
    if status.error or status.exit_code != 0:
        raise ScanError("the scan run failed")
    result = next((file for file in status.result_files if file.path == REPORT_GLOB), None)
    if result is None:
        raise ScanError(f"the scan run left no report (exit {status.exit_code})")
    try:
        report = ScanReport.model_validate_json(result.content)
    except ValidationError:
        raise ScanError("the scan report is malformed") from None
    if tools_mode != "off" and set(report.tools) != set(EXTERNAL_SCANNERS):
        raise ScanError("the scan report is missing external scanner status")
    if tools_mode == "enforce":
        require_tools(report)
    return report


def require_tools(report: ScanReport) -> None:
    """Raise on an incomplete external scan, even when its findings are advisory."""
    failures = [f"{name}={result}" for name, result in report.tools.items() if result != "ok"]
    if failures:
        raise ScanError(f"external security scans were incomplete ({', '.join(failures)})")


async def scan_side(
    sandbox: SandboxClient,
    work_item_id: uuid.UUID,
    side: Side,
    *,
    image: str,
    timeout_s: int,
    deadline: float,
    poll_interval_s: float,
    tools_mode: ToolsMode = "off",
) -> ScanReport:
    """Start a scan run, wait for it and parse its report.

    Raises:
        ScanError: See `parse_report`.
        TimeoutError: The run did not finish before `deadline` (loop time).
    """
    loop = asyncio.get_running_loop()
    run_id = await sandbox.start_run(work_item_id, scan_request(side, image, timeout_s, tools_mode))
    while True:
        status = await sandbox.get_run(run_id)
        if status.status == "finished":
            return parse_report(status, tools_mode)
        if loop.time() >= deadline:
            raise TimeoutError("the scan did not finish within the stage deadline")
        await asyncio.sleep(poll_interval_s)


def classify(work: ScanReport, base: ScanReport | None, tools_mode: ToolsMode = "off") -> list[Finding]:
    """Normalise the work-side report into findings, comparing with base.

    A finding whose fingerprint (rule, path and the text of the line, not its number) is not on base is new
    and keeps its severity. One that base also has is pre-existing: blockers and majors become minor,
    minors become info, and informational ones are dropped. Without a base report everything counts as new.
    """
    existing = Counter(f.fp for f in base.findings) if base is not None else Counter()
    out: list[Finding] = []
    for raw in work.findings:
        if existing[raw.fp] > 0:
            existing[raw.fp] -= 1
            lowered = _DOWNGRADE.get(raw.severity)
            if lowered is None:
                continue
            out.append(_finding(raw, lowered, prefix="pre-existing: "))
        elif tools_mode == "advisory" and raw.scanner in EXTERNAL_SCANNERS and raw.severity in _BLOCKING:
            out.append(_finding(raw, "minor", prefix=f"pilot ({raw.severity}): "))
        else:
            out.append(_finding(raw, raw.severity, prefix=""))
    order = {"blocker": 0, "major": 1, "minor": 2, "info": 3}
    return sorted(out, key=lambda f: (order[f.severity], f.path or "", f.line or 0))


def _finding(raw: RawFinding, severity: Severity, *, prefix: str) -> Finding:
    return Finding(
        source=f"scan:{raw.scanner}/{raw.rule}",
        severity=severity,
        path=raw.path,
        line=raw.line or None,
        message=prefix + raw.message[:500],
    )


def blocking(findings: list[Finding]) -> list[Finding]:
    """The findings that send the item back to the Coder."""
    return [f for f in findings if f.severity in _BLOCKING]


def summarize(work: ScanReport, base: ScanReport | None, findings: list[Finding]) -> dict[str, JsonValue]:
    """A small JSON summary of a scan for the step log and the result."""
    counts: dict[str, JsonValue] = {
        s: sum(1 for f in findings if f.severity == s) for s in (*_BLOCKING, "minor", "info")
    }
    by_scanner = Counter(f.source.split("/")[0] for f in findings)
    return {
        "files_scanned": work.files,
        "truncated": work.truncated or (base.truncated if base else False),
        "base_compared": base is not None,
        "counts": counts,
        "by_scanner": dict(by_scanner),
        "work_tools": dict(work.tools),
        "base_tools": dict(base.tools) if base else {},
    }
