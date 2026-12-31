"""The AI models an Admin sets up in the console, and which one each agent calls (story M-05).

    llm = await model_gateways().for_agent("detect")
    result = await llm.complete_structured(...)

- An Admin adds or changes a model (its kind, address, model name, API key and limits). Aegis
  asks it a fixed question with no data first, and saves only when it answers: test, then save.
- Only the agents whose code calls a model can be linked to one: Detect, Diagnose, Planning,
  Assistant, Verify, Oversight and Audit (MODEL_AGENTS). Each picks its model from a dropdown;
  a model in use can't be deleted.
- `ModelGateways` gives an agent the gateway for its linked model, read again every
  MODEL_REFRESH_SECONDS, so a change in the console needs no restart. A gateway is kept per
  model revision, so its outage breaker carries over between calls. An agent with no usable
  model gets a gateway that answers Unavailable("no_model") at once: its fallback decides.

The four stage agents of the SDLC Service (SDLC_MODEL_AGENTS) have a link too, but they run in
that service: it reaches their models through Aegis's internal gateway endpoint, never in this
process (`for_sdlc_agent`; `for_agent` refuses them). Two rules guard those links (SDLC Service
architecture v7): only a model marked "fit for coding" can be linked to the Planner, the QA test
writer or the Coder, and the Reviewer's model must differ from the Coder's.

Every change is written to the audit ledger; the API key never is, nor is it ever returned.
"""

import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.providers import ProviderRequest, StubProvider
from app.ai.usage import sink_for
from app.core.agent_keys import SDLC_AGENTS, SDLC_CODER, SDLC_CODING_AGENTS, SDLC_REVIEWER
from app.core.config import settings
from app.core.database import async_session_factory
from app.integrations.addresses import check_url, origin_of
from app.integrations.secrets import SecretBox, SecretsUnavailableError, hint, secret_box
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.models.agent import Agent
from app.models.ai_model import AIModel
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.settings.model import ModelConfig, ModelProvider

StructuredOutput = Literal["json_schema", "json_object", "prompt"]
OUTPUTS: tuple[StructuredOutput, ...] = ("json_schema", "json_object", "prompt")


@dataclass(frozen=True)
class ModelKind:
    """A kind of model server an Admin can choose, with what the console suggests for it."""

    label: str
    provider: ModelProvider
    family: Literal["hosted", "open_source"]
    url_placeholder: str
    model_placeholder: str
    # How the server is asked for JSON; every answer is still checked against the schema.
    structured_output: StructuredOutput
    hint: str


