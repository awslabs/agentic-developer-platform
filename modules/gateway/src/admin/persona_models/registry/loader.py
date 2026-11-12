"""Load and validate the model-onboarding registry (``models.json``).

This is the single machine-readable source of truth for every Claude model
already wired into the platform's harness-compatible model surface. It exists
to collapse a fact that was previously hand-typed in four separate places
(the gateway's alias resolver, the persona/model catalogue, the webhook
Lambda's legacy alias table, and the webhook Lambda's generated catalogue
JSON) plus duplicated verbatim into two copies of a request-shape manifest
and a TypeScript ``DEFAULT_MODELS`` list.

Onboarding a new model is still a deliberate, reviewed decision — this module
does not invent models and refuses to parse a registry with an inconsistent
shape. It only stops the SAME model identity from drifting silently once it
has already been registered in one place while a sibling file forgets about
it.

See ``generate.py`` for the pure functions that project this data into each
of the shapes the consuming files need, and
``tests/admin/persona_models/test_model_registry.py`` for the control-
reproduction tests that must pass before any of those projections are
trusted.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

ThinkingShape = Literal["adaptive", "legacy"]
LifecycleStatus = Literal["active", "retired"]
CompatibilityClass = Literal["claude-agent-sdk", "codex-sdk"]

_REGISTRY_PATH = Path(__file__).with_name("models.json")


@dataclass(frozen=True)
class RegistryModel:
    """One onboarded model, with every fact the four duplication points need."""

    canonical_model_id: str
    family: str
    version: str
    compatibility_class: CompatibilityClass
    lifecycle: LifecycleStatus
    lifecycle_version: int
    thinking_shape: ThinkingShape
    harness_contract_revision_source: str
    compact_alias: str | None
    claude_code_aliases: tuple[str, ...]
    request_shape_digest: str


@dataclass(frozen=True)
class ModelRegistry:
    """The parsed, validated registry: every model plus its two artifact orders."""

    schema_version: int
    request_shape_normalization: str
    probe_prompt_sha256: str
    catalogue_order: tuple[str, ...]
    manifest_order: tuple[str, ...]
    models_by_id: dict[str, RegistryModel]

    def models_in_catalogue_order(self) -> tuple[RegistryModel, ...]:
        """Order matching ``PLATFORM_MODEL_CATALOGUE`` and the Lambda catalogue JSON."""
        return tuple(self.models_by_id[model_id] for model_id in self.catalogue_order)

    def models_in_manifest_order(self) -> tuple[RegistryModel, ...]:
        """Order matching ``request-shape-manifest.json`` and ``DEFAULT_MODELS``."""
        return tuple(self.models_by_id[model_id] for model_id in self.manifest_order)

    @property
    def models(self) -> tuple[RegistryModel, ...]:
        return self.models_in_catalogue_order()

    def __getitem__(self, canonical_model_id: str) -> RegistryModel:
        return self.models_by_id[canonical_model_id]


class RegistryValidationError(ValueError):
    """The committed ``models.json`` does not have the shape this loader requires."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise RegistryValidationError(message)


