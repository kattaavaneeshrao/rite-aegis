"""Global search results: what the console's Ctrl+K bar shows, grouped by kind."""

from typing import Literal

from pydantic import BaseModel

SearchKind = Literal[
    "incident", "pull_request", "application", "environment", "person", "component"
]


class SearchHit(BaseModel):
    kind: SearchKind
    # What the console opens: an incident id, a product key, a person's email, etc.
    id: str
    title: str
    subtitle: str = ""
    # Set where the hit belongs to an application and environment (maps, environments).
    product: str | None = None
    environment: str | None = None
    # A component on a System Map.
    component_id: str | None = None
    # The incident a pull request belongs to.
    incident_id: str | None = None
    score: int
