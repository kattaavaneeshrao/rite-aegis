"""One model call for one of the SDLC service's agents (contracts/sdlc-service.v1.yaml).

The call goes through the same LLM gateway as Aegis's own agents, so what the gateway does is
shared and not repeated here: every part is redacted, data parts are quoted and screened for
instruction-like lines, the answer is checked against the schema (one repair attempt), the circuit
breaker takes a model that keeps failing out of use, and each call is one telemetry span with no
prompt or answer in it. This service adds what is specific to the SDLC service:

- only the four agents of the contract, each with the model an Admin linked to it;
- a paused agent (everywhere, or in the product and environment of the incident) is refused;
- each agent has a calls-per-minute limit;
- the schema is checked before the gateway sees it, because the gateway treats a bad one as the
  caller's bug and raises;
- every call leaves one agent run (digests, token counts, latency, outcome), including refusals;
  the prompt and the answer are kept nowhere.
"""

import json
import logging
import time
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import unquote

from aegis_redaction import Redactor
from fastapi import status
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import Completion, LLMGateway, Message, Unavailable
from app.ai.usage import incident_usage
from app.core.errors import HTTP_422, AppError
from app.sdlc.auth import HTTP_413, StoreUnavailableError, VerifiedRequest, store_unavailable
from app.sdlc.jws import body_hash
from app.sdlc.limits import AgentRateLimiter, RateLimitedError
from app.sdlc.repository import IncidentScope, SdlcRepository
from app.sdlc.schemas import LLM_AGENTS, LlmCompleteData, LlmCompleteRequest, LlmUsage
from app.services.agent_runs import RunStep, record_agent_run

logger = logging.getLogger(__name__)

MAX_SCHEMA_BYTES = 32_768
# Checking a schema and an answer against it recurses once per level; far below Python's limit.
MAX_SCHEMA_DEPTH = 32
# Keywords that apply their subschemas to the same place in the answer: a `$ref` cycle through
# only these never moves into the answer, so validating it never ends.
_IN_PLACE_LISTS = ("allOf", "anyOf", "oneOf")
_IN_PLACE_ONE = ("not", "if", "then", "else")
# A call with no schema asks for text: the answer is wrapped in an object the gateway can check.
TEXT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"content": {"type": "string"}},
    "required": ["content"],
    "additionalProperties": False,
}
# The gateway's reason for not answering -> HTTP status and the contract's error code.
UNAVAILABLE_ERRORS: dict[str, tuple[int, str]] = {
    "no_model": (status.HTTP_503_SERVICE_UNAVAILABLE, "no_model"),
    "model_down": (status.HTTP_503_SERVICE_UNAVAILABLE, "model_down"),
    "timeout": (status.HTTP_504_GATEWAY_TIMEOUT, "model_timeout"),
    "no_time": (status.HTTP_504_GATEWAY_TIMEOUT, "no_time"),
    "unreachable": (status.HTTP_502_BAD_GATEWAY, "model_error"),
    "error_status": (status.HTTP_502_BAD_GATEWAY, "model_error"),
    "bad_response": (status.HTTP_502_BAD_GATEWAY, "model_error"),
    "invalid_output": (status.HTTP_502_BAD_GATEWAY, "invalid_output"),
    "input_too_large": (HTTP_413, "input_too_large"),
}
DETAIL_CHARS = 300
_NO_REF_KEYS = (
    "$id",
    "$anchor",
    "$dynamicRef",
    "$dynamicAnchor",
    "$recursiveRef",
    "$recursiveAnchor",
)

_redactor = Redactor()


class RetryAfterError(AppError):
    """An `AppError` that tells the caller when to try again (the router sends `Retry-After`)."""

    def __init__(self, *, retry_after: int, status_code: int, code: str, message: str) -> None:
        super().__init__(status_code=status_code, code=code, message=message)
        self.retry_after = retry_after


class GatewayResolver(Protocol):
    """Gives the gateway for the model linked to an agent (`app.ai.models.ModelGateways`)."""

    async def for_sdlc_agent(self, agent_key: str) -> LLMGateway: ...


def _invalid(code: str, message: str, errors: list[dict[str, str]]) -> AppError:
    return AppError(status_code=HTTP_422, code=code, message=message, details={"errors": errors})