# Canned answers, for offline evaluations and tests only: never a kind an Admin can choose.
STAND_IN = "Stand-in (stub)"
# Open-source models run on Rite's own servers; each of these serves the OpenAI chat API, so
# one client calls them all. A self-hosted server on plain http needs an Admin to allow its host
# (Governance, Plain-http hosts).
KIND_LIST: tuple[ModelKind, ...] = (
    ModelKind(
        "vLLM",
        "openai",
        "open_source",
        "http://llm-host:8000/v1",
        "Qwen/Qwen3-32B",
        "json_schema",
        "Open-source models (Qwen, Llama, Mistral...) served by vLLM",
    ),
    ModelKind(
        "Ollama",
        "openai",
        "open_source",
        "http://ollama-host:11434/v1",
        "qwen3:32b",
        "json_schema",
        "Open-source models pulled into Ollama (0.5 or later for JSON schema)",
    ),
    ModelKind(
        "Hugging Face TGI",
        "openai",
        "open_source",
        "http://tgi-host:8080/v1",
        "tgi",
        "json_object",
        "Open-source models served by Text Generation Inference",
    ),
    ModelKind(
        "LM Studio / llama.cpp",
        "openai",
        "open_source",
        "http://llm-host:1234/v1",
        "qwen3-32b-instruct",
        "prompt",
        "Open-source models in GGUF form on LM Studio or a llama.cpp server",
    ),
    ModelKind(
        "OpenAI",
        "openai",
        "hosted",
        "https://api.openai.com/v1",
        "gpt-4.1-mini",
        "json_schema",
        "OpenAI's own API, with an API key from platform.openai.com",
    ),
    ModelKind(
        "Anthropic",
        "anthropic",
        "hosted",
        "https://api.anthropic.com/v1",
        "claude-sonnet-5-5",
        "json_schema",
        "Claude models on Anthropic's API, with an API key from console.anthropic.com",
    ),
    ModelKind(
        "Groq",
        "openai",
        "hosted",
        "https://api.groq.com/openai/v1",
        "openai/gpt-oss-120b",
        # Groq takes a JSON schema on some models only; JSON mode works on all of them.
        "json_object",
        "Open models hosted by Groq, with an API key from console.groq.com",
    ),
    ModelKind(
        "OpenAI-compatible",
        "openai",
        "hosted",
        "https://llm.example.com/v1",
        "model-name",
        "json_schema",
        "Any other server with the OpenAI chat API, hosted or not",
    ),
    ModelKind(
        "Azure OpenAI",
        "azure",
        "hosted",
        "https://<resource>.openai.azure.com/openai/deployments/<deployment>",
        "gpt-4o-mini",
        "json_schema",
        "A deployment in Azure OpenAI",
    ),
)
KIND_BY_LABEL = {kind.label: kind for kind in KIND_LIST}
KINDS: dict[str, ModelProvider] = {kind.label: kind.provider for kind in KIND_LIST}
# The registry's agents whose code calls a model; the others have no model to choose. The
# Diagnose agent explains incidents; the Assistant agent does the rest that talks: Ask Aegis,
# the health commentary and shift reports (the user's call, 19 Oct). Verify and Oversight use a
# model too, from the Aegis v2 flow: Verify is planned (B6), Oversight reviews decisions (B7),
# and Audit's periodic review of decisions (B7); Audit's hourly chain check needs none.
MODEL_AGENTS = ("detect", "diagnose", "planning", "assistant", "verify", "oversight", "audit")
# The SDLC Service's stage agents also call a model, but from inside that service, through Aegis's
# internal gateway endpoint. They are kept apart from MODEL_AGENTS on purpose: the in-process
# gateway (`for_agent`), the evaluations' `--agent` choice, the demo's bootstrap link and the
# "no model, so only its fallback decides" hints are all about agents that run in Aegis.
SDLC_MODEL_AGENTS = SDLC_AGENTS
# Every agent an Admin can link a model to.
LINKABLE_AGENTS = (*MODEL_AGENTS, *SDLC_MODEL_AGENTS)
MODEL_REFRESH_SECONDS = 10.0

Responders = dict[str, Callable[[ProviderRequest], Any]]


class ModelError(Exception):
    """A request about a model that can't be done; `code` is the API's error code."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


class ModelIn(BaseModel):
    """A model's settings as an Admin enters them (the API key is given on its own)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    kind: str
    base_url: str = Field(default="", max_length=500)
    model: str = Field(default="", max_length=120)
    timeout_seconds: int = Field(gt=0, le=600)
    answer_timeout_seconds: int = Field(gt=0, le=600)
    max_input_chars: int = Field(ge=1000, le=1_000_000)
    outside_network: bool = False
    # Left out: the kind's usual one.
    structured_output: StructuredOutput | None = None
    # Fit to plan, write tests and write code for the SDLC Service's Planner, QA and Coder. Left
    # out: a new model is not fit; a saved model keeps what it has.
    fit_for_coding: bool | None = None


def problems(data: ModelIn) -> list[str]:
    """Everything wrong with the settings, before anything is called."""
    found: list[str] = []
    if data.kind not in KINDS:
        found.append(f"Kind: one of {', '.join(KINDS)}")
        return found
    if not data.base_url.strip():
        found.append("Base URL: fill it in")
    else:
        problem = check_url(data.base_url.strip())
        if problem:
            found.append(f"Base URL: {problem}")
    if not data.model.strip():
        found.append("Model: fill it in")
    if data.answer_timeout_seconds < data.timeout_seconds:
        found.append("Timeout for whole answers: at least the timeout")
    budget = min(settings.solution_budget_seconds, settings.chat_turn_seconds)
    if data.answer_timeout_seconds >= budget:
        # The answer is kept back from a solution's or a chat turn's budget; the loop needs time.
        found.append(f"Timeout for whole answers: less than {budget} s")
    return found


def config_of(row: AIModel, api_key: str | None) -> ModelConfig:
    return ModelConfig(
        provider=KINDS.get(row.kind, "none"),
        base_url=row.base_url,
        model=row.model,
        api_key=api_key,
        timeout_seconds=row.timeout_seconds,
        answer_timeout_seconds=row.answer_timeout_seconds,
        max_input_chars=row.max_input_chars,
        breaker_failures=settings.llm_breaker_failures,
        breaker_seconds=settings.llm_breaker_seconds,
        structured_output=row.structured_output,
        name=row.name,
        unavailable="" if row.kind in KINDS else f"{row.name}: unknown kind {row.kind!r}",
    )


