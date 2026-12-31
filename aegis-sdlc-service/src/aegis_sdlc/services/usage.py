"""What the service is doing, for operators: Prometheus metrics, and model tokens by client, repository, agent and model.

Both are read from the database when asked (nothing is counted in a process, so several API processes and workers
report the same figures). Tokens come from the audit log: every model call of an agent (`model_call` entries) and
every Supervisor and Dev Lead decision record the tokens they used. No prices: the models and their prices are
configured in Aegis.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

_TOKENS = sa.text(
    """
    SELECT w.client_id AS client, w.repo_full_name AS repository, t.agent, t.model, sum(t.tokens) AS tokens
    FROM (
        SELECT work_item_id, coalesce(input->>'agent', stage) AS agent, coalesce(output->>'model', '') AS model,
               coalesce((output->>'input_tokens')::bigint, 0) + coalesce((output->>'output_tokens')::bigint, 0)
                   AS tokens,
               at
        FROM step_log WHERE kind = 'model_call' AND output ? 'input_tokens'
        UNION ALL
        SELECT work_item_id, coalesce(input->>'agent_key', stage), coalesce(input->>'model', ''),
               coalesce((input->>'tokens')::bigint, 0), at
        FROM step_log WHERE kind = 'decision' AND stage IN ('supervisor', 'dev_lead') AND input ? 'tokens'
    ) t
    JOIN work_items w ON w.id = t.work_item_id
    WHERE t.at >= :since
    GROUP BY w.client_id, w.repo_full_name, t.agent, t.model
    ORDER BY tokens DESC
    """
)


@dataclass(frozen=True)
class TokenUse:
    """Model tokens one agent (or decider) used on one model, for one client's repository."""

    client: str
    repository: str
    agent: str
    model: str
    tokens: int


async def token_use(session: AsyncSession, since: datetime) -> list[TokenUse]:
    """Model tokens used since `since`, by client, repository, agent and model, most first."""
    rows = await session.execute(_TOKENS, {"since": since})
    return [
        TokenUse(r.client, r.repository or "", r.agent or "", r.model or "", int(r.tokens or 0)) for r in rows
    ]


# name, help, query returning (labels..., value)
_GAUGES: tuple[tuple[str, str, tuple[str, ...], str], ...] = (
    (
        "sdlc_work_items",
        "Work items by status.",
        ("status",),
        "SELECT status, count(*) FROM work_items GROUP BY status",
    ),
    (
        "sdlc_stage_runs",
        "Stage runs by stage and status.",
        ("stage", "status"),
        "SELECT stage, status, count(*) FROM stage_runs GROUP BY stage, status",
    ),
    (
        "sdlc_decisions",
        "Decisions written by the Supervisor, the Dev Lead and the hard limits.",
        ("decider",),
        "SELECT stage, count(*) FROM step_log WHERE kind = 'decision' "
        "AND stage IN ('supervisor', 'dev_lead', 'limit') GROUP BY stage",
    ),
    (
        "sdlc_failed_work_items",
        "Failed work items by reason.",
        ("reason",),
        "SELECT coalesce(reason, ''), count(*) FROM work_items WHERE status = 'FAILED' GROUP BY reason",
    ),
    (
        "sdlc_work_items_waiting_for_a_decider",
        "Work items whose Supervisor's or Dev Lead's model gives no decision now.",
        (),
        "SELECT count(*) FROM work_items WHERE decider_waiting_since IS NOT NULL",
    ),
    (
        "sdlc_inbox_signals_waiting",
        "Signals kept for a graph that it has not taken yet.",
        (),
        "SELECT count(*) FROM item_inbox WHERE taken_at IS NULL AND handed_over_at IS NULL",
    ),
    (
        "sdlc_events_undelivered",
        "Events to the client not delivered yet (parked ones not counted).",
        (),
        "SELECT count(*) FROM work_item_events WHERE delivered_at IS NULL AND parked_at IS NULL",
    ),
    (
        "sdlc_events_parked",
        "Events delivery gave up on, waiting for an operator's replay (aegis-sdlc events replay).",
        (),
        "SELECT count(*) FROM work_item_events WHERE delivered_at IS NULL AND parked_at IS NOT NULL",
    ),
)


def _label(value: object) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


async def metrics_text(session: AsyncSession) -> str:
    """The gauges in Prometheus' text format."""
    lines: list[str] = []
    for name, help_text, labels, query in _GAUGES:
        lines += [f"# HELP {name} {help_text}", f"# TYPE {name} gauge"]
        for row in await session.execute(sa.text(query)):
            values = tuple(row)
            if labels:
                pairs = ",".join(f'{k}="{_label(v)}"' for k, v in zip(labels, values[:-1], strict=True))
                lines.append(f"{name}{{{pairs}}} {values[-1]}")
            else:
                lines.append(f"{name} {values[-1]}")
    return "\n".join(lines) + "\n"
