"""Writing an agent's run history (TRD 6.8): one `agent_runs` row per run, `agent_steps` beneath it.

Every agent writes its runs, so the Agents page's decision counts are real. A step keeps its
input and output as digests, and, from Aegis v2 B2, the model's reasoning as `rationale`: redacted
with the shared redaction library and cut to RATIONALE_MAX characters (`clean_rationale`), so a
secret or personal detail the model repeated never reaches the table.

The Detect, Diagnose and Planning agents build their own rows (their steps come from their own
graphs) and call `clean_rationale`; the others (Assistant, Audit) use `record_agent_run`.
"""

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from aegis_redaction import Redactor
from opentelemetry import trace
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio import activity

from app.models.agent import Agent, AgentRun, AgentStep

# The longest rationale stored. Longer answers are cut, after redaction.
RATIONALE_MAX = 2000
_ELLIPSIS = "…"

_redactor = Redactor()


def clean_rationale(text: str | None) -> str | None:
    """The reasoning as it is stored: redacted first (so a secret straddling the cut can't leave
    half of itself behind), then cut to RATIONALE_MAX characters, an ellipsis showing the cut.
    None for no reasoning (null or blank)."""
    if text is None or not text.strip():
        return None
    redacted = _redactor.redact_text(text).strip()
    if len(redacted) <= RATIONALE_MAX:
        return redacted
    return redacted[: RATIONALE_MAX - len(_ELLIPSIS)] + _ELLIPSIS


def digest(value: Any) -> str:
    """SHA-256 of the value's canonical JSON: what a step keeps instead of its inputs."""
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def current_trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None


def activity_workflow_id(default: str) -> str:
    """The running activity's workflow id; `default` outside an activity (a test, a script)."""
    return (activity.info().workflow_id or default) if activity.in_activity() else default


@dataclass(frozen=True)
class RunStep:
    step_type: str
    latency_ms: int
    input: Any = None
    output: Any = None
    rationale: str | None = None  # raw: record_agent_run cleans it


async def record_agent_run(
    session: AsyncSession,
    agent_key: str,
    *,
    capability: str,
    product: str,
    environment: str,
    workflow_id: str,
    trigger: str,
    completed: bool,
    outcome: str | None,
    started_at: datetime,
    ended_at: datetime | None = None,
    incident_id: uuid.UUID | None = None,
    steps: Sequence[RunStep] = (),
) -> uuid.UUID | None:
    """Add one run (and its steps) of the agent to the session; the caller commits. `completed`
    maps to the status column ('completed' or 'failed'). None when there is no such agent."""
    agent = (
        await session.execute(select(Agent).where(Agent.key == agent_key))
    ).scalar_one_or_none()
    if agent is None:
        return None
    run = AgentRun(
        id=uuid.uuid4(),
        agent_id=agent.id,
        capability=capability[:32],
        product=product[:64],
        environment=environment[:32],
        incident_id=incident_id,
        workflow_id=workflow_id[:255],
        trigger=trigger[:32],
        status="completed" if completed else "failed",
        outcome=outcome[:32] if outcome else None,
        started_at=started_at,
        ended_at=ended_at or datetime.now(UTC),
        trace_id=current_trace_id(),
    )
    session.add(run)
    await session.flush()
    session.add_all(
        AgentStep(
            run_id=run.id,
            seq=n,
            step_type=step.step_type[:32],
            input_digest=digest(step.input) if step.input is not None else None,
            output_digest=digest(step.output) if step.output is not None else None,
            latency_ms=step.latency_ms,
            rationale=clean_rationale(step.rationale),
        )
        for n, step in enumerate(steps, start=1)
    )
    return run.id
