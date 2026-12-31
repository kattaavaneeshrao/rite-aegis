"""Model usage of an incident and of the apps (the Usage card, the AI models page)."""

from pydantic import BaseModel


class AgentUsageRead(BaseModel):
    agent_key: str
    agent_name: str
    calls: int
    # Null when no call of the agent reported tokens (a server that does not say).
    input_tokens: int | None
    output_tokens: int | None
    total_ms: int
    # The models the agent's calls went to (provider and model id), most used first.
    models: list[str]
    # Null: the model registry has no prices yet, so only tokens are shown.
    estimated_cost_usd: float | None = None


class IncidentUsageRead(BaseModel):
    incident_id: str
    calls: int
    input_tokens: int | None
    output_tokens: int | None
    total_ms: int
    estimated_cost_usd: float | None = None
    agents: list[AgentUsageRead]


class AppUsageRead(BaseModel):
    product: str
    calls: int
    input_tokens: int | None
    output_tokens: int | None


class MonthlyUsageRead(BaseModel):
    month: str  # YYYY-MM, UTC
    apps: list[AppUsageRead]