def parse_request(body: bytes) -> LlmCompleteRequest:
    """The request, or a 422 `invalid_request` that names the places that are wrong and never
    their values (a prompt is not echoed back)."""
    try:
        return LlmCompleteRequest.model_validate_json(body)
    except ValidationError as exc:
        errors = [
            {"where": ".".join(str(part) for part in e["loc"]), "problem": e["type"]}
            for e in exc.errors(include_input=False, include_url=False)
        ]
        raise _invalid(
            "invalid_request", "The request does not match the contract", errors
        ) from exc


def _resolve(document: Any, pointer: str) -> bool:
    node = document
    for raw in pointer.split("/")[1:]:
        key = unquote(raw).replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdecimal() and int(key) < len(node):
            node = node[int(key)]
        else:
            return False
    return True


def _bad_references(node: Any, root: Any, path: str = "") -> list[str]:
    """Where the schema points outside itself, or at nothing. A `$ref` may only be `#` or a
    pointer (`#/$defs/x`) that exists, so no address is ever fetched while checking an answer."""
    found: list[str] = []
    if isinstance(node, dict):
        for key in _NO_REF_KEYS:
            if key in node:
                found.append(f"{path}/{key}")
        ref = node.get("$ref")
        if isinstance(ref, str) and not (
            ref == "#" or (ref.startswith("#/") and _resolve(root, ref[1:]))
        ):
            found.append(f"{path}/$ref")
        for key, value in node.items():
            found += _bad_references(value, root, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += _bad_references(value, root, f"{path}/{index}")
    return found


def _too_deep(schema: Any) -> bool:
    """Whether the schema nests deeper than `MAX_SCHEMA_DEPTH` (checked without recursion)."""
    stack: list[tuple[Any, int]] = [(schema, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_SCHEMA_DEPTH:
            return True
        if isinstance(node, dict):
            stack.extend((value, depth + 1) for value in node.values())
        elif isinstance(node, list):
            stack.extend((value, depth + 1) for value in node)
    return False


def _lookup(root: Any, pointer: str) -> Any:
    """The node at a JSON pointer inside the schema, or None."""
    node = root
    for raw in pointer.split("/")[1:]:
        key = unquote(raw).replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif isinstance(node, list) and key.isdecimal() and int(key) < len(node):
            node = node[int(key)]
        else:
            return None
    return node


def _in_place_edges(pointer: str, node: dict[str, Any]) -> list[str]:
    """The subschemas applied to the same place in the answer as `node`."""
    edges: list[str] = []
    ref = node.get("$ref")
    if ref == "#":
        edges.append("")
    elif isinstance(ref, str) and ref.startswith("#/"):
        edges.append(ref[1:])
    for key in _IN_PLACE_LISTS:
        if isinstance(node.get(key), list):
            edges += [f"{pointer}/{key}/{index}" for index in range(len(node[key]))]
    for key in _IN_PLACE_ONE:
        if isinstance(node.get(key), dict):
            edges.append(f"{pointer}/{key}")
    if isinstance(node.get("dependentSchemas"), dict):
        edges += [f"{pointer}/dependentSchemas/{name}" for name in node["dependentSchemas"]]
    return edges


def _has_in_place_cycle(root: dict[str, Any]) -> bool:
    """Whether some `$ref` leads back to itself without moving into the answer (for example
    `{"$defs": {"a": {"$ref": "#/$defs/a"}}, "$ref": "#/$defs/a"}`): validating any answer
    against such a schema recurses forever. Recursion through `items` or `properties` is fine."""
    pointers: list[str] = []
    walk: list[tuple[Any, str]] = [(root, "")]
    while walk:
        node, pointer = walk.pop()
        if isinstance(node, dict):
            pointers.append(pointer)
            walk.extend((value, f"{pointer}/{key}") for key, value in node.items())
        elif isinstance(node, list):
            walk.extend((value, f"{pointer}/{index}") for index, value in enumerate(node))
    done: set[str] = set()
    for start in pointers:
        if start in done:
            continue
        # iterative depth-first search; a pointer met again while still on the path is a cycle
        on_path: set[str] = {start}
        stack: list[tuple[str, list[str]]] = [(start, _in_place_edges(start, _lookup(root, start)))]
        while stack:
            pointer, edges = stack[-1]
            if not edges:
                stack.pop()
                on_path.discard(pointer)
                done.add(pointer)
                continue
            target = edges.pop()
            if target in on_path:
                return True
            node = _lookup(root, target)
            if target in done or not isinstance(node, dict):
                continue
            on_path.add(target)
            stack.append((target, _in_place_edges(target, node)))
    return False


def check_output_schema(schema: dict[str, Any]) -> None:
    """Refuse a schema that is too large or too deep, is not a JSON Schema, points outside
    itself, or loops back on itself in place (an answer could never be checked against it).

    Raises:
        AppError: 422 `invalid_schema`.
    """
    if len(json.dumps(schema, separators=(",", ":"))) > MAX_SCHEMA_BYTES:
        raise _invalid("invalid_schema", f"The schema is over {MAX_SCHEMA_BYTES} bytes", [])
    if _too_deep(schema):
        raise _invalid(
            "invalid_schema", f"The schema nests deeper than {MAX_SCHEMA_DEPTH} levels", []
        )
    if _has_in_place_cycle(schema):
        raise _invalid(
            "invalid_schema",
            "A reference in the schema loops back to itself without describing the answer",
            [{"where": "$ref", "problem": "reference"}],
        )
    try:
        Draft202012Validator.check_schema(schema)
    except RecursionError as exc:
        # a shape the checks above did not foresee: refuse it rather than answer with a 500
        raise _invalid("invalid_schema", "The schema could not be checked", []) from exc
    except SchemaError as exc:
        where = "/".join(str(part) for part in exc.absolute_path) or "the top level"
        raise _invalid(
            "invalid_schema",
            "The schema is not a valid JSON Schema",
            [{"where": where, "problem": "schema"}],
        ) from exc
    bad = _bad_references(schema, schema)
    if bad:
        raise _invalid(
            "invalid_schema",
            "References in the schema may only point inside it",
            [{"where": place, "problem": "reference"} for place in bad[:10]],
        )


class SdlcLlmService:
    """The model call, from the verified request to the answer.

    Args:
        session: A database session; the read it makes is ended before the model is called.
        gateways: Where the gateway of an agent's linked model comes from.
        limiter: The calls-per-minute limit.
    """

    def __init__(
        self, *, session: AsyncSession, gateways: GatewayResolver, limiter: AgentRateLimiter
    ) -> None:
        self._session = session
        self._repo = SdlcRepository(session)
        self._gateways = gateways
        self._limiter = limiter

    async def complete(self, agent: str, call: VerifiedRequest) -> LlmCompleteData:
        """Make the call and record it.

        Raises:
            AppError: With the contract's code: 404 `unknown_agent` or `incident_not_found`, 409
                `agent_paused`, 413, 422, 429 `rate_limited`, 502, 503 or 504.
        """
        if agent not in LLM_AGENTS:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="unknown_agent",
                message=f"There is no such agent; one of {', '.join(LLM_AGENTS)}",
            )
        request = parse_request(call.body)
        if request.json_schema is not None:
            check_output_schema(request.json_schema)
        if not await self._repo.agent_registered(agent):
            # nothing can be audited without a registry row, so no model is asked
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="no_model",
                message=f"{agent} is not registered",
            )
        started = datetime.now(UTC)
        scope = await self._scope(request)
        paused = await self._repo.agent_paused(agent, scope)
        # nothing below holds a connection while the model is thought about
        await self._session.rollback()
        record = _Record(self._session, agent, call, scope, started)
        if paused:
            await record.refuse("agent_paused")
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="agent_paused",
                message=f"{agent} is paused",
            )
        await self._take(agent, record)
        return await self._ask(agent, request, record)

    async def _scope(self, request: LlmCompleteRequest) -> IncidentScope | None:
        if request.incident_id is None:
            return None
        scope = await self._repo.incident_scope(request.incident_id)
        if scope is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="incident_not_found",
                message="There is no such incident",
            )
        return scope

    async def _take(self, agent: str, record: "_Record") -> None:
        try:
            await self._limiter.take(agent)
        except RateLimitedError as exc:
            await record.refuse("rate_limited")
            raise RetryAfterError(
                retry_after=exc.retry_after,
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                code="rate_limited",
                message=f"{agent} has used its calls for this minute",
            ) from exc
        except StoreUnavailableError as exc:
            logger.warning("SDLC rate limit store unavailable: %s", exc)
            raise store_unavailable() from exc

    async def _ask(
        self, agent: str, request: LlmCompleteRequest, record: "_Record"
    ) -> LlmCompleteData:
        # the SDLC agents' models are served only through this endpoint, so the resolver keeps them
        # apart from in-process agents: `for_agent` refuses them by design
        gateway = await self._gateways.for_sdlc_agent(agent)
        messages = [Message(part.role, part.content, part.label) for part in request.messages]
        scope = record.scope
        with incident_usage(scope.id if scope else None, scope.product if scope else None):
            result = await gateway.complete_structured(
                f"{agent}.complete",
                messages,
                request.json_schema or TEXT_SCHEMA,
                request.timeout_seconds,
                max_output_tokens=request.max_tokens,
            )
        if isinstance(result, Unavailable):
            await record.refuse(result.reason)
            raise _unavailable(result, gateway)
        usage = LlmUsage(
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            attempts=result.attempts,
        )
        run_id = await record.finish("repaired" if result.attempts > 1 else "ok", result, usage)
        if run_id is None:
            # no registry row for the agent: the call cannot be audited, so it is not answered
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="no_model",
                message=f"{agent} is not registered",
            )
        text = request.json_schema is None
        return LlmCompleteData(
            content=result.value["content"] if text else None,
            structured=None if text else result.value,
            model_alias=gateway.config.name or result.model,
            latency_ms=result.latency_ms,
            usage=usage,
            flagged_lines=len(result.flagged),
            run_id=run_id,
        )


