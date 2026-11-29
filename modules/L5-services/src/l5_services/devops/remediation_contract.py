"""Runtime validation for the public incident-remediation configuration."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from l5_services.run_input import RecordRef

Name = Annotated[str, Field(min_length=1, max_length=128)]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class RepositoryCommit(RecordRef):
    record_type: Literal["repository_commit"]
    record_revision: Annotated[str, Field(pattern=r"^[a-f0-9]{40}$", max_length=40)]


class RemediationRecovery(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    resource_ref: RecordRef
    alarm_arn: Annotated[str, Field(min_length=1, max_length=2048)]
    pipeline_jobs: Annotated[list[Name], Field(min_length=2, max_length=10)]
    github_workflow: Annotated[str, Field(max_length=128, pattern=r"^[A-Za-z0-9_.-]+\.ya?ml$")] | None = None
    protected_files: Annotated[dict[str, Hash], Field(min_length=1, max_length=32)]

    @field_validator("pipeline_jobs")
    @classmethod
    def unique_jobs(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("distinct deployment and recovery jobs required")
        return value

    @field_validator("protected_files")
    @classmethod
    def repository_paths(cls, value):
        if any(len(path) > 512 or not re.fullmatch(
            r"(?!/)(?!.*(?:^|/)\.{1,2}(?:/|$))[A-Za-z0-9_.\-/]+", path
        ) for path in value):
            raise ValueError("protected files must be relative repository paths")
        return value

    @model_validator(mode="after")
    def optional_workflow_is_not_null(self):
        if "github_workflow" in self.model_fields_set and self.github_workflow is None:
            raise ValueError("omit an unused GitHub workflow")
        return self


class RemediationSettings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    enabled: bool
    repository_alias: Annotated[str, Field(max_length=64, pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
    source_ref: RepositoryCommit
    delivery_mode: Literal["pull_request", "auto_merge"]
    recovery: RemediationRecovery | None = None

    @model_validator(mode="after")
    def recovery_for_automatic_merge(self):
        if "recovery" in self.model_fields_set and self.recovery is None:
            raise ValueError("omit an unused recovery contract")
        if self.enabled and self.delivery_mode == "auto_merge" and self.recovery is None:
            raise ValueError("automatic merge requires deployment and recovery verification")
        return self
