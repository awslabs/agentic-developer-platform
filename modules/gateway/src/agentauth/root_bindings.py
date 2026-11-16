"""Deployment-owned root registration, also readable by isolated reconcilers.

No gateway authentication imports: the home reconciler must not hold gateway
signing credentials merely to preserve an explicitly registered project bot.
"""

import json
import os
import time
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
    managed: bool = False
    personas: frozenset[str]
    operations: GitlabOperationsScope | None = None

    @model_validator(mode="after")
    def chat_only_supervisor(self):
        if self.chat_supervisor_role is not None and (self.source != "chat" or self.chat_supervisor_role == self.producer_role):
            raise ValueError("supervisor must be a separate chat identity")
        if self.operations is not None and self.source != "gitlab":
            raise ValueError("GitLab operations scope requires a GitLab registration")
        return self


_parameter_cache: tuple[str, float, str] | None = None


def _registered_document():
    global _parameter_cache
    name = os.environ.get("ADP_MODEL_ROOT_BINDINGS_PARAMETER")
    if not name:
        return os.environ.get("ADP_MODEL_ROOT_BINDINGS", "[]")
    if _parameter_cache and _parameter_cache[0] == name and time.monotonic() < _parameter_cache[1]:
        return _parameter_cache[2]
    import boto3
    from botocore.config import Config

    try:
        value = boto3.client("ssm", config=Config(connect_timeout=3, read_timeout=5, retries={"max_attempts": 1})).get_parameter(Name=name)[
            "Parameter"
        ]["Value"]
        if not isinstance(value, str) or len(value) > 65536:
            raise ValueError()
    except Exception:
        raise HTTPException(503, "model root registration unavailable") from None
    _parameter_cache = name, time.monotonic() + 30, value
    return value


def root_bindings(document: str | None = None) -> list[RootBinding]:
    try:
        raw = document if document is not None else _registered_document()
        if len(raw) > 65536:
            raise ValueError()
        value = json.loads(raw)
        if not isinstance(value, list):
            raise ValueError()
        parsed = [RootBinding.model_validate(row) for row in value]
        if document is None and os.getenv("ADP_GITLAB_AUTOMATION_TABLE"):
            from src.gitlab.automation_registry import registered_roots

            try:
                parsed = registered_roots(parsed)
            except Exception:
                raise HTTPException(503, "GitLab automation registration unavailable") from None
        return parsed
    except (ValueError, TypeError):
        raise HTTPException(503, "model root registration unavailable") from None
