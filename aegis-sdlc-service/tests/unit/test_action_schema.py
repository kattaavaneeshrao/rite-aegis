"""The reply schema the agent loop sends with every model call (agents/loop.py `action_schema`).

Aegis passes it to the model as `response_format: json_schema`, which vLLM enforces while decoding, so with one
branch per tool a reply cannot leave out a required argument. Seen live on Qwen: the Coder sent `view` without `path`
five times, and the Reviewer `search` without `pattern`, while saying they would add it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

# jsonschema comes in transitively and has no stubs here; add jsonschema + types-jsonschema to the dev group (uv.lock)
from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
from pydantic import BaseModel

from aegis_sdlc.agents.coder.stage import CoderFinish, EditArgs
from aegis_sdlc.agents.coder.stage import _NoArgs as CoderNoArgs
from aegis_sdlc.agents.reviewer.models import FinishAction
from aegis_sdlc.ai.loop import action_schema
from aegis_sdlc.ai.plan_qa_schemas import PlannerFinish
from aegis_sdlc.ai.tools import FINISH, ListFilesArgs, SearchArgs, ViewArgs

READ: dict[str, type[BaseModel]] = {"list_files": ListFilesArgs, "view": ViewArgs, "search": SearchArgs}
# what each stage gives the loop (stages/*.py), `finish` included
STAGES: dict[str, dict[str, type[BaseModel]]] = {
    "planner": {**READ, FINISH: PlannerFinish},
    "coder": {**READ, "edit": EditArgs, "run_tests": CoderNoArgs, FINISH: CoderFinish},
    "reviewer": {**READ, FINISH: FinishAction},
}
# what Aegis's endpoint refuses in a schema (backend/app/sdlc/llm_service.py `_NO_REF_KEYS`, depth cap 32)
_REFUSED_KEYS = {
    "$id",
    "$anchor",
    "$dynamicRef",
    "$dynamicAnchor",
    "$recursiveRef",
    "$recursiveAnchor",
    "$schema",
}


def schema_for(tools: Mapping[str, type[BaseModel]]) -> dict[str, Any]:
    names = [name for name in tools if name != FINISH]
    return dict(action_schema(names, tool_args=tools))


def keys_and_depth(node: object, depth: int = 0) -> Iterator[tuple[str, int]]:
    if isinstance(node, dict):
        for key, value in node.items():
            yield str(key), depth
            yield from keys_and_depth(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            yield from keys_and_depth(value, depth + 1)


def test_a_call_without_a_required_argument_does_not_match() -> None:
    validator = Draft202012Validator(schema_for(STAGES["coder"]))
    assert not validator.is_valid({"thought": "t", "tool": "view", "args": {"start": 1}})
    assert validator.is_valid({"thought": "t", "tool": "view", "args": {"path": "tiny.py", "start": 1}})


def test_one_tools_arguments_do_not_pass_for_another() -> None:
    validator = Draft202012Validator(schema_for(STAGES["reviewer"]))
    assert not validator.is_valid({"thought": "t", "tool": "search", "args": {"path": "."}})
    assert validator.is_valid({"thought": "t", "tool": "search", "args": {"pattern": "def sub"}})
    assert not validator.is_valid({"thought": "t", "tool": "rm", "args": {}})


@pytest.mark.parametrize("stage", sorted(STAGES))
def test_every_stages_schema_is_strict_valid_and_accepted_by_aegis(stage: str) -> None:
    schema = schema_for(STAGES[stage])
    # strict, not the loose fallback: the fallback has `args` as any object
    assert "anyOf" in schema, f"{stage} fell back to the loose schema"
    Draft202012Validator.check_schema(schema)
    assert len(json.dumps(schema, separators=(",", ":"))) < 32_768
    found = list(keys_and_depth(schema))
    assert not {key for key, _ in found} & _REFUSED_KEYS
    assert max(depth for _, depth in found) <= 32


def test_without_argument_models_the_schema_is_the_loose_one() -> None:
    loose: dict[str, Any] = json.loads(json.dumps(action_schema(["view"])))
    assert loose["properties"]["args"] == {"type": "object"}


def test_the_reviewers_finish_must_list_the_criteria() -> None:
    # seen live: a forced finish without `criteria` turned the model's approve into four blockers every round
    validator = Draft202012Validator(schema_for(STAGES["reviewer"]))
    without = {"thought": "t", "tool": FINISH, "args": {"decision": "approve", "summary": "fine"}}
    assert not validator.is_valid(without)
    check = {"criterion": "1. sub(5, 3) is 2", "status": "VERIFIED", "evidence": "test passes"}
    assert validator.is_valid({**without, "args": {**without["args"], "criteria": [check]}})  # type: ignore[dict-item]