def stand_in(responders: Responders | None = None) -> LLMGateway:
    """The stand-in model, for tools that run without the database (offline evaluations)."""
    config = ModelConfig(
        provider="stub",
        base_url="",
        model="stub",
        api_key=None,
        timeout_seconds=20,
        answer_timeout_seconds=40,
        max_input_chars=24_000,
        breaker_failures=settings.llm_breaker_failures,
        breaker_seconds=settings.llm_breaker_seconds,
        name=STAND_IN,
    )
    return LLMGateway(config, provider=StubProvider(responders=responders))


def gateway_from_env(
    env: Mapping[str, str] | None = None, *, prefix: str = "EVAL_LLM"
) -> LLMGateway | None:
    """A gateway for an OpenAI-compatible endpoint named by environment variables, for the
    evaluations (`make eval-diagnose`): `<prefix>_BASE_URL` and `<prefix>_MODEL` are required, and
    `<prefix>_API_KEY` (never written anywhere), `_STRUCTURED_OUTPUT` (json_schema, json_object or
    prompt), `_TIMEOUT_SECONDS` and `_ANSWER_TIMEOUT_SECONDS` are optional. None when the base URL
    or the model is not set, so the console's model link (or the stand-in) is used instead."""
    values = os.environ if env is None else env
    base_url = values.get(f"{prefix}_BASE_URL", "").strip()
    model = values.get(f"{prefix}_MODEL", "").strip()
    if not (base_url and model):
        return None
    structured = values.get(f"{prefix}_STRUCTURED_OUTPUT", "json_schema").strip()
    if structured not in OUTPUTS:
        raise ValueError(f"{prefix}_STRUCTURED_OUTPUT must be one of {', '.join(OUTPUTS)}")
    config = ModelConfig(
        provider="openai",
        base_url=base_url,
        model=model,
        api_key=values.get(f"{prefix}_API_KEY", "").strip() or None,
        timeout_seconds=int(values.get(f"{prefix}_TIMEOUT_SECONDS", "30")),
        answer_timeout_seconds=int(values.get(f"{prefix}_ANSWER_TIMEOUT_SECONDS", "40")),
        max_input_chars=24_000,
        breaker_failures=settings.llm_breaker_failures,
        breaker_seconds=settings.llm_breaker_seconds,
        structured_output=structured,
        name=f"{prefix} (from the environment)",
    )
    return LLMGateway(config)


def no_model(reason: str) -> ModelConfig:
    return ModelConfig(
        provider="none",
        base_url="",
        model="",
        api_key=None,
        timeout_seconds=1,
        answer_timeout_seconds=1,
        # No cap of its own: the call is never sent, and says no_model whatever its size.
        max_input_chars=1_000_000,
        breaker_failures=settings.llm_breaker_failures,
        breaker_seconds=settings.llm_breaker_seconds,
        unavailable=reason,
    )


async def test_model(
    tester: ConnectionTester, data: ModelIn, api_key: str | None
) -> ConnectionResult:
    """Ask the model a fixed question with no data in it, as Test connection does."""
    # Azure and Anthropic each have their own; every other kind speaks the OpenAI chat API.
    kind = {"azure": "Azure OpenAI", "anthropic": "Anthropic"}.get(
        KINDS[data.kind], "OpenAI-compatible"
    )
    values = {"kind": kind, "url": data.base_url.strip(), "model": data.model.strip()}
    return await tester.test("llm", values, {"api_key": api_key} if api_key else {})


# --- the console ---


async def models(session: AsyncSession) -> list[AIModel]:
    return list((await session.execute(select(AIModel).order_by(AIModel.name))).scalars())


async def users_of(session: AsyncSession) -> dict[uuid.UUID, list[str]]:
    """Model id -> the names of the agents linked to it."""
    rows = await session.execute(
        select(Agent.ai_model_id, Agent.name).where(Agent.ai_model_id.is_not(None))
    )
    linked: dict[uuid.UUID, list[str]] = {}
    for model_id, name in rows.tuples():
        if model_id is not None:
            linked.setdefault(model_id, []).append(name)
    return linked


async def _get(session: AsyncSession, model_id: uuid.UUID) -> AIModel:
    row = await session.get(AIModel, model_id)
    if row is None:
        raise ModelError("MODEL_NOT_FOUND", "There is no such model")
    return row


# --- the SDLC Service's rules ---


