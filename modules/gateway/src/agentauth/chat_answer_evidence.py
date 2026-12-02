"""Source coverage a chat turn reports for its answer (#8113).

The frontend already renders an ``AnswerEvidence`` footer (window, freshness, per-source
coverage, links) and already consumes an AG-UI ``CUSTOM`` event named ``answer_evidence``
(``hooks/useAgUiEvents.ts``); nothing produced it until now. The sandbox composes this
structure from the platform tools it called during the turn, sends it with the final
model invocation (so the delivery relay can attach it to the streamed assistant message)
and records it on the turn result (so the audit trail carries which sources an answer
rested on). The shape mirrors the frontend parser's bounds exactly.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

EvidenceStatus = Literal["ok", "empty", "denied", "unavailable", "partial"]
CoverageStatus = Literal["available", "empty", "denied", "unavailable", "partial"]
_INSTANT = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+(?:Z|[+-]\d{2}:\d{2})$")


class EvidenceCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: str = Field(min_length=1, max_length=100)
    status: CoverageStatus
    reason: str | None = Field(default=None, min_length=1, max_length=160)


class EvidenceSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    label: str = Field(min_length=1, max_length=100)
    url: str = Field(min_length=1, max_length=2048)

    @field_validator("url")
    @classmethod
    def safe_url(cls, value: str) -> str:
        # The footer only links https URLs or same-origin paths; anything else is dropped there,
        # so refusing it here keeps the record and the screen in agreement.
        if not (value.startswith("https://") or (value.startswith("/") and not value.startswith("//"))):
            raise ValueError("evidence source url must be https or a same-origin path")
        return value


class ProductClaim(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    text: str = Field(min_length=1, max_length=16_000)
    citation_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    source_id: str = Field(min_length=1, max_length=128)
    kind: str = Field(min_length=1, max_length=128)
    native_revision: str = Field(min_length=1, max_length=128)
    analyzed_revision: str = Field(min_length=1, max_length=128)
    evidence: list[dict[str, Any]] = Field(min_length=1, max_length=50)
    corrections: list[dict[str, Any]] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def check_references(self):
        for reference in self.evidence:
            label = reference.get("ref") or reference.get("version_id")
            if not isinstance(label, str) or not 0 < len(label) <= 2048:
                raise ValueError("Product citation needs a bounded reference")
            if "url" in reference and (not isinstance(reference["url"], str) or len(reference["url"]) > 2048):
                raise ValueError("Product citation URL exceeds bound")
        for correction in self.corrections:
            if (
                type(correction.get("revision")) is not int
                or correction["revision"] < 0
                or type(correction.get("conflicting_inference")) is not bool
                or "effective" not in correction
                or len(json.dumps(correction["effective"])) > 4096
            ):
                raise ValueError("Product correction exceeds bound")
        return self


class ProductSection(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    claims: list[ProductClaim] = Field(max_length=50)


class ProductCoverage(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    status: Literal["complete", "partial"]
    missing_sources: list[str] = Field(default_factory=list, max_length=50)
    unavailable_services: list[str] = Field(default_factory=list, max_length=50)


class ProductMixedRevision(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    source_id: str = Field(max_length=128)
    revisions: list[str] = Field(max_length=50)


class ArchitectureView(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    product_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    source_ids: list[str] = Field(default_factory=list, max_length=50)

    @field_validator("source_ids")
    @classmethod
    def bounded_sources(cls, values):
        if any(not value or len(value) > 128 for value in values):
            raise ValueError("Invalid architecture source reference")
        return values


class ProductAnswerEvidence(BaseModel):
    model_config = ConfigDict(extra="allow", strict=True)

    architecture_view: ArchitectureView | None = None
    sections: list[ProductSection] = Field(min_length=1, max_length=1)
    coverage: ProductCoverage
    mixed_revisions: list[ProductMixedRevision] = Field(default_factory=list, max_length=50)
    truncation: dict[str, Any]

    @model_validator(mode="after")
    def check_bounds(self):
        if type(self.truncation.get("truncated")) is not bool or len(json.dumps(self.model_dump(), ensure_ascii=False).encode()) > 24_000:
            raise ValueError("Product evidence exceeds the answer bound")
        return self


class AnswerEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    status: EvidenceStatus
    from_: str | None = Field(default=None, alias="from", max_length=64)
    to: str | None = Field(default=None, max_length=64)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    observed_at: str | None = Field(default=None, max_length=64)
    coverage: list[EvidenceCoverage] = Field(default_factory=list, max_length=32)
    sources: list[EvidenceSource] = Field(default_factory=list, max_length=32)
    has_more: bool = False
    product_answer: ProductAnswerEvidence | None = None

    @field_validator("from_", "to", "observed_at")
    @classmethod
    def instant(cls, value: str | None) -> str | None:
        if value is not None and not _INSTANT.match(value):
            raise ValueError("evidence instants are ISO-8601 with an offset")
        return value

    def document(self) -> dict:
        """The JSON form stored on the turn and sent to the owner's screen."""
        return self.model_dump(by_alias=True, exclude_none=True)


__all__ = ["AnswerEvidence", "EvidenceCoverage", "EvidenceSource"]
