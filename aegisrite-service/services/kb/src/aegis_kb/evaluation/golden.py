"""Golden sets: questions with the documents that should answer them (JSON Lines)."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from aegis_kb.domain import IncidentContext, SearchFilters


class GoldenQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    question: str
    relevant: list[str] = Field(default_factory=list, description="external_refs of documents that answer it")
    unanswerable: bool = Field(default=False, description="nothing in the knowledge base answers this")
    incident: IncidentContext | None = None
    filters: SearchFilters = Field(default_factory=SearchFilters)

    @model_validator(mode="after")
    def _consistent(self) -> GoldenQuestion:
        if self.unanswerable and self.relevant:
            raise ValueError("an unanswerable question cannot list relevant documents")
        if not self.unanswerable and not self.relevant:
            raise ValueError("an answerable question needs at least one relevant document")
        return self


class GoldenSimilar(BaseModel):
    """An incident whose real fix should appear among the similar-incident results."""

    model_config = ConfigDict(extra="forbid")

    id: str
    rule_id: str | None = None
    log_template_id: str | None = None
    entity_id: str | None = None
    component: str | None = None
    error_text: str | None = None
    expected: list[str] = Field(min_length=1, description="external_refs of the fix records that solved it")


class GoldenSet(BaseModel):
    questions: list[GoldenQuestion] = Field(default_factory=list)
    similar: list[GoldenSimilar] = Field(default_factory=list)


def load_golden(path: Path) -> GoldenSet:
    """One JSON object per line; `"type": "similar"` marks similar-incident cases, anything else is a question."""
    out = GoldenSet()
    seen: set[str] = set()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            data = json.loads(line)
            kind = data.pop("type", "question")
            item = GoldenSimilar(**data) if kind == "similar" else GoldenQuestion(**data)
        except (json.JSONDecodeError, ValidationError, TypeError) as exc:
            raise ValueError(f"{path.name}:{n}: {exc}") from exc
        if item.id in seen:
            raise ValueError(f"{path.name}:{n}: duplicate id {item.id!r}")
        seen.add(item.id)
        if isinstance(item, GoldenSimilar):
            out.similar.append(item)
        else:
            out.questions.append(item)
    return out
