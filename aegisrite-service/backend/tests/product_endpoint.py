"""A product's action endpoint for the executor tests, implementing
contracts/action-endpoint.v1.yaml. Tests only: Aegis itself only ever calls the endpoint an
Admin sets on an environment's System Map.

It implements the actions for RiteSync's error document (Phase 3 story 19, decisions G22, G23,
G34): A01 re-queue table, A02 remove leftover BIP object, A03 initial load, A04 rewind
watermark, A05 set full refresh, A06 set ORDER_BY. It checks every call as a real product must:
- the token's Ed25519 signature, against the key set the test gives it, chosen by `kid`;
- that it is a JWT with alg EdDSA and every claim the contract requires;
- that `aud` is RITESYNC, `act` matches the action, it hasn't expired and lives 60 s at most;
- that each `jti` is used once;
- that a repeated Idempotency-Key returns the same execution and runs nothing twice.

Scripted behaviour, by parameter:
- table FAIL_ME: the execution fails;
- table PRECONDITION_FAILS: no action's precondition holds, and runs are refused with 422;
- A02 with an object containing MISSING: the object isn't there;
- A04 on table DUPLICATES_BY_ROW_ID: the duplicates are by ROW_ID, which needs a person;
- A05 on table HAS_KEY: the table has a key, so A06 is the fix;
- A06 on table NO_KEY: the table has no ROW_ID or primary key, so A05 is the fix.
"""

import base64
import json
import time
import uuid
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

PRODUCT = "RITESYNC"
REQUIRED_CLAIMS = ("iss", "aud", "act", "inc", "env", "entity", "jti", "iat", "exp")
MAX_TOKEN_LIFETIME_SECONDS = 60
# Each action's parameters: required and optional names (all strings on the wire).
PARAMETERS: dict[str, tuple[set[str], set[str]]] = {
    "A01": ({"table"}, {"window", "load_type"}),
    "A02": ({"table", "object"}, set()),
    "A03": ({"table"}, set()),
    "A04": ({"table"}, {"max_rewind_hours"}),
    "A05": ({"table"}, set()),
    "A06": ({"table"}, set()),
}
ACTIONS = set(PARAMETERS)
LOAD_TYPES = {"IntialLoad", "IncrementalLoad"}  # RiteSync's own spelling of "Initial"

app = FastAPI(title="RiteSync action endpoint (tests)", version="2.0.0")

_used_jtis: set[str] = set()
_by_idempotency_key: dict[str, tuple[str, str]] = {}  # key -> (request fingerprint, execution)
_executions: dict[str, dict[str, Any]] = {}
_jwks: dict[str, Any] | None = None


def reset() -> None:
    """Forget every token, idempotency key, execution and key set (for tests)."""
    global _jwks
    _used_jtis.clear()
    _by_idempotency_key.clear()
    _executions.clear()
    _jwks = None


def use_jwks(jwks: dict[str, Any]) -> None:
    """Use this key set instead of fetching it (for tests)."""
    global _jwks
    _jwks = jwks


async def _key_set(refresh: bool = False) -> dict[str, Any]:
    """The keys the test trusts (a real product fetches Aegis's /.well-known/jwks.json, and
    again when an unknown key id turns up)."""
    return _jwks or {"keys": []}


def problem(status: int, code: str, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        media_type="application/problem+json",
        content={
            "type": f"https://aegis.rite.digital/problems/{code}",
            "title": code.replace("_", " "),
            "status": status,
            "detail": detail,
            "code": code,
        },
    )


def _b64decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _decode_segment(segment: str) -> dict[str, Any]:
    value = json.loads(_b64decode(segment))
    if not isinstance(value, dict):
        raise ValueError("segment is not a JSON object")
    return value


async def _signature_ok(header: dict[str, Any], parts: list[str]) -> bool:
    kid = header.get("kid")
    for refresh in (False, True):
        keys = [k for k in (await _key_set(refresh)).get("keys", []) if k.get("kid") == kid]
        if keys:
            break
    else:
        return False
    try:
        key = Ed25519PublicKey.from_public_bytes(_b64decode(keys[0]["x"]))
        key.verify(_b64decode(parts[2]), f"{parts[0]}.{parts[1]}".encode())
    except (InvalidSignature, ValueError, KeyError):
        return False
    return True