def endpoint_of(base_url: str, model: str) -> tuple[str, str]:
    """The server address and model name, as compared to tell two entries apart."""
    return base_url.strip().rstrip("/").lower(), model.strip().lower()


def is_same_model(first: AIModel, second: AIModel) -> bool:
    """Whether two entries are the same model: one record, or the same server address and model
    name (a second entry for the same model would otherwise get past the Reviewer rule)."""
    return first.id == second.id or endpoint_of(first.base_url, first.model) == endpoint_of(
        second.base_url, second.model
    )


async def _agent_models(session: AsyncSession, keys: tuple[str, ...]) -> dict[str, AIModel]:
    """The model linked to each of these agents now (an agent with none is left out)."""
    rows = await session.execute(
        select(Agent.key, AIModel)
        .join(AIModel, AIModel.id == Agent.ai_model_id)
        .where(Agent.key.in_(keys))
    )
    linked: dict[str, AIModel] = {}
    for key, model in rows.tuples():
        linked[key] = model
    return linked


INDEPENDENCE_WARNING = (
    "The Code reviewer uses the same model as the Coding agent, so its review is not independent"
)


async def independence(session: AsyncSession) -> tuple[str | None, set[uuid.UUID]]:
    """The warning when the Reviewer and the Coder are linked to the same model (one record, or
    the same server address and model name), and the ids of the two models it concerns; (None,
    empty) otherwise. Saving is never blocked by it."""
    linked = await _agent_models(session, (SDLC_CODER, SDLC_REVIEWER))
    coder, reviewer = linked.get(SDLC_CODER), linked.get(SDLC_REVIEWER)
    if coder is not None and reviewer is not None and is_same_model(coder, reviewer):
        return INDEPENDENCE_WARNING, {coder.id, reviewer.id}
    return None, set()


async def independence_warning(session: AsyncSession) -> str | None:
    return (await independence(session))[0]


async def _check_link(session: AsyncSession, agent_key: str, model: AIModel) -> None:
    """The SDLC rule for linking `model` to the agent: fit for coding (Planner, QA, Coder). The
    Reviewer using the Coder's model is not refused: `independence_warning` says so."""
    if agent_key in SDLC_CODING_AGENTS and not model.fit_for_coding:
        raise ModelError(
            "MODEL_NOT_FIT_FOR_CODING",
            f"{model.name} is not marked fit for coding; only such models can be linked to "
            f"{agent_key}. An Admin marks a model under AI models first",
            {"model": model.name, "agent": agent_key},
        )


async def _check_model_change(session: AsyncSession, row: AIModel, *, fit: bool) -> None:
    """The SDLC rules for changing a saved model, which agents may already use: it cannot stop
    being fit for coding while the Planner, QA or Coder use it."""
    used = await _agent_models(session, (*SDLC_CODING_AGENTS, SDLC_REVIEWER))
    mine = [key for key, linked in used.items() if linked.id == row.id]
    coding = [key for key in mine if key in SDLC_CODING_AGENTS]
    if coding and not fit:
        raise ModelError(
            "MODEL_USED_FOR_CODING",
            f"{', '.join(coding)} use {row.name}, so it must stay fit for coding; choose "
            "another model for them first",
            {"agents": coding},
        )


async def set_fit_for_coding(
    session: AsyncSession, model_id: uuid.UUID, fit: bool, *, actor: str, reason: str
) -> AIModel:
    """Mark a model fit (or no longer fit) for coding, without testing it again. The caller
    commits."""
    row = await _get(session, model_id)
    if row.fit_for_coding != fit:
        await _check_model_change(session, row, fit=fit)
        row.fit_for_coding = fit
        row.updated_by, row.updated_at = actor, datetime.now(UTC)
        await session.flush()
        await AuditRepository(session).append_block(
            "AI_MODEL_FIT_CHANGED",
            {"model": row.name, "fit_for_coding": fit},
            actor=AuditActor.user(actor),
            target_type="ai_model",
            target_id=str(row.id),
            reason=reason,
        )
    return row


@dataclass(frozen=True)
class KeyChange:
    """What happens to the API key: keep it, set a new one, or clear it."""

    value: str | None = None
    clear: bool = False


