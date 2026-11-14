"""A selector identifies server-owned verification intent, never source authority."""

from pydantic import BaseModel, ConfigDict, Field


class ContinuumVerification(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    result_id: str = Field(min_length=1, max_length=36)
    artifact_id: str = Field(min_length=1, max_length=255)
    attempt_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
