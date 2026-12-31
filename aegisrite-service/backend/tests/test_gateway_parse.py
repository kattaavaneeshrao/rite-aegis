"""What the gateway takes as a model's JSON: the reply itself, a fenced block anywhere in it,
or the first JSON object in the words around it."""

import pytest
from jsonschema import Draft202012Validator

from app.ai.gateway import LLMGateway

SCHEMA = Draft202012Validator(
    {
        "type": "object",
        "properties": {"cause": {"type": "string"}},
        "required": ["cause"],
        "additionalProperties": False,
    }
)


@pytest.mark.parametrize(
    "reply",
    [
        '{"cause": "x"}',
        '```json\n{"cause": "x"}\n```',
        '```\n{"cause": "x"}\n```',
        'Certainly! Here is the JSON:\n```json\n{"cause": "x"}\n```\nLet me know if you need more.',
        'Certainly! Here is the JSON: {"cause": "x"} Hope that helps.',
        'Sure {not json} then {"cause": "x"}',
    ],
)
def test_json_is_found_in_the_reply_however_it_is_wrapped(reply: str) -> None:
    value, error = LLMGateway._parse(reply, SCHEMA)
    assert (value, error) == ({"cause": "x"}, None)


@pytest.mark.parametrize("reply", ["I cannot help with that.", "{broken", '{"cause": 3}', ""])
def test_a_reply_with_no_valid_json_is_still_rejected(reply: str) -> None:
    value, error = LLMGateway._parse(reply, SCHEMA)
    assert value is None and error is not None
