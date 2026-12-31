"""A rule's detection block, as the knowledge-base fault catalog defines it (decision G5).

The contract is `schemas/knowledge/catalog_item.schema.json`, generated from aegis-kb's model;
this is the backend's reading of the same block, used by the pack sync (to validate it) and the
pre-filter (to run it). A test checks the committed catalog against both.
"""

import re
from functools import cached_property
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

LEVELS = ("debug", "info", "warn", "error", "fatal")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DetectionMatch(_Strict):
    """What a line must show to count. Every condition given must hold."""

    labels: dict[str, str | list[str]] = Field(default_factory=dict)
    level: list[str] = Field(default_factory=list)
    component: list[str] = Field(default_factory=list)
    message_regex: str | None = None

    @field_validator("level")
    @classmethod
    def _known_levels(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(LEVELS))
        if unknown:
            raise ValueError(f"unknown levels {unknown}; use {', '.join(LEVELS)}")
        return value

    @field_validator("message_regex")
    @classmethod
    def _compiles(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                re.compile(value)
            except re.error as error:
                raise ValueError(f"message_regex does not compile: {error}") from error
        return value

    @model_validator(mode="after")
    def _has_a_condition(self) -> Self:
        if not (self.labels or self.level or self.component or self.message_regex):
            raise ValueError("a detection match needs at least one condition")
        return self

    @cached_property
    def pattern(self) -> re.Pattern[str] | None:
        return re.compile(self.message_regex) if self.message_regex else None

    @cached_property
    def label_values(self) -> dict[str, frozenset[str]]:
        return {
            name: frozenset(value if isinstance(value, list) else [value])
            for name, value in self.labels.items()
        }


class DetectionThreshold(_Strict):
    count: int = Field(ge=1)
    within_seconds: int = Field(ge=1)


class RuleDetection(_Strict):
    enabled: bool = True
    grouping_window_seconds: int = Field(ge=60)
    match: DetectionMatch
    # entity_id, a label or attribute name, or a named regex group.
    entity: str = Field(min_length=1)
    threshold: DetectionThreshold = DetectionThreshold(count=1, within_seconds=60)
    partial_after: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _partial_below_threshold(self) -> Self:
        if self.partial_after is not None and self.partial_after >= self.threshold.count:
            raise ValueError("partial_after must be below the threshold's count")
        return self
