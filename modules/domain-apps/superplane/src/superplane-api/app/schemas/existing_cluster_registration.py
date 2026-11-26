"""Inputs for binding an already existing EKS target to a workspace."""

import re
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.services.workspace_namespace import RESERVED_NAMESPACES


class ExistingClusterRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: uuid.UUID
    name: str = Field(min_length=1, max_length=255)
    product_id: str = Field(min_length=1, max_length=255)
    project_id: str | None = Field(default=None, min_length=1, max_length=255)
    placement: Literal["dedicated", "management"] = Field(
        default="dedicated", exclude=True
    )
    credential_reference_id: uuid.UUID | None = None
    aws_account_id: str | None = Field(default=None, pattern=r"^[0-9]{12}$")
    region: str | None = Field(default=None, pattern=r"^[a-z]{2}-[a-z]+-[1-9][0-9]*$")
    cluster_name: str | None = Field(default=None, min_length=1, max_length=100)
    namespace: str | None = Field(default=None, min_length=1, max_length=63)

    @model_validator(mode="after")
    def placement_inputs(self):
        target = (
            self.credential_reference_id,
            self.aws_account_id,
            self.region,
            self.cluster_name,
            self.namespace,
        )
        if self.placement == "dedicated" and any(value is None for value in target):
            raise ValueError(
                "Existing cluster registration requires complete target inputs"
            )
        if self.placement == "management" and any(
            value is not None for value in target
        ):
            raise ValueError(
                "Management placement resolves its target from installed configuration"
            )
        return self

    @field_validator("cluster_name")
    @classmethod
    def valid_cluster_name(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value):
            raise ValueError("cluster_name must be an EKS cluster name")
        return value

    @field_validator("namespace")
    @classmethod
    def valid_namespace(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if (
            not re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", value)
            or value in RESERVED_NAMESPACES
        ):
            raise ValueError("namespace must be an existing non-reserved namespace")
        return value
