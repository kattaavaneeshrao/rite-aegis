"""Which model an agent calls (decisions G13, G17; story M-05).

An Admin sets up models in the console and links each agent that calls one to a model
(app.ai.models). The LLM gateway is built from a `ModelConfig`; nothing about models is read from
.env, except how the gateway treats outages (LLM_BREAKER_*), which is Aegis's own behaviour.
"""

from dataclasses import dataclass, field
from typing import Literal

# none: the agent has no usable model (none linked, or its kind unknown); every call answers
# Unavailable at once, and the agent's fallback decides. stub: canned answers, tests only.
ModelProvider = Literal["stub", "openai", "azure", "anthropic", "none"]


@dataclass(frozen=True, slots=True)
class ModelConfig:
    provider: ModelProvider
    # Empty for the stub.
    base_url: str
    model: str
    # The API key, opened from the database in memory; None if the endpoint needs none.
    api_key: str | None = field(repr=False, compare=False)
    timeout_seconds: int
    # The cap for a call that writes a whole answer (a solution draft, an explanation, a chat
    # reply), which a model takes longer over than one classification or loop step (E2E-07).
    answer_timeout_seconds: int
    # The most text one call may send (story 09).
    max_input_chars: int
    # Outages in a row before the model is taken as down, and for how long (story 14).
    breaker_failures: int
    breaker_seconds: int
    # How the server is asked for JSON (open-source servers differ): json_schema, json_object,
    # or prompt (the instructions alone). Every answer is checked against the schema anyway.
    structured_output: str = "json_schema"
    # The model's name in the console, and, for provider "none", why there is no model.
    name: str = ""
    unavailable: str = ""
