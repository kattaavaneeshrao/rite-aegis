"""What connector methods return: poll results, health, check results and the connection test report."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

from aegis_connector.errors import ConnectorError
from aegis_connector.events import SignalEvent


@dataclass(frozen=True, slots=True)
class PollResult:
    """One ``poll`` call's output.

    ``next_cursor`` is saved only after the events were published. ``None`` means "keep the cursor I
    already have" (nothing new was seen). ``has_more`` asks the runner to poll again at once instead of
    waiting for the next interval, which is how a connector drains a backlog.
    """

    events: Sequence[SignalEvent]
    next_cursor: str | None = None
    has_more: bool = False


class HealthState(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    DOWN = "down"


class HealthReport(BaseModel):
    """The connector's own view of its health, for the Sources screen."""

    model_config = ConfigDict(frozen=True)

    state: HealthState
    detail: str = ""
    checked_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class CheckResult(BaseModel):
    """The outcome of one named health check (TRD 9.6 ``run_check``)."""

    model_config = ConfigDict(frozen=True)

    check_id: str
    ok: bool
    detail: str = ""
    latency_ms: float | None = None
    observed: dict[str, JsonValue] = Field(default_factory=dict)


class StepStatus(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIPPED = "skipped"


class StepResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    status: StepStatus
    detail: str = ""
    hint: str | None = None
    duration_ms: float = 0.0


class ConnectionTestReport(BaseModel):
    """The result of ``test()``: every step in order, with a readable reason for the first failure."""

    model_config = ConfigDict(frozen=True)

    steps: list[StepResult]

    @property
    def ok(self) -> bool:
        """True when no step failed. Warnings do not fail a test."""
        return all(step.status is not StepStatus.FAIL for step in self.steps)

    @property
    def first_failure(self) -> StepResult | None:
        return next((step for step in self.steps if step.status is StepStatus.FAIL), None)


@dataclass(frozen=True, slots=True)
class StepOutcome:
    """Return this from a step to report a warning instead of plain success."""

    detail: str
    warn: bool = False


StepAction = Callable[[], Awaitable["str | StepOutcome | None"]]


@dataclass(frozen=True, slots=True)
class Step:
    """One stage of a connection test.

    ``run`` succeeds by returning (optionally a detail string or a ``StepOutcome``) and fails by raising.
    A ``required`` step that fails stops the test and the remaining steps are marked skipped; a step that
    is not required becomes a warning and the test carries on.
    """

    name: str
    run: StepAction
    hint: str | None = None
    required: bool = True


def _failure_text(error: Exception) -> tuple[str, str | None]:
    if isinstance(error, ConnectorError):
        return error.message, error.hint
    return f"{type(error).__name__}: {error}", None


async def run_steps(steps: Sequence[Step]) -> ConnectionTestReport:
    """Run the steps in order and build the report. Never raises (except on cancellation)."""
    results: list[StepResult] = []
    stopped = False
    for step in steps:
        if stopped:
            results.append(
                StepResult(
                    name=step.name, status=StepStatus.SKIPPED, detail="not run: an earlier step failed"
                )
            )
            continue
        started = time.perf_counter()
        try:
            outcome = await step.run()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            elapsed = (time.perf_counter() - started) * 1000
            detail, error_hint = _failure_text(error)
            status = StepStatus.FAIL if step.required else StepStatus.WARN
            results.append(
                StepResult(
                    name=step.name,
                    status=status,
                    detail=detail,
                    hint=error_hint or step.hint,
                    duration_ms=elapsed,
                )
            )
            stopped = step.required
            continue
        elapsed = (time.perf_counter() - started) * 1000
        if isinstance(outcome, StepOutcome):
            status = StepStatus.WARN if outcome.warn else StepStatus.OK
            detail = outcome.detail
        else:
            status = StepStatus.OK
            detail = outcome or ""
        results.append(StepResult(name=step.name, status=status, detail=detail, duration_ms=elapsed))
    return ConnectionTestReport(steps=results)