async def save_model(
    session: AsyncSession,
    model_id: uuid.UUID | None,
    data: ModelIn,
    key: KeyChange,
    *,
    actor: str,
    reason: str,
    tester: ConnectionTester,
    box: SecretBox,
) -> tuple[AIModel, ConnectionResult]:
    """Add (model_id None) or change a model. It is tested with the new settings first and
    saved only if it answers; a failed test saves nothing. The caller commits."""
    found = problems(data)
    if found:
        raise ModelError("MODEL_INVALID", "Fix these first", {"problems": found})
    row = await _get(session, model_id) if model_id else None
    clash = await session.scalar(select(AIModel).where(AIModel.name == data.name.strip()))
    if clash is not None and (row is None or clash.id != row.id):
        raise ModelError("MODEL_NAME_TAKEN", f"There is already a model called {data.name!r}")
    if data.fit_for_coding is not None:
        fit = data.fit_for_coding
    else:
        fit = row.fit_for_coding if row else False
    if row is not None:
        await _check_model_change(session, row, fit=fit)
    if key.clear:
        api_key = None
    elif key.value is not None:
        api_key = key.value
    else:
        if row and row.api_key_sealed and origin_of(row.base_url) != origin_of(data.base_url):
            raise ModelError(
                "MODEL_KEY_NEEDS_REENTRY",
                "The address changed, so the saved API key is not sent to it: enter the API "
                "key again for the new address (or clear it)",
            )
        api_key = box.open(row.api_key_sealed) if row and row.api_key_sealed else None
    result = await test_model(tester, data, api_key)
    if not result.ok:
        raise ModelError(
            "MODEL_TEST_FAILED", f"Not saved: {result.detail}", {"detail": result.detail}
        )
    now = datetime.now(UTC)
    before = _public(row) if row else None
    if row is None:
        row = AIModel(id=uuid.uuid4(), revision=0, fit_for_coding=False)
        session.add(row)
    row.name, row.kind = data.name.strip(), data.kind
    row.base_url, row.model = data.base_url.strip().rstrip("/"), data.model.strip()
    row.timeout_seconds = data.timeout_seconds
    row.answer_timeout_seconds = data.answer_timeout_seconds
    row.max_input_chars = data.max_input_chars
    row.outside_network = data.outside_network
    row.structured_output = data.structured_output or KIND_BY_LABEL[data.kind].structured_output
    row.fit_for_coding = fit
    if key.clear or key.value is not None:
        row.api_key_sealed = box.seal(api_key) if api_key else None
        row.api_key_hint = hint(api_key) if api_key else ""
    row.revision = (row.revision or 0) + 1
    row.last_test = {
        "ok": True,
        "detail": result.detail,
        "latency_ms": result.latency_ms,
        "at": now.isoformat(),
    }
    row.updated_by, row.updated_at = actor, now
    await session.flush()
    after = _public(row)
    changed = sorted(k for k in after if before is None or before.get(k) != after[k])
    await AuditRepository(session).append_block(
        "AI_MODEL_SAVED",
        {
            "model": row.name,
            "added": before is None,
            "changed": changed,
            "api_key": "cleared" if key.clear else "replaced" if key.value else "unchanged",
            "test": result.detail,
        },
        actor=AuditActor.user(actor),
        target_type="ai_model",
        target_id=str(row.id),
        reason=reason,
    )
    return row, result


def _public(row: AIModel) -> dict[str, Any]:
    return {
        "name": row.name,
        "kind": row.kind,
        "base_url": row.base_url,
        "model": row.model,
        "timeout_seconds": row.timeout_seconds,
        "answer_timeout_seconds": row.answer_timeout_seconds,
        "max_input_chars": row.max_input_chars,
        "outside_network": row.outside_network,
        "structured_output": row.structured_output,
        "fit_for_coding": row.fit_for_coding,
    }


async def delete_model(
    session: AsyncSession, model_id: uuid.UUID, *, actor: str, reason: str
) -> None:
    row = await _get(session, model_id)
    users = (await users_of(session)).get(row.id, [])
    if users:
        raise ModelError(
            "MODEL_IN_USE",
            f"{', '.join(users)} use {row.name}; choose another model for them first",
            {"agents": users},
        )
    await session.delete(row)
    await AuditRepository(session).append_block(
        "AI_MODEL_DELETED",
        {"model": row.name},
        actor=AuditActor.user(actor),
        target_type="ai_model",
        target_id=str(row.id),
        reason=reason,
    )


