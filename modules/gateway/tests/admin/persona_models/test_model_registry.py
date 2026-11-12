"""Control-reproduction tests for the model-onboarding registry.

Safety property this file exists to enforce: before any of the registry's
projections are trusted, they must reproduce the CURRENTLY COMMITTED
artifacts exactly -- byte-for-byte for the JSON manifests, and semantically
(as Python dicts/sets/tuples) for the hand-maintained Python maps and the
TypeScript ``DEFAULT_MODELS`` list. If a projection does not reproduce its
artifact exactly, that is this test failing, not a reason to edit the
artifact to match the generator.

Two of the four "must agree" places (the webhook Lambda's legacy alias table
and ``model_resolver.py``'s wider resolver map) are deliberately NOT rewired
to import from the registry at runtime -- the Lambda's legacy table exists
specifically so a malformed or regenerated catalogue file cannot change what
already executes (see ``model_validate.py``'s module docstring), and the
resolver map carries many non-registry aliases (Claude 3/3.5/4 generations,
Titan, Llama, Mistral, Kimi) that stay hand-maintained. This file is the
thing that would catch either one silently drifting from the registry.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from src.admin.persona_models import catalogue
from src.admin.persona_models.registry import (
    RegistryValidationError,
    adaptive_thinking_model_ids,
    default_models_list,
    lambda_alias_entries,
    lambda_catalogue_json,
    load_registry,
    persona_alias_entries,
    render_json,
    request_shape_manifest_json,
    resolver_alias_entries,
)
from src.admin.persona_models.registry.loader import _parse_registry
from src.proxy.model_resolver import DEFAULT_MODEL_ALIASES
from src.proxy.service import ADAPTIVE_THINKING_MODEL_IDS

# modules/gateway/tests/admin/persona_models/test_model_registry.py -> repo root
REPO_ROOT = Path(__file__).resolve().parents[5]
GATEWAY_ROOT = Path(__file__).resolve().parents[3]


# ---------------------------------------------------------------------------
# Registry schema validation
# ---------------------------------------------------------------------------


class TestRegistryLoads:
    def test_registry_loads_without_error(self):
        registry = load_registry()
        assert len(registry.models_by_id) > 0

    def test_catalogue_and_manifest_orders_are_permutations_of_the_same_models(self):
        registry = load_registry()
        assert set(registry.catalogue_order) == set(registry.models_by_id)
        assert set(registry.manifest_order) == set(registry.models_by_id)

    def test_every_alias_is_claimed_by_exactly_one_model(self):
        registry = load_registry()
        seen: dict[str, str] = {}
        for model in registry.models:
            aliases = ([model.compact_alias] if model.compact_alias else []) + list(model.claude_code_aliases)
            for alias in aliases:
                assert alias not in seen, f"{alias} claimed by both {seen.get(alias)} and {model.canonical_model_id}"
                seen[alias] = model.canonical_model_id

    @pytest.mark.parametrize("schema_version", [1, 2])
    def test_malformed_registry_is_refused_not_silently_accepted(self, schema_version):
        broken = {
            "schema_version": schema_version,
            "models": {},
            "catalogue_order": [],
            "manifest_order": [],
            "request_shape_normalization": "x",
            "probe_prompt_sha256": "x",
        }
        with pytest.raises(RegistryValidationError):
            _parse_registry(broken)

    def test_duplicate_alias_across_two_models_is_refused(self):
        broken = {
            "schema_version": 1,
            "request_shape_normalization": "x",
            "probe_prompt_sha256": "x",
            "catalogue_order": ["a", "b"],
            "manifest_order": ["a", "b"],
            "models": {
                "a": {
                    "family": "Opus",
                    "version": "1",
                    "compatibility_class": "claude-agent-sdk",
                    "lifecycle": "active",
                    "lifecycle_version": 1,
                    "thinking_shape": "legacy",
                    "harness_contract_revision_source": "compatibility_class",
                    "aliases": {"compact": "dupe", "claude_code": []},
                    "request_shape_digest": "0" * 64,
                },
                "b": {
                    "family": "Opus",
                    "version": "2",
                    "compatibility_class": "claude-agent-sdk",
                    "lifecycle": "active",
                    "lifecycle_version": 1,
                    "thinking_shape": "legacy",
                    "harness_contract_revision_source": "compatibility_class",
                    "aliases": {"compact": "dupe", "claude_code": []},
                    "request_shape_digest": "1" * 64,
                },
            },
        }
        with pytest.raises(RegistryValidationError, match="dupe"):
            _parse_registry(broken)


# ---------------------------------------------------------------------------
# Control reproduction: catalogue.py (persona catalogue + alias map)
# ---------------------------------------------------------------------------


class TestCatalogueControlReproduction:
    def test_platform_catalogue_claude_rows_match_the_registry_exactly(self):
        registry = load_registry()
        claude_ids = {m.canonical_model_id for m in registry.models}
        actual = [row for row in catalogue.PLATFORM_MODEL_CATALOGUE if row.canonical_model_id in claude_ids]
        assert [row.canonical_model_id for row in actual] == list(registry.catalogue_order)
        for row, model in zip(actual, registry.models_in_catalogue_order(), strict=True):
            assert row.model_family == model.family
            assert row.canonical_version == model.version
            assert row.compatibility_class == model.compatibility_class
            assert row.lifecycle == model.lifecycle
            assert row.lifecycle_version == model.lifecycle_version

    def test_persona_model_aliases_claude_subset_matches_the_registry_exactly(self):
        registry = load_registry()
        claude_ids = {m.canonical_model_id for m in registry.models}
        actual = {alias: target for alias, target in catalogue.PERSONA_MODEL_ALIASES.items() if target in claude_ids}
        assert actual == persona_alias_entries(registry)


# ---------------------------------------------------------------------------
# Control reproduction: model_resolver.py (gateway-wide alias map)
# ---------------------------------------------------------------------------


class TestResolverControlReproduction:
    def test_every_registry_alias_is_present_in_the_resolver_with_the_same_target(self):
        """DEFAULT_MODEL_ALIASES is a SUPERSET: it also carries non-registry
        aliases (Claude 3/3.5/4 generations, Titan, Llama, Mistral, Kimi) that
        this Phase 1 registry does not cover."""
        generated = resolver_alias_entries()
        mismatches = {
            alias: (target, DEFAULT_MODEL_ALIASES.get(alias)) for alias, target in generated.items() if DEFAULT_MODEL_ALIASES.get(alias) != target
        }
        assert mismatches == {}

    def test_resolver_has_no_extra_registry_shaped_alias_the_registry_does_not_know_about(self):
        """Every alias the resolver has for a registry-covered canonical id is
        exactly the set the registry declares -- catches an alias added to one
        file and forgotten in the registry (or vice versa)."""
        registry = load_registry()
        registry_ids = set(registry.models_by_id)
        generated = resolver_alias_entries(registry)
        resolver_aliases_for_registry_models = {alias: target for alias, target in DEFAULT_MODEL_ALIASES.items() if target in registry_ids}
        assert resolver_aliases_for_registry_models == generated


# ---------------------------------------------------------------------------
# Control reproduction: webhook Lambda's legacy alias table
# ---------------------------------------------------------------------------

_LAMBDA_MODEL_VALIDATE_PATH = REPO_ROOT / "modules/agent-factory/webhook-ingress/lambda/common/model_validate.py"
_LAMBDA_CATALOGUE_JSON_PATH = REPO_ROOT / "modules/agent-factory/webhook-ingress/lambda/common/persona_model_catalogue.json"


def _load_standalone_module(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestLambdaControlReproduction:
    def test_legacy_alias_table_matches_the_registry_exactly_today(self):
        """LEGACY_MODEL_ALIASES is deliberately NOT generated from the registry
        at runtime (model_validate.py's own docstring: the legacy/report_only
        path "must not depend on the generated catalogue at all"). This test is
        the thing that catches the two silently drifting instead."""
        module = _load_standalone_module(_LAMBDA_MODEL_VALIDATE_PATH)
        assert module.LEGACY_MODEL_ALIASES == lambda_alias_entries()

    def test_generated_catalogue_json_is_byte_identical_to_the_registry_projection(self):
        generated = render_json(lambda_catalogue_json())
        committed = _LAMBDA_CATALOGUE_JSON_PATH.read_text(encoding="utf-8")
        assert generated == committed


# ---------------------------------------------------------------------------
# Control reproduction: the two request-shape manifest copies
# ---------------------------------------------------------------------------

_GATEWAY_MANIFEST_PATH = GATEWAY_ROOT / "src/admin/persona_models/request-shape-manifest.json"
_AGENT_MANIFEST_PATH = REPO_ROOT / "modules/agent-factory/agent/src/invocability-probe/request-shape-manifest.json"
_GENERATE_MANIFEST_TS_PATH = REPO_ROOT / "modules/agent-factory/agent/src/invocability-probe/generate-manifest.ts"


class TestManifestControlReproduction:
    def test_gateway_manifest_copy_is_byte_identical_to_the_registry_projection(self):
        generated = render_json(request_shape_manifest_json())
        assert generated == _GATEWAY_MANIFEST_PATH.read_text(encoding="utf-8")

    def test_agent_runtime_manifest_copy_is_byte_identical_to_the_registry_projection(self):
        generated = render_json(request_shape_manifest_json())
        assert generated == _AGENT_MANIFEST_PATH.read_text(encoding="utf-8")

    def test_default_models_ts_matches_the_registry_manifest_order_exactly(self):
        """Order matters here: DEFAULT_MODELS positionally determines which
        digest a (re)generation run writes under which key, so a model in the
        wrong position silently mismatches the next drift check even though
        both lists contain the same members."""
        ts_source = _GENERATE_MANIFEST_TS_PATH.read_text(encoding="utf-8")
        match = re.search(r"const DEFAULT_MODELS = \[(.*?)\];", ts_source, re.S)
        assert match is not None, "DEFAULT_MODELS array not found in generate-manifest.ts"
        ts_models = re.findall(r"'([^']+)'", match.group(1))
        assert ts_models == default_models_list()


# ---------------------------------------------------------------------------
# Derived invariants spanning all four paths
# ---------------------------------------------------------------------------


class TestCrossPathInvariants:
    def test_every_catalogued_claude_model_has_a_manifest_digest(self):
        registry = load_registry()
        manifest = request_shape_manifest_json(registry)["models"]
        for model in registry.models:
            assert model.canonical_model_id in manifest

    def test_every_manifest_model_is_in_the_catalogue(self):
        registry = load_registry()
        manifest = request_shape_manifest_json(registry)["models"]
        catalogue_ids = {m.canonical_model_id for m in registry.models}
        assert set(manifest) == catalogue_ids

    def test_every_compact_alias_resolves_identically_everywhere_it_is_defined(self):
        """Resolver, persona catalogue and Lambda legacy table must agree on
        every alias they share. Model count is derived from the registry, not
        a literal, so onboarding a model changes this test's covered set
        without anyone editing a count."""
        registry = load_registry()
        resolver = resolver_alias_entries(registry)
        persona = persona_alias_entries(registry)
        lam = lambda_alias_entries(registry)
        compact_aliases = [m.compact_alias for m in registry.models if m.compact_alias]
        assert len(compact_aliases) == sum(1 for m in registry.models if m.compact_alias)
        for alias in compact_aliases:
            assert resolver[alias] == persona[alias] == lam[alias] == DEFAULT_MODEL_ALIASES[alias] == catalogue.PERSONA_MODEL_ALIASES[alias]

    def test_adaptive_thinking_ids_are_a_subset_of_the_catalogue_and_match_service_module(self):
        registry = load_registry()
        catalogue_ids = {m.canonical_model_id for m in registry.models}
        derived = adaptive_thinking_model_ids(registry)
        assert derived <= catalogue_ids
        assert derived == ADAPTIVE_THINKING_MODEL_IDS

    def test_lambda_catalogue_json_canonical_ids_match_lambda_alias_targets(self):
        registry = load_registry()
        generated = lambda_catalogue_json(registry)
        assert set(generated["aliases"].values()) <= set(generated["canonical_model_ids"])
