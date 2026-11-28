"""One serving outcome; the agent selects native allocations inside this scope."""

import uuid
from typing import Literal
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator
from app.schemas.proxy import CreateDeploymentRequest


class CapacityModelOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_name: str = Field(min_length=1, max_length=500)
    precision: Literal["fp16", "bf16", "fp8", "awq", "int8"] = "fp16"
    serving_framework: Literal["vllm", "sglang", "strands-decider"] = "vllm"
    replicas: int = Field(ge=1)
    gpu_per_replica: int = Field(default=1, ge=1, le=8)
    tensor_parallel_size: int = Field(default=1, ge=1, le=8)
    max_model_len: int | None = Field(default=None, ge=256, le=1048576)


class CapacityPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: uuid.UUID
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{0,50}$")
    product_run_id: str = Field(min_length=1, max_length=255)
    profile_ids: list[str] = Field(min_length=1)
    desired_nodes: int = Field(ge=1)
    model_options: CapacityModelOptions
    max_cost_micros: int = Field(gt=0, le=10**15)
    deadline_utc: AwareDatetime

    @model_validator(mode="after")
    def distinct_profiles(self):
        if len(set(self.profile_ids)) != len(self.profile_ids):
            raise ValueError("profile choices must be distinct")
        if self.model_options.replicas != self.desired_nodes:
            raise ValueError("capacity serving requires one replica per desired node")
        return self


class CapacityCreateRequest(CapacityPreviewRequest):
    approval_id: uuid.UUID
    plan_revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class CapacityAllocationRequest(CreateDeploymentRequest):
    operation_id: uuid.UUID

    @model_validator(mode="before")
    @classmethod
    def derived_authority_only(cls, value):
        if isinstance(value, dict) and (
            "approval_id" in value or "plan_revision" in value
        ):
            raise ValueError(
                "child authorization is derived from the approved strategy"
            )
        return value


class WorkloadObjectReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    apiVersion: str
    kind: Literal["Deployment", "Service"]
    namespace: str
    name: str
    uid: str | None = Field(default=None, min_length=1, max_length=255)
    manifest_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class CapacityWorkloadReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_run_id: str = Field(min_length=1, max_length=255)
    workload_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    objects: list[WorkloadObjectReceipt] = Field(min_length=1)
