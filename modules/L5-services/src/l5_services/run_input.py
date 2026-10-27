"""Strict public RunInput validation shared by manual and event admission."""

from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

Identifier = Annotated[str, Field(min_length=1, max_length=255)]
Revision = Annotated[str, Field(min_length=1, max_length=512)]


class RecordRef(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    tenant_id: Identifier
    project_id: Identifier
    source_connection_id: Identifier
    record_type: Identifier
    record_id: Identifier
    record_revision: Revision

    @field_validator("record_revision")
    @classmethod
    def immutable_revision(cls, value):
        if value in {"latest", "null", "HEAD"}:
            raise ValueError("immutable revision required")
        return value


class RunInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    service_id: Literal["security"] = "security"
    configuration_revision: Annotated[int, Field(ge=1)]
    binding_id: Identifier
    capability: Literal["threat_model", "code_review"]
    sources: Annotated[list[RecordRef], Field(min_length=1, max_length=100)]
    pr_base: Revision | None = None
    pr_head: Revision | None = None
    parent_task_ref: RecordRef | None = None

    @field_validator("pr_base", "pr_head", "parent_task_ref", mode="before")
    @classmethod
    def non_null_reference(cls, value):
        if value is None or isinstance(value, str) and value in {"latest", "null", "HEAD"}:
            raise ValueError("immutable reference required")
        return value

    @model_validator(mode="after")
    def source_types(self):
        expected = "document" if self.capability == "threat_model" else "repository_commit"
        if any(source.record_type != expected for source in self.sources):
            raise ValueError("source type does not match capability")
        if (self.pr_base is None) != (self.pr_head is None):
            raise ValueError("both PR revisions are required")
        if self.capability == "threat_model" and self.pr_base is not None:
            raise ValueError("PR revisions require code_review")
        return self


class NoEffectProof(BaseModel):
    """Worker-owned definitive classification with immutable readback evidence."""

    model_config = ConfigDict(strict=True, extra="forbid")

    classification: Literal["definitive_no_effect"]
    evidence_ref: RecordRef


class InvestigationOptions(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    kind: Literal["investigation"]
    resource_refs: Annotated[list[RecordRef], Field(min_length=1, max_length=100)]
    telemetry_refs: Annotated[list[RecordRef], Field(max_length=100)]
    question: Annotated[str, Field(min_length=1, max_length=4000)]


class DevOpsInvestigationInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    service_id: Literal["devops"]
    configuration_revision: Annotated[int, Field(ge=1)]
    binding_id: Identifier
    capability: Literal["investigation"]
    devops_input: InvestigationOptions

    @model_validator(mode="after")
    def scoped_sources(self):
        references = self.devops_input.resource_refs + self.devops_input.telemetry_refs
        if any((reference.tenant_id, reference.project_id) != (
            references[0].tenant_id, references[0].project_id,
        ) for reference in references):
            raise ValueError("investigation references must share scope")
        return self


def validate_run_input(value):
    try:
        if not isinstance(value, dict):
            raise ValueError("run input must be an object")
        (DevOpsInvestigationInput if value.get("service_id") == "devops" else RunInput).model_validate(value)
    except (ValidationError, ValueError):
        raise HTTPException(422, detail={"code": "validation_error"}) from None
