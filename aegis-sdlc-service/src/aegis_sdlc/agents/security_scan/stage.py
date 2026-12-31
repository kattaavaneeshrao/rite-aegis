"""The scanner stage: secrets, static analysis, dependencies and licences on the change, run in the sandbox."""

from __future__ import annotations

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.reviewer.audit import record_step
from aegis_sdlc.agents.security_scan import runner
from aegis_sdlc.core.config import DEFAULT_SCANNER_IMAGE, Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import Blockers, Clean, StageOutcome
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError, SandboxUnavailable
from aegis_sdlc.workspace.lifecycle import ensure_workspace

POLL_INTERVAL_S = 3.0


class ScannerStage:
    """Scans the work tree and base in the sandbox; new blocker or major findings send the item back.

    Args:
        sandbox: The sandbox plane.
        factory: Session factory (the stage writes step-log entries).
        settings: Timeouts, the scanner image key and whether fixture sources are allowed.
        poll_interval_s: Seconds between status polls of a running scan.
    """

    stage = Stage.SCANNER

    def __init__(
        self,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        poll_interval_s: float = POLL_INTERVAL_S,
    ) -> None:
        self._sandbox = sandbox
        self._factory = factory
        self._settings = settings
        self._poll = poll_interval_s

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Run the stage.

        Raises:
            runner.ScanError: The scan could not produce a report.
            TimeoutError: A scan did not finish within the stage deadline.
        """
        item_id = ctx.work_item.id
        tools_mode = self._settings.scanner_tools_mode
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._settings.stage_timeout_seconds
        await ensure_workspace(
            self._factory,
            self._sandbox,
            work_item_id=item_id,
            allow_fixtures=self._settings.sandbox_allow_fixtures,
        )

        async def scan_pair(
            image: str, mode: runner.ToolsMode, scan_deadline: float
        ) -> tuple[runner.ScanReport, runner.ScanReport | None]:
            async def scan(side: runner.Side) -> runner.ScanReport:
                report = await runner.scan_side(
                    self._sandbox,
                    item_id,
                    side,
                    image=image,
                    timeout_s=self._settings.test_run_timeout_seconds,
                    deadline=scan_deadline,
                    poll_interval_s=self._poll,
                    tools_mode=mode,
                )
                if mode == "advisory":
                    runner.require_tools(report)
                return report

            async with asyncio.timeout_at(scan_deadline):
                work = await scan("work")
                return work, await scan("base") if work.findings else None

        image = self._settings.scanner_image
        effective_mode = tools_mode
        fallback_reason = None
        if tools_mode == "off":
            work, base = await scan_pair(image, tools_mode, deadline)
        else:
            # Leave part of the stage deadline for a complete legacy work/base pass.
            primary_deadline = (loop.time() + deadline) / 2
            try:
                work, base = await scan_pair(image, tools_mode, primary_deadline)
            except SandboxError as exc:
                if exc.code != "unknown_image":
                    raise
                fallback_reason = "scanner image is missing from the sandbox allowlist"
            except runner.ScanError as exc:
                fallback_reason = str(exc)
            except SandboxUnavailable:
                fallback_reason = "sandbox was unavailable during the external scan"
            except TimeoutError:
                fallback_reason = "external scan timed out"
            if fallback_reason is not None:
                image = DEFAULT_SCANNER_IMAGE
                effective_mode = "off"
                work, base = await scan_pair(image, effective_mode, deadline)
        findings = runner.classify(work, base, effective_mode)
        stop = runner.blocking(findings)
        await record_step(
            self._factory,
            ctx,
            kind=StepKind.CHECK,
            decision="blockers" if stop else "clean",
            rationale=(
                f"external scan failed ({fallback_reason}); used the legacy scanner. "
                if fallback_reason
                else ""
            )
            + "scanners ran in the run container on the work tree"
            + (" and on base" if base else "")
            + f"; {len(stop)} new blocking finding(s)",
            input={
                "image": self._settings.scanner_image,
                "scanners": ["secrets", "sast", "dependencies", "licences"],
                "scanner_tools_mode": tools_mode,
            },
            output={
                **runner.summarize(work, base, findings),
                "effective_image": image,
                "fallback_reason": fallback_reason,
            },
        )
        if stop:
            return Blockers(findings=findings[: runner.MAX_LISTED])
        # advisories travel with the outcome so the reviewer and the result can show them
        return Clean(findings=findings[: runner.MAX_LISTED])