def _unavailable(result: Unavailable, gateway: LLMGateway) -> AppError:
    status_code, code = UNAVAILABLE_ERRORS.get(
        result.reason, (status.HTTP_502_BAD_GATEWAY, "model_error")
    )
    message = f"The model did not answer: {result.reason}"
    # the detail can quote the model's own words, so it is redacted like everything else
    details = {
        "reason": result.reason,
        "detail": _redactor.redact_text(result.detail)[:DETAIL_CHARS],
    }
    if code == "model_down":
        return RetryAfterError(
            retry_after=max(gateway.config.breaker_seconds, 1),
            status_code=status_code,
            code=code,
            message=message,
        )
    return AppError(status_code=status_code, code=code, message=message, details=details)


class _Record:
    """The agent run one call leaves: what was asked (a digest of the body), what came of it."""

    def __init__(
        self,
        session: AsyncSession,
        agent: str,
        call: VerifiedRequest,
        scope: IncidentScope | None,
        started: datetime,
    ) -> None:
        self._session = session
        self._agent = agent
        self._call = call
        self.scope = scope
        self._started = started
        self._clock = time.monotonic()

    async def refuse(self, outcome: str) -> None:
        """Record a call that got no answer."""
        await self._write(outcome, ok=False, output={"outcome": outcome})

    async def finish(self, outcome: str, result: Completion, usage: LlmUsage) -> str | None:
        """Record an answered call; its run id, or None if the agent has no registry row."""
        output = {
            "outcome": outcome,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "attempts": usage.attempts,
            "flagged_lines": len(result.flagged),
        }
        run_id = await self._write(outcome, ok=True, output=output)
        return str(run_id) if run_id is not None else None

    async def _write(self, outcome: str, *, ok: bool, output: dict[str, Any]) -> Any:
        latency_ms = int((time.monotonic() - self._clock) * 1000)
        scope = self.scope
        run_id = await record_agent_run(
            self._session,
            self._agent,
            capability="llm_complete",
            product=scope.product if scope else "-",
            environment=scope.environment if scope else "-",
            workflow_id=f"sdlc-llm:{self._call.claims.jti}",
            trigger="sdlc_service",
            completed=ok,
            outcome=outcome,
            started_at=self._started,
            incident_id=scope.id if scope else None,
            steps=[
                RunStep(
                    "model_call",
                    latency_ms,
                    input={"body_sha256": body_hash(self._call.body)},
                    output=output,
                )
            ],
        )
        await self._session.commit()
        return run_id
