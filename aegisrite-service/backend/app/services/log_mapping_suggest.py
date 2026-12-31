"""Suggest from Loki (Catalog, Log mapping): read a sample of an environment's logs from the Loki
on its saved System Map, draft a log mapping for them in code, and ask the model only about what
code left thin (app.signals.mapping_suggest says how).

Nothing is saved: the draft goes back to the console, where an Admin edits it and saves it with
a reason through PUT log-mapping, which checks and audits it as any other save.
"""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from aegis_connector import AuthError, ConfigError, RateLimitedError, SourceUnavailableError
from aegis_redaction import Redactor
from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.gateway import LLMGateway, Message
from app.ai.structured import INVALID, MODEL_DOWN, NO_MODEL, OK, structured_call
from app.core.errors import HTTP_422, AppError
from app.integrations.maps import saved_components, secret_states
from app.integrations.secrets import SecretBox, SecretsUnavailableError
from app.integrations.sources import LOKI, source_from_component
from app.models.product import Environment, Product
from app.prompts import render
from app.settings.sources import LokiSource
from app.signals.connectors import client_settings
from app.signals.mapping_suggest import (
    PROMPT,
    RETRY_PROMPT,
    SCHEMA,
    TASK,
    Draft,
    SampleLine,
    Suggestion,
    adopt,
    draft,
    model_data,
    thin_fields,
    validate_answer,
)

logger = logging.getLogger(__name__)

SAMPLE_LIMIT = 1000
# The last hour first; a quiet application gets the last day.
WINDOWS = (timedelta(hours=1), timedelta(hours=24))
MIN_LINES = 50
MODEL_BUDGET_SECONDS = 45.0


def _error(code: str, message: str, status_code: int = HTTP_422) -> AppError:
    return AppError(status_code=status_code, code=code, message=message)


async def environment_loki(
    session: AsyncSession, box: SecretBox, product: str, environment: str
) -> LokiSource:
    """The Loki on the environment's saved System Map, as the signals service would read it."""
    env = await session.scalar(
        select(Environment)
        .join(Product, Product.id == Environment.product_id)
        .where(Product.key == product, Environment.key == environment)
    )
    if env is None:
        raise _error(
            "ENVIRONMENT_NOT_FOUND",
            f"{product} has no environment {environment}",
            status.HTTP_404_NOT_FOUND,
        )
    try:
        found = await saved_components(session, env.id, box, types={LOKI})
    except SecretsUnavailableError as exc:
        raise _error(
            "SECRETS_UNAVAILABLE", f"The Loki's credentials can't be opened: {exc}"
        ) from exc
    if not found:
        raise _error(
            "NO_LOKI",
            f"{product}/{environment} has no Loki on its saved System Map: add it there, test it "
            "and save the map, then suggest again",
        )
    component, secrets = found[0]
    states = (await secret_states(session, env.id, draft=False)).get(component["id"], {})
    return source_from_component(product, env.key, component, secrets, states)


async def sample(
    source: LokiSource,
    *,
    now: datetime | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[SampleLine]:
    """The newest lines the environment's selector matches, redacted as ingest redacts them."""
    from aegis_connector_loki.client import LokiClient
    from aegis_connector_loki.config import parse_config

    end = now or datetime.now(UTC)
    config, secrets = client_settings(source)
    try:
        client = LokiClient(parse_config(config, secrets), secrets, transport=transport)
    except ConfigError as exc:
        raise _error("LOKI_UNUSABLE", f"The saved Loki can't be used: {exc}") from exc
    entries: list[Any] = []
    try:
        for window in WINDOWS:
            entries = await client.query_range(
                start_ns=_ns(end - window),
                end_ns=_ns(end),
                limit=SAMPLE_LIMIT,
                direction="backward",
            )
            if len(entries) >= MIN_LINES:
                break
    except (AuthError, ConfigError, RateLimitedError, SourceUnavailableError) as exc:
        raise _error("LOKI_UNREACHABLE", f"Loki didn't give the sample: {exc}") from exc
    finally:
        await client.aclose()
    redactor = Redactor()
    lines: list[SampleLine] = []
    for entry in entries:
        clean = redactor.redact_json({"line": entry.line, "labels": dict(entry.labels)})
        lines.append(SampleLine(labels=clean["labels"], text=clean["line"]))
    return lines


def _ns(moment: datetime) -> int:
    return int(moment.timestamp() * 1_000_000_000)


async def ask_model(llm: LLMGateway, made: Draft, thin: Sequence[str]) -> str:
    """Ask the model about the thin fields and keep what improves the draft. Returns what
    happened, in one word or a short reason, for the console."""
    outcome = await structured_call(
        llm,
        TASK,
        [
            Message.system(render(PROMPT, product=made.product, fields=", ".join(thin))),
            Message.data("Log sample", model_data(made, thin)),
        ],
        SCHEMA,
        budget_seconds=MODEL_BUDGET_SECONDS,
        validate=lambda answer: validate_answer(answer, made),
        retry_prompt=RETRY_PROMPT,
        precheck=True,
    )
    if outcome.kind in (NO_MODEL, MODEL_DOWN):
        return outcome.kind
    if outcome.kind == INVALID:
        logger.info("The model's log mapping can't be used: %s", outcome.error)
        return "invalid_answer"
    if outcome.kind != OK:
        return outcome.skipped
    kept = adopt(made, outcome.value)
    return "used" if kept else "no_change"


async def suggest(
    lines: Sequence[SampleLine],
    product: str,
    environment: str,
    *,
    llm: LLMGateway,
    model_off: str | None = None,
) -> Suggestion:
    """Code's draft for the lines, with the model asked about the thin fields unless
    `model_off` says why not ("off": the Admin unticked it; "paused": the Assistant is paused)."""
    if not lines:
        raise _error(
            "NO_LINES",
            f"The Loki of {product}/{environment} has no lines for its selector in the last "
            f"{int(WINDOWS[-1].total_seconds() // 3600)} hours: check the selector, or suggest "
            "again once the application has logged",
        )
    made = draft(lines, product, environment)
    thin = thin_fields(made.shares())
    model = "not_asked"
    if thin and model_off is not None:
        model = model_off
        if model_off == "paused":
            made.notes.append("The Assistant agent is paused here, so the model wasn't asked")
    elif thin:
        model = await ask_model(llm, made, thin)
    if len(lines) < MIN_LINES:
        made.notes.append(
            f"Only {len(lines)} lines were found in the last day: suggest again once the "
            "application has logged more, to be surer"
        )
    return made.report(model)
