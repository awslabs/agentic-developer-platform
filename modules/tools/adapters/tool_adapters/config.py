"""Read bounded deployment-owned configuration without core/secret dependencies."""

import json
from pathlib import Path
from typing import Literal

from adp_tools.adapter_contracts import AdapterRelease, WireModel


class AdapterConfiguration(WireModel):
    schema_version: Literal["1.0"]
    mode: Literal["foundation"]
    release: AdapterRelease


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