def _parse_model(canonical_model_id: str, raw: object) -> RegistryModel:
    _require(isinstance(raw, dict), f"{canonical_model_id}: entry must be an object")
    assert isinstance(raw, dict)  # narrows for the type checker after _require
    aliases = raw.get("aliases")
    _require(isinstance(aliases, dict), f"{canonical_model_id}: aliases must be an object")
    assert isinstance(aliases, dict)
    compact = aliases.get("compact")
    _require(compact is None or isinstance(compact, str), f"{canonical_model_id}: aliases.compact must be a string or null")
    claude_code = aliases.get("claude_code")
    _require(
        isinstance(claude_code, list) and all(isinstance(item, str) for item in claude_code),
        f"{canonical_model_id}: aliases.claude_code must be a list of strings",
    )
    thinking_shape = raw.get("thinking_shape")
    _require(thinking_shape in ("adaptive", "legacy"), f"{canonical_model_id}: thinking_shape must be 'adaptive' or 'legacy'")
    lifecycle = raw.get("lifecycle")
    _require(lifecycle in ("active", "retired"), f"{canonical_model_id}: lifecycle must be 'active' or 'retired'")
    compatibility_class = raw.get("compatibility_class")
    _require(compatibility_class in ("claude-agent-sdk", "codex-sdk"), f"{canonical_model_id}: unknown compatibility_class {compatibility_class!r}")
    digest = raw.get("request_shape_digest")
    _require(
        isinstance(digest, str) and len(digest) == 64 and all(c in "0123456789abcdef" for c in digest),
        f"{canonical_model_id}: request_shape_digest must be a 64-character lowercase hex sha256",
    )
    for field in ("family", "version", "harness_contract_revision_source"):
        _require(isinstance(raw.get(field), str) and raw[field], f"{canonical_model_id}: {field} must be a non-empty string")
    lifecycle_version = raw.get("lifecycle_version", 1)
    _require(isinstance(lifecycle_version, int) and lifecycle_version >= 1, f"{canonical_model_id}: lifecycle_version must be a positive integer")

    return RegistryModel(
        canonical_model_id=canonical_model_id,
        family=raw["family"],
        version=raw["version"],
        compatibility_class=compatibility_class,
        lifecycle=lifecycle,
        lifecycle_version=lifecycle_version,
        thinking_shape=thinking_shape,
        harness_contract_revision_source=raw["harness_contract_revision_source"],
        compact_alias=compact,
        claude_code_aliases=tuple(claude_code),
        request_shape_digest=digest,
    )


def _parse_registry(raw: dict) -> ModelRegistry:
    _require(raw.get("schema_version") == 1, "models.json: unsupported schema_version")
    models_raw = raw.get("models")
    _require(isinstance(models_raw, dict) and bool(models_raw), "models.json: 'models' must be a non-empty object")
    assert isinstance(models_raw, dict)
    models_by_id = {model_id: _parse_model(model_id, entry) for model_id, entry in models_raw.items()}

    for order_key in ("catalogue_order", "manifest_order"):
        order = raw.get(order_key)
        _require(isinstance(order, list) and all(isinstance(item, str) for item in order), f"models.json: {order_key} must be a list of strings")
        assert isinstance(order, list)
        _require(
            set(order) == set(models_by_id),
            f"models.json: {order_key} must contain exactly the models declared in 'models' (no omissions, no extras)",
        )
        _require(len(order) == len(set(order)), f"models.json: {order_key} must not repeat a model id")

    # Every compact/claude_code alias must be unique across the whole registry —
    # two models silently sharing an alias is exactly the kind of drift this
    # registry exists to make structurally impossible.
    seen_aliases: dict[str, str] = {}
    for model in models_by_id.values():
        for alias in ([model.compact_alias] if model.compact_alias else []) + list(model.claude_code_aliases):
            _require(
                alias not in seen_aliases,
                f"models.json: alias {alias!r} is claimed by both {seen_aliases.get(alias)!r} and {model.canonical_model_id!r}",
            )
            seen_aliases[alias] = model.canonical_model_id

    for field in ("request_shape_normalization", "probe_prompt_sha256"):
        _require(isinstance(raw.get(field), str) and raw[field], f"models.json: {field} must be a non-empty string")

    return ModelRegistry(
        schema_version=raw["schema_version"],
        request_shape_normalization=raw["request_shape_normalization"],
        probe_prompt_sha256=raw["probe_prompt_sha256"],
        catalogue_order=tuple(raw["catalogue_order"]),
        manifest_order=tuple(raw["manifest_order"]),
        models_by_id=models_by_id,
    )


@lru_cache(maxsize=1)
def load_registry() -> ModelRegistry:
    """Parse and validate ``models.json``. Cached — the file is immutable at runtime."""
    raw = json.loads(_REGISTRY_PATH.read_text(encoding="utf-8"))
    return _parse_registry(raw)
