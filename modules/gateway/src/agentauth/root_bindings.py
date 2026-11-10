"""Deployment-owned root registration, also readable by isolated reconcilers.

No gateway authentication imports: the home reconciler must not hold gateway
signing credentials merely to preserve an explicitly registered project bot.
"""

import json
import os
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.agentauth.gitlab_operations_scope import GitlabOperationsScope


class RootBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    source: Literal["chat", "gitlab"]
    producer_role: str = Field(pattern=r"^arn:aws(?:-us-gov|-cn)?:iam::[0-9]{12}:role/[A-Za-z0-9/+=,.@_-]+$")
    chat_supervisor_role: str | None = Field(default=None, pattern=r"^arn:aws(?:-us-gov|-cn)?:iam::[0-9]{12}:role/[A-Za-z0-9/+=,.@_-]+$")
    tenant_id: str = Field(min_length=1, max_length=255)
    # GitLab registration is instance AND immutable project qualified. Neither
    # project path nor username is an identity. Chat has no external project.
    instance: str = ""
    project_id: int = Field(default=0, ge=0)
    repo: str = ""
    product_id: str = ""
    adp_project_id: str = ""
    credential_secret_arn: str = ""
    agent_user_id: int = Field(default=0, ge=0)
    personas: frozenset[str]
    operations: GitlabOperationsScope | None = None

    @model_validator(mode="after")
    def chat_only_supervisor(self):
        if self.chat_supervisor_role is not None and (self.source != "chat" or self.chat_supervisor_role == self.producer_role):
            raise ValueError("supervisor must be a separate chat identity")
        if self.operations is not None and self.source != "gitlab":
            raise ValueError("GitLab operations scope requires a GitLab registration")
        return self


def root_bindings(document: str | None = None) -> list[RootBinding]:
    try:
        raw = document if document is not None else os.environ.get("ADP_MODEL_ROOT_BINDINGS", "[]")
        if len(raw) > 65536:
            raise ValueError()
        value = json.loads(raw)
        if not isinstance(value, list):
            raise ValueError()
        return [RootBinding.model_validate(row) for row in value]
    except (ValueError, TypeError):
        raise HTTPException(503, "model root registration unavailable") from None
