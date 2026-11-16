"""Pure projections of the model registry into each consumer's shape.

Every function here is a pure read of :func:`load_registry` — none of them
touch the filesystem (beyond the registry's own cached load) or mutate
anything. That is deliberate: this module is meant to be imported both by
production code that wants a derived value (e.g. the adaptive-thinking model
set) and by tests that want to assert a hand-maintained artifact still
matches it, without either caller risking a side effect.

``render_json`` is the one place that turns a projection into the exact text
layout the committed JSON files use, so a control-reproduction test can
compare byte-for-byte rather than by parsed-dict equality.
"""

from __future__ import annotations

import json

from src.admin.persona_models._personas import COMPATIBILITY_CLASS_HARNESS_CONTRACT_REVISION

from .loader import ModelRegistry, RegistryModel, load_registry

# Static, non-model-specific facts the webhook Lambda's generated catalogue
# carries. These describe the *shape* of the Claude-agent-sdk compatibility
# class, not any one model, so they live here rather than per-entry in the
# registry.
LAMBDA_ALLOWED_PATTERNS: tuple[str, ...] = (
    "anthropic.claude-*",
    "us.anthropic.claude-*",
    "eu.anthropic.claude-*",
    "global.anthropic.claude-*",
)


def harness_contract_revision(compatibility_class: str) -> str:
    """The server-owned harness revision for a compatibility class.

    Every registry entry's ``harness_contract_revision_source`` is
    ``"compatibility_class"`` today, i.e. none pin an override — so the
    revision is always read from this shared table, generated from exact
    runtime package.json pins (see ``_personas.py``).
    """
    return COMPATIBILITY_CLASS_HARNESS_CONTRACT_REVISION[compatibility_class]


def resolver_alias_entries(registry: ModelRegistry | None = None) -> dict[str, str]:
    """Every alias (compact + Claude Code spelling) the gateway resolver owns.

    This is a STRICT SUBSET of ``model_resolver.DEFAULT_MODEL_ALIASES``: that
    file also carries aliases for models outside this registry (Claude 3/3.5/4
    generations, Titan, Llama, Mistral, Kimi) which stay hand-maintained
    because they are not part of the harness-onboarding duplication this
    registry targets.
    """
    registry = registry or load_registry()
    out: dict[str, str] = {}
    for model in registry.models_in_catalogue_order():
        if model.compact_alias:
            out[model.compact_alias] = model.canonical_model_id
        for spelling in model.claude_code_aliases:
            out[spelling] = model.canonical_model_id
    return out


def persona_alias_entries(registry: ModelRegistry | None = None) -> dict[str, str]:
    """Compact aliases only — the persona-selection baseline's alias map.

    Unlike :func:`resolver_alias_entries`, the persona catalogue never carries
    the Claude Code spellings (those are a gateway-resolver-only
    accommodation), so this is compact aliases exclusively.
    """
    registry = registry or load_registry()
    return {model.compact_alias: model.canonical_model_id for model in registry.models_in_catalogue_order() if model.compact_alias}


# The webhook Lambda's legacy alias table is, today, identical in content to
# the persona catalogue's compact alias map. It is kept as a SEPARATE name
# rather than a re-export because the two are allowed to diverge in principle
# (model_validate.py's own docstring: the legacy path "must not depend on the
# generated catalogue at all"); a control-reproduction test, not a shared
# runtime import, is what proves they still agree.
lambda_alias_entries = persona_alias_entries


def catalogue_rows(registry: ModelRegistry | None = None) -> tuple[dict, ...]:
    """Rows for ``PLATFORM_MODEL_CATALOGUE``, in catalogue order.

    Each dict has exactly the keyword arguments ``CatalogueModel`` accepts
    (minus the GPT-6/codex-sdk rows, which this registry does not cover).
    """
    registry = registry or load_registry()
    return tuple(
        {
            "canonical_model_id": model.canonical_model_id,
            "model_family": model.family,
            "canonical_version": model.version,
            "compatibility_class": model.compatibility_class,
            "harness_contract_revision": harness_contract_revision(model.compatibility_class),
            "lifecycle": model.lifecycle,
            "lifecycle_version": model.lifecycle_version,
        }
        for model in registry.models_in_catalogue_order()
    )


def lambda_catalogue_json(registry: ModelRegistry | None = None) -> dict:
    """The exact object ``persona_model_catalogue.json`` must serialize."""
    registry = registry or load_registry()
    return {
        "schema_version": 1,
        "compatibility_class": "claude-agent-sdk",
        "harness_contract_revision": harness_contract_revision("claude-agent-sdk"),
        "allowed_patterns": list(LAMBDA_ALLOWED_PATTERNS),
        "aliases": lambda_alias_entries(registry),
        "canonical_model_ids": [model.canonical_model_id for model in registry.models_in_catalogue_order()],
    }


def request_shape_manifest_json(registry: ModelRegistry | None = None) -> dict:
    """The exact object both ``request-shape-manifest.json`` copies must serialize.

    Key order in ``models`` follows ``manifest_order`` — the one place the
    registry stores an order independent of the catalogue's, because that is
    the order ``generate-manifest.ts``'s ``DEFAULT_MODELS`` historically used
    and a byte-for-byte drift check depends on it staying put.
    """
    registry = registry or load_registry()
    return {
        "schema_version": 2,
        "request_shape_normalization": registry.request_shape_normalization,
        "compatibility_class": "claude-agent-sdk",
        "harness_contract_revision": harness_contract_revision("claude-agent-sdk"),
        "probe_prompt_sha256": registry.probe_prompt_sha256,
        "models": {model.canonical_model_id: model.request_shape_digest for model in registry.models_in_manifest_order()},
    }


def default_models_list(registry: ModelRegistry | None = None) -> list[str]:
    """The ``DEFAULT_MODELS`` array ``generate-manifest.ts`` must declare, in order."""
    registry = registry or load_registry()
    return [model.canonical_model_id for model in registry.models_in_manifest_order()]


def adaptive_thinking_model_ids(registry: ModelRegistry | None = None) -> frozenset[str]:
    """Canonical IDs using the newer ``thinking.type == "adaptive"`` request shape.

    See ``src/proxy/service.py``'s ``ADAPTIVE_THINKING_MODEL_IDS`` for why this
    classification exists and what consumes it; this is the derivation, not a
    second hand-maintained copy.
    """
    registry = registry or load_registry()
    return frozenset(model.canonical_model_id for model in registry.models if model.thinking_shape == "adaptive")


def render_json(data: dict) -> str:
    """The exact text layout the committed manifest/catalogue JSON files use."""
    return json.dumps(data, indent=2) + "\n"


__all__ = [
    "LAMBDA_ALLOWED_PATTERNS",
    "RegistryModel",
    "adaptive_thinking_model_ids",
    "catalogue_rows",
    "default_models_list",
    "harness_contract_revision",
    "lambda_alias_entries",
    "lambda_catalogue_json",
    "persona_alias_entries",
    "render_json",
    "request_shape_manifest_json",
    "resolver_alias_entries",
]
