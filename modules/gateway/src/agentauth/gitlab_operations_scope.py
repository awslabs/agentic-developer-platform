"""Deployment-owned, expiring GitLab CI recovery scope; never parsed from issue text."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class GitlabOperationsScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    issue: int = Field(gt=0, strict=True)
    ref: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9][A-Za-z0-9/_.-]*$")
    base_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    paths: tuple[str, ...] = Field(min_length=1, max_length=32)
    retry_job_ids: tuple[int, ...] = Field(default=(), max_length=16)
    acceptance_jobs: tuple[str, ...] = Field(min_length=1, max_length=16)
    allow_merge: bool = False
    expires_at: datetime

    @field_validator("paths")
    @classmethod
    def paths_are_exact_files(cls, value):
        for path in value:
            if len(path) > 240 or path.startswith("/") or "\\" in path or any(p in {"", ".", "..", ".git"} for p in path.split("/")):
                raise ValueError("Exact repository file paths required")
        return value

    @field_validator("expires_at")
    @classmethod
    def timezone_required(cls, value):
        if value.tzinfo is None:
            raise ValueError("Scope expiry requires a timezone")
        return value
