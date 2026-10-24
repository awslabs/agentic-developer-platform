"""Read bounded deployment-owned configuration without core/secret dependencies."""

import json
from pathlib import Path
from typing import Literal

from adp_tools.adapter_contracts import AdapterRelease, WireModel
from pydantic import Field, model_validator


class ObservationConfiguration(WireModel):
    core_authorize_url: str = Field(
        pattern=r"^https://[a-zA-Z0-9.-]+(?::[0-9]{1,5})?/internal/v1/tool-adapters/authorize$"
    )
    core_role_arn: str = Field(pattern=r"^arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9/+=,.@_-]+$")
    assertion_key_arn: str = Field(pattern=r"^arn:aws:kms:[a-z0-9-]+:[0-9]{12}:key/[0-9a-f-]+$")
    edge_provenance_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    identity_workload: str = Field(pattern=r"^[A-Za-z0-9_-]+-atlassian-mcp-oauth-user$")
    identity_provider: str = Field(pattern=r"^[A-Za-z0-9_-]+-atlassian-mcp-user$")
    config_revision: str = Field(pattern=r"^[0-9a-f]{64}$")
    subject_schema_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    sites_schema_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class AdapterConfiguration(WireModel):
    schema_version: Literal["1.0"]
    mode: Literal["foundation", "observation"]
    release: AdapterRelease
    observation: ObservationConfiguration | None = None

    @model_validator(mode="after")
    def observation_requires_protected_configuration(self):
        if (self.mode == "observation") != (self.observation is not None):
            raise ValueError("Observation mode requires complete protected configuration")
        return self


class ConfigurationError(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ConfigurationError("Duplicate configuration field")
        result[key] = value
    return result


def load_configuration(path: str | None) -> AdapterConfiguration | None:
    if path is None:
        return None
    try:
        with Path(path).open("rb") as stream:
            content = stream.read(65537)
        if len(content) > 65536:
            raise ConfigurationError("Configuration exceeds bound")
        return AdapterConfiguration.model_validate(json.loads(content, object_pairs_hook=_unique_object))
    except (OSError, ValueError, TypeError):
        raise ConfigurationError("tool_adapter_configuration_invalid") from None
