"""The model-onboarding registry — single source of truth for onboarded Claude models.

``models.json`` carries every fact that was previously hand-typed in four
places that had to agree (the gateway resolver's alias map, the persona/model
catalogue, the webhook Lambda's legacy alias table and its generated
catalogue JSON) plus duplicated verbatim into two copies of a request-shape
manifest and a TypeScript ``DEFAULT_MODELS`` list. See ``loader.py`` for the
schema and ``generate.py`` for the projections each consumer needs.

This package does not register new models on its own: ``models.json`` today
describes exactly the models already present across those files, and adding
one remains a deliberate, reviewed edit to that one file.
"""

from __future__ import annotations

from .generate import (
    adaptive_thinking_model_ids,
    catalogue_rows,
    default_models_list,
    harness_contract_revision,
    lambda_alias_entries,
    lambda_catalogue_json,
    persona_alias_entries,
    render_json,
    request_shape_manifest_json,
    resolver_alias_entries,
)
from .loader import ModelRegistry, RegistryModel, RegistryValidationError, load_registry

__all__ = [
    "ModelRegistry",
    "RegistryModel",
    "RegistryValidationError",
    "adaptive_thinking_model_ids",
    "catalogue_rows",
    "default_models_list",
    "harness_contract_revision",
    "lambda_alias_entries",
    "lambda_catalogue_json",
    "load_registry",
    "persona_alias_entries",
    "render_json",
    "request_shape_manifest_json",
    "resolver_alias_entries",
]