async def check_token(authorization: str | None, action_id: str) -> JSONResponse | dict[str, Any]:
    """Return the token's claims, or the problem response to send."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return problem(401, "invalid_token", "A bearer token is required")
    parts = authorization.split(" ", 1)[1].strip().split(".")
    if len(parts) != 3:
        return problem(401, "invalid_token", "The token is not a JWT")
    try:
        header, claims = _decode_segment(parts[0]), _decode_segment(parts[1])
    except (ValueError, json.JSONDecodeError):
        return problem(401, "invalid_token", "The token can't be decoded")
    if header.get("alg") != "EdDSA":
        return problem(401, "invalid_token", "Tokens must be signed with EdDSA (Ed25519)")
    if not await _signature_ok(header, parts):
        return problem(401, "invalid_token", "The signature doesn't verify against Aegis's keys")
    missing = [claim for claim in REQUIRED_CLAIMS if claim not in claims]
    if missing:
        return problem(401, "invalid_token", f"Missing claims: {', '.join(missing)}")
    now = time.time()
    if claims["exp"] <= now:
        return problem(401, "invalid_token", "The token has expired")
    if claims["exp"] - claims["iat"] > MAX_TOKEN_LIFETIME_SECONDS:
        return problem(401, "invalid_token", "Tokens may live 60 seconds at most")
    if claims["aud"] != PRODUCT:
        return problem(403, "wrong_audience", f"This endpoint serves {PRODUCT}")
    if claims["act"] != action_id:
        return problem(403, "wrong_audience", "The token was issued for another action")
    if claims["jti"] in _used_jtis:
        return problem(401, "token_replayed", "This token has already been used")
    _used_jtis.add(claims["jti"])
    return claims


def check_parameters(action_id: str, parameters: Any) -> str | None:
    if action_id not in ACTIONS:
        return None
    required, optional = PARAMETERS[action_id]
    if not isinstance(parameters, dict) or not isinstance(parameters.get("table"), str):
        return f"{action_id} needs a `table` string parameter"
    missing = required - set(parameters)
    if missing:
        return f"{action_id} needs {', '.join(sorted(missing))}"
    empty = [name for name in required if not str(parameters[name]).strip()]
    if empty:
        return f"`{empty[0]}` must not be empty"
    unknown = set(parameters) - required - optional
    if unknown:
        return f"Unknown parameters: {', '.join(sorted(unknown))}"
    if "load_type" in parameters and parameters["load_type"] not in LOAD_TYPES:
        return f"load_type must be one of {', '.join(sorted(LOAD_TYPES))}"
    if action_id == "A02" and not str(parameters["object"]).endswith((".xdm", ".xdo")):
        return "object must be a BI Publisher data model or report (.xdm or .xdo)"
    if "max_rewind_hours" in parameters:
        try:
            hours = int(parameters["max_rewind_hours"])
        except (TypeError, ValueError):
            return "max_rewind_hours must be a whole number"
        if not 1 <= hours <= 48:
            return "max_rewind_hours must be between 1 and 48"
    return None


def precondition(action_id: str, parameters: dict[str, Any]) -> str | None:
    """Why the action can't run now, or None when its precondition holds."""
    table = str(parameters.get("table", ""))
    if table == "PRECONDITION_FAILS":
        what = "re-queueable" if action_id == "A01" else f"in a state for {action_id}"
        return f"{table} is not {what} now"
    if action_id == "A02" and "MISSING" in str(parameters.get("object", "")):
        return f"{parameters['object']} isn't in the service account's catalog"
    if action_id == "A04" and table == "DUPLICATES_BY_ROW_ID":
        return f"{table}'s duplicates are by ROW_ID, which needs a person's decision"
    if action_id == "A05" and table == "HAS_KEY":
        return f"{table} has a ROW_ID or primary key: set ORDER_BY (A06) instead"
    if action_id == "A06" and table == "NO_KEY":
        return f"{table} has no ROW_ID or primary key: set full refresh (A05) instead"
    return None


@app.post("/aegis/actions/{action_id}")
async def run_action(
    action_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    claims = await check_token(authorization, action_id)
    if isinstance(claims, JSONResponse):
        return claims
    if action_id not in ACTIONS:
        return problem(404, "unknown_action", f"{action_id} is not in RiteSync's catalog")
    if not idempotency_key:
        return problem(400, "invalid_parameters", "Idempotency-Key header is required")
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return problem(400, "invalid_parameters", "The body is not JSON")
    error = check_parameters(action_id, body.get("parameters") if isinstance(body, dict) else None)
    if error:
        return problem(400, "invalid_parameters", error)

    fingerprint = json.dumps({"action": action_id, "body": body}, sort_keys=True)
    if idempotency_key in _by_idempotency_key:
        seen_fingerprint, execution_id = _by_idempotency_key[idempotency_key]
        if seen_fingerprint != fingerprint:
            return problem(409, "idempotency_conflict", "That key was used for another request")
        return _accepted(execution_id)

    table = body["parameters"]["table"]
    blocked = precondition(action_id, body["parameters"])
    if blocked:
        return problem(422, "precondition_failed", blocked)
    execution_id = str(uuid.uuid4())
    _by_idempotency_key[idempotency_key] = (fingerprint, execution_id)
    _executions[execution_id] = {
        "action": action_id,
        "outcome": "failed" if table == "FAIL_ME" else "succeeded",
        "polls": 0,
        "dry_run": bool(body.get("dry_run", False)),
        "table": table,
        "incident": claims["inc"],
    }
    return _accepted(execution_id)


def _accepted(execution_id: str) -> JSONResponse:
    content = {"execution_id": execution_id, "status": "running"}
    return JSONResponse(status_code=202, content=content)


@app.get("/aegis/actions/executions/{execution_id}")
async def get_execution(
    execution_id: str, authorization: str | None = Header(default=None)
) -> JSONResponse:
    execution = _executions.get(execution_id)
    if execution is None:
        return problem(404, "unknown_execution", f"No execution {execution_id}")
    claims = await check_token(authorization, execution["action"])
    if isinstance(claims, JSONResponse):
        return claims
    # Running on the first poll, finished afterwards, so callers exercise their polling.
    execution["polls"] += 1
    status = "running" if execution["polls"] == 1 else execution["outcome"]
    detail = {"table": execution["table"], "dry_run": execution["dry_run"]}
    return JSONResponse(content={"execution_id": execution_id, "status": status, "detail": detail})


@app.get("/aegis/actions/{action_id}/precondition")
async def check_precondition(
    action_id: str, request: Request, authorization: str | None = Header(default=None)
) -> JSONResponse:
    claims = await check_token(authorization, action_id)
    if isinstance(claims, JSONResponse):
        return claims
    if action_id not in ACTIONS:
        return problem(404, "unknown_action", f"{action_id} is not in RiteSync's catalog")
    parameters = dict(request.query_params)
    error = check_parameters(action_id, parameters)
    if error:
        return problem(400, "invalid_parameters", error)
    blocked = precondition(action_id, parameters)
    return JSONResponse(content={"ok": blocked is None, "reason": blocked})