async def link_agent(
    session: AsyncSession,
    agent_key: str,
    model_id: uuid.UUID | None,
    *,
    actor: str,
    reason: str,
) -> Agent:
    """Choose the model an agent calls; None leaves it without one (its fallback decides)."""
    agent = await session.scalar(select(Agent).where(Agent.key == agent_key))
    if agent is None:
        raise ModelError("AGENT_NOT_FOUND", f"There is no agent {agent_key}")
    if agent_key not in LINKABLE_AGENTS:
        raise ModelError("AGENT_HAS_NO_MODEL", f"The {agent.name} doesn't call a model")
    model = await _get(session, model_id) if model_id else None
    if model is not None:
        await _check_link(session, agent_key, model)
    previous = await session.get(AIModel, agent.ai_model_id) if agent.ai_model_id else None
    agent.ai_model_id = model.id if model else None
    await session.flush()
    await AuditRepository(session).append_block(
        "AGENT_MODEL_CHANGED",
        {
            "agent": agent.key,
            "from": previous.name if previous else None,
            "to": model.name if model else None,
        },
        actor=AuditActor.user(actor),
        target_type="agent",
        target_id=agent.key,
        reason=reason,
    )
    return agent


# --- the agents' side ---


@dataclass
class _Resolved:
    config: ModelConfig
    key: tuple[str, int]  # (model id, revision), or ("none", 0)
    at: float
    label: str = ""  # the model's kind in the console, for the usage records


class ModelGateways:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        box: Callable[[], SecretBox],
        *,
        refresh_seconds: float = MODEL_REFRESH_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._usage_sink = sink_for(session_factory)
        self._box = box
        self._refresh = refresh_seconds
        self._clock = clock
        self._resolved: dict[str, _Resolved] = {}
        self._gateways: dict[tuple[str, str, int], LLMGateway] = {}

    async def for_agent(
        self, agent_key: str, *, responders: Responders | None = None
    ) -> LLMGateway:
        """The gateway for the model linked to the agent now. Only for the agents that run in
        Aegis: the SDLC Service's stage agents are served through `for_sdlc_agent`."""
        if agent_key in SDLC_MODEL_AGENTS:
            raise ValueError(f"{agent_key} runs in the SDLC Service: use for_sdlc_agent")
        return await self._gateway(agent_key, responders)

    async def for_sdlc_agent(self, agent_key: str) -> LLMGateway:
        """The gateway for the model linked to one of the SDLC Service's stage agents, for
        Aegis's internal endpoint that serves that service (the SDLC Service never gets a model's
        address or key, only answers)."""
        if agent_key not in SDLC_MODEL_AGENTS:
            raise ValueError(f"{agent_key} is not one of the SDLC Service's agents")
        return await self._gateway(agent_key, None)

    async def _gateway(self, agent_key: str, responders: Responders | None) -> LLMGateway:
        now = self._clock()
        resolved = self._resolved.get(agent_key)
        if resolved is None or now - resolved.at >= self._refresh:
            config, key = await self._read(agent_key)
            resolved = _Resolved(config, key, now, label=str(config.provider))
            self._resolved[agent_key] = resolved
        # A stub (tests only) answers with the agent's own responders, so it isn't shared.
        cache_key = (agent_key, *resolved.key)
        gateway = self._gateways.get(cache_key)
        if gateway is None:
            config = resolved.config
            provider = StubProvider(responders=responders) if config.provider == "stub" else None
            gateway = LLMGateway(
                config,
                provider=provider,
                agent_key=agent_key,
                usage_sink=self._usage_sink,
                provider_label=resolved.label,
            )
            self._gateways = {k: g for k, g in self._gateways.items() if k[0] != agent_key} | {
                cache_key: gateway
            }
        return gateway

    async def _read(self, agent_key: str) -> tuple[ModelConfig, tuple[str, int]]:
        async with self._session_factory() as session:
            agent = await session.scalar(select(Agent).where(Agent.key == agent_key))
            if agent is None:
                return no_model(f"There is no agent {agent_key}"), ("none", 0)
            if agent.ai_model_id is None:
                return (
                    no_model(
                        f"No AI model is linked to the {agent.name}; an Admin chooses one "
                        "in the console"
                    ),
                    ("none", 0),
                )
            row = await session.get(AIModel, agent.ai_model_id)
        if row is None:
            return no_model(f"The {agent.name}'s model was deleted"), ("none", 0)
        key = (str(row.id), row.revision)
        try:
            api_key = self._box().open(row.api_key_sealed) if row.api_key_sealed else None
        except SecretsUnavailableError as exc:
            return no_model(f"{row.name}: {exc}"), key
        return config_of(row, api_key), key


@lru_cache(maxsize=1)
def model_gateways() -> ModelGateways:
    """The process's gateways, on the models the console links to each agent."""
    return ModelGateways(async_session_factory, secret_box)
