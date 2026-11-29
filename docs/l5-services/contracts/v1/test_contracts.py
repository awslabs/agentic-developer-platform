"""Independent examples for contract review and asynchronous monitoring.

These exercise schemas and transport examples, not deployed handlers/providers.
Semantic authorization, retention and stale-write enforcement remain host tests.
"""

import copy
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator, FormatChecker

from catalog import MCP_UNAVAILABLE, OPERATIONS, artifacts, compact_mcp_definitions, compact_mcp_schema, pack_mcp_schema
from schema_equivalence import expanded_mcp_schema

ROOT = Path(__file__).resolve().parent
RECORD = {
    "tenant_id": "example-team", "project_id": "project-example",
    "source_connection_id": "connection-example", "record_type": "repository_commit",
    "record_id": "repository-example", "record_revision": "a" * 40,
}
DOCUMENT = {**RECORD, "record_type": "document", "record_id": "architecture-example", "record_revision": "doc-version-1"}
JOB = {**RECORD, "record_type": "code_review_job", "record_id": "job-example", "record_revision": "job-version-1"}
SCOPE = {
    "tenant_id": "example-team", "product_id": "product-example", "project_id": "project-example",
    "relationship_revision": "relationship-1", "owner_id": "owner-example", "visibility": "only_me",
}
TRIGGER = {
    "trigger_id": "nightly-code", "kind": "schedule", "enabled": True,
    "binding_id": "binding-code", "capability": "code_review",
    "source_refs": [RECORD], "schedule": "rate(1 day)", "debounce_seconds": 0,
}
SETTINGS = {
    "profile_ref": {**RECORD, "record_type": "product_profile", "record_revision": "profile-1"},
    "source_refs": [RECORD, DOCUMENT], "capabilities": ["code_review", "threat_model"],
    "enabled": True, "visibility": "only_me", "exclusions": [], "overrides": [],
    "purpose": "Example security assessment", "classification": "internal",
    "triggers": [TRIGGER, {**TRIGGER, "trigger_id": "nightly-model", "binding_id": "binding-model",
                           "capability": "threat_model", "source_refs": [DOCUMENT]}],
}
CONFIGURATION = {
    "configuration_id": "configuration-example", "revision": 7, "scope": SCOPE,
    "state": "ready", "settings": SETTINGS, "inherited_fields": [], "gaps": [],
    "handoff_state": "linked", "hash": "1" * 64,
}
ARTIFACT = {"artifact_id": "artifact-example", "version": "version-1", "sha256": "2" * 64,
            "media_type": "application/json", "bytes": 128}


def setup_intent(request):
    return {
        "operation_id": "operation-example", "scope": SCOPE,
        "configuration_id": "configuration-example", "request": request,
        "authorization": {"actor_id": "owner-example", "delegation_id": "delegation-example",
                          "delegation_revision": 3, "authorized_at": "2026-01-01T00:00:00Z"},
        "intent_hash": "3" * 64,
    }


class ReviewContractChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.schema = json.loads((ROOT / "schemas.json").read_text())
        cls.tools = {tool["x-http-operation"]: tool for tool in json.loads((ROOT / "mcp-tools.json").read_text())}

    def test_patterned_strings_preserve_the_nonempty_boundary(self):
        from catalog import patterned_text

        retained = []

        def record(pattern, maximum):
            schema = patterned_text(pattern, maximum)
            retained.append(schema)
            return schema

        with patch("catalog.patterned_text", side_effect=record):
            artifacts()
        self.assertGreater(len(retained), 10)
        for schema in retained:
            with self.subTest(pattern=schema["pattern"], maximum=schema["maxLength"]):
                # minLength: 1 could reject only the empty string beyond these
                # retained rules. Prove every shipped pattern rejects it itself.
                validator = Draft202012Validator(schema)
                self.assertFalse(validator.is_valid(""))
                for wrong_type in (None, False, 0, [], {}):
                    self.assertFalse(validator.is_valid(wrong_type))
                self.assertFalse(validator.is_valid("x" * (schema["maxLength"] + 1)))

    def valid(self, name, value, expected=True):
        schema = {**self.schema, "$ref": "#/$defs/" + name}
        errors = list(Draft202012Validator(schema, format_checker=FormatChecker()).iter_errors(value))
        self.assertEqual(not errors, expected, [error.message for error in errors])

    def tool_valid(self, operation, direction, value, expected=True):
        validator = Draft202012Validator(self.tools[operation][direction + "Schema"], format_checker=FormatChecker())
        errors = list(validator.iter_errors(value))
        self.assertEqual(not errors, expected, [error.message for error in errors])

    def test_shared_schema_comparison_keeps_non_equivalent_object_constraints_distinct(self):
        canonical = {"type": "object", "properties": {"left": {"type": "integer"}, "right": {"type": "string"}},
                     "required": ["left", "right"], "additionalProperties": False}
        packed = {key: value for key, value in canonical.items() if key != "required"} | {"minProperties": 2}
        self.assertEqual(expanded_mcp_schema(canonical)[0], expanded_mcp_schema(packed)[0])
        for altered in ({**packed, "minProperties": 1}, {**packed, "minProperties": 3},
                        {**packed, "additionalProperties": True},
                        {**packed, "patternProperties": {"^extra": {"type": "integer"}}},
                        {**packed, "properties": {**packed["properties"], "right": {"type": "integer"}}}):
            self.assertNotEqual(expanded_mcp_schema(canonical)[0], expanded_mcp_schema(altered)[0])
        for value, expected in [({"left": 1, "right": "ok"}, True), ({"left": 1}, False),
                                ({"right": "ok"}, False), ({"left": 1, "extra": "ok"}, False),
                                ({"left": 1, "right": "ok", "extra": 1}, False),
                                ({"left": True, "right": "ok"}, False), ([], False)]:
            self.assertEqual(Draft202012Validator(canonical).is_valid(value), expected)
            self.assertEqual(Draft202012Validator(packed).is_valid(value), expected)

    def test_mcp_compaction_preserves_enum_and_const_acceptance(self):
        cases = [
            ({"type": "string", "enum": ["ready", "blocked"], "minLength": 6},
             ["blocked"], ["ready", "other", 0, 1, True, False, None, [], {}]),
            ({"type": "string", "enum": ["ready", 1, True]},
             ["ready"], [1, True, False, "1", None]),
            ({"type": "boolean", "const": False}, [False], [0, True, "false"]),
            ({"type": "integer", "const": 0}, [0, 0.0], [False, True, "0"]),
            ({"enum": [True, 0]}, [True, 0], [False, 1, "true"]),
        ]
        for schema, accepted, rejected in cases:
            with self.subTest(schema=schema):
                before = json.dumps(schema, sort_keys=True)
                compact = json.loads(json.dumps(compact_mcp_schema(schema)))
                Draft202012Validator.check_schema(compact)
                for value in accepted + rejected:
                    self.assertEqual(Draft202012Validator(schema).is_valid(value),
                                     Draft202012Validator(compact).is_valid(value))
                for value in accepted:
                    self.assertTrue(Draft202012Validator(compact).is_valid(value), value)
                for value in rejected:
                    self.assertFalse(Draft202012Validator(compact).is_valid(value), value)
                self.assertEqual(json.dumps(schema, sort_keys=True), before)
                if schema.get("type") == "string" and all(isinstance(item, str) for item in schema["enum"]):
                    self.assertNotIn("type", compact)
                else:
                    self.assertEqual(json.dumps(compact, sort_keys=True), before)

    def test_mcp_compaction_preserves_instances_and_keyword_property_names(self):
        literal = {"type": "string", "enum": ["literal"], "nested": {"const": False, "default": 0}}
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {"enum": {"type": "string", "enum": ["allowed"]},
                                 "const": {"const": literal}}, "required": ["enum", "const"],
                  "default": literal, "examples": [literal], "x-metadata": literal}
        compact = json.loads(json.dumps(compact_mcp_schema(schema)))
        self.assertNotIn("type", compact["properties"]["enum"])
        for name in ("default", "examples", "x-metadata"):
            self.assertEqual(json.dumps(compact[name], sort_keys=True), json.dumps(schema[name], sort_keys=True))
        self.assertEqual(json.dumps(compact["properties"]["const"], sort_keys=True),
                         json.dumps(schema["properties"]["const"], sort_keys=True))
        validator = Draft202012Validator(compact)
        self.assertTrue(validator.is_valid({"enum": "allowed", "const": literal}))
        for value in ({"enum": True, "const": literal}, {"enum": "other", "const": literal},
                      {"enum": "allowed", "const": {**literal, "nested": {"const": 0, "default": False}}}):
            self.assertFalse(validator.is_valid(value))

    def test_mcp_compaction_preserves_canonical_contracts_and_all_other_schema_content(self):
        with patch("catalog.pack_mcp_schema", side_effect=lambda value: value):
            compact = artifacts()
            with patch("catalog.compact_mcp_schema", side_effect=lambda value: value):
                original = artifacts()
        for filename in original:
            if filename != "mcp-tools.json":
                self.assertEqual(compact[filename], original[filename], filename)

        # Compare serialized catalogues recursively: every differing node must
        # be exactly one redundant string type, with every enum value retained.
        removed = []
        def compare(before, after):
            if isinstance(before, dict):
                missing = before.keys() - after.keys()
                self.assertFalse(after.keys() - before.keys())
                if missing:
                    self.assertEqual(missing, {"type"})
                    self.assertEqual(before["type"], "string")
                    self.assertTrue(before["enum"])
                    self.assertTrue(all(isinstance(item, str) for item in before["enum"]))
                    removed.append(before)
                for key in after:
                    compare(before[key], after[key])
            elif isinstance(before, list):
                self.assertEqual(len(before), len(after))
                for old, new in zip(before, after):
                    compare(old, new)
            else:
                self.assertEqual(type(before), type(after))
                self.assertEqual(before, after)
        compare(json.loads(original["mcp-tools.json"]), json.loads(compact["mcp-tools.json"]))
        self.assertTrue(removed)

    def test_mcp_definition_aliases_preserve_public_roots_literals_and_acceptance(self):
        literal = {"$ref": "#/$defs/InternalLongName", "$defs": {"InternalLongName": {"const": False}}}
        schema = {"$ref": "#/$defs/PublicRoot", "$defs": {
            "PublicRoot": {"type": "object", "additionalProperties": False,
                           "properties": {"InternalLongName": {"$ref": "#/$defs/InternalLongName"},
                                          "literal": {"const": literal}}, "required": ["InternalLongName", "literal"]},
            "InternalLongName": {"type": "string", "enum": ["accepted"], "minLength": 8},
            "s0": {"const": "preserved"},
        }, "examples": [literal], "x-metadata": literal}
        before = json.dumps(schema, sort_keys=True)
        compact = compact_mcp_definitions(schema)
        Draft202012Validator.check_schema(compact)
        self.assertEqual(json.dumps(schema, sort_keys=True), before)
        self.assertEqual(compact["$ref"], "#/$defs/PublicRoot")
        self.assertNotIn("InternalLongName", compact["$defs"])
        self.assertEqual(compact["$defs"]["s0"], schema["$defs"]["s0"])
        self.assertEqual(compact["$defs"]["PublicRoot"]["properties"]["literal"], {"const": literal})
        self.assertEqual(compact["examples"], [literal])
        self.assertEqual(compact["x-metadata"], literal)
        for value in ({"InternalLongName": "accepted", "literal": literal},
                      {"InternalLongName": "wrong", "literal": literal},
                      {"InternalLongName": "accepted", "literal": {"$ref": "#/$defs/s1"}},
                      {"InternalLongName": True, "literal": literal}, {}):
            self.assertEqual(Draft202012Validator(schema).is_valid(value), Draft202012Validator(compact).is_valid(value))

    def test_mcp_definition_aliases_only_rename_references_in_every_advertised_schema(self):
        with patch("catalog.pack_mcp_schema", side_effect=lambda value: value):
            compact = artifacts()
            with patch("catalog.compact_mcp_definitions", side_effect=lambda value: value):
                original = artifacts()
        for filename in original:
            if filename != "mcp-tools.json":
                self.assertEqual(compact[filename], original[filename], filename)
        old_tools, new_tools = json.loads(original["mcp-tools.json"]), json.loads(compact["mcp-tools.json"])
        self.assertLess(len(compact["mcp-tools.json"]), len(original["mcp-tools.json"]))
        for old, new in zip(old_tools, new_tools):
            self.assertEqual({key: value for key, value in old.items() if key not in {"inputSchema", "outputSchema"}},
                             {key: value for key, value in new.items() if key not in {"inputSchema", "outputSchema"}})
            for direction in ("inputSchema", "outputSchema"):
                before, after = old[direction], new[direction]
                definitions_before, definitions_after = before.get("$defs", {}), after.get("$defs", {})
                self.assertEqual(len(definitions_before), len(definitions_after))
                references = {}

                def compare(left, right):
                    self.assertEqual(type(left), type(right))
                    if isinstance(left, dict):
                        self.assertEqual(left.keys(), right.keys())
                        for key in left:
                            if key == "$ref" and left[key].startswith("#/$defs/"):
                                previous, current = left[key][len("#/$defs/"):], right[key][len("#/$defs/"):]
                                if previous in references:
                                    self.assertEqual(references[previous], current)
                                else:
                                    self.assertNotIn(current, references.values())
                                    references[previous] = current
                                    compare(definitions_before[previous], definitions_after[current])
                            else:
                                compare(left[key], right[key])
                    elif isinstance(left, list):
                        self.assertEqual(len(left), len(right))
                        for previous, current in zip(left, right):
                            compare(previous, current)
                    else:
                        self.assertEqual(left, right)

                compare({key: value for key, value in before.items() if key != "$defs"},
                        {key: value for key, value in after.items() if key != "$defs"})
                self.assertEqual(set(references), set(definitions_before))

    def test_mcp_composed_packing_preserves_all_advertised_contracts(self):
        packed = artifacts()
        with patch("catalog.pack_mcp_schema", side_effect=lambda value: value):
            before_packing = artifacts()
            with patch("catalog.compact_mcp_schema", side_effect=lambda value: value), \
                    patch("catalog.compact_mcp_definitions", side_effect=lambda value: value):
                original = artifacts()
        for filename in original:
            if filename != "mcp-tools.json":
                self.assertEqual(packed[filename], original[filename], filename)
        original_tools = json.loads(original["mcp-tools.json"])
        before_tools = json.loads(before_packing["mcp-tools.json"])
        packed_tools = json.loads(packed["mcp-tools.json"])
        self.assertEqual(len(packed_tools), len(OPERATIONS) - len(MCP_UNAVAILABLE))
        self.assertEqual(len(packed_tools), len(original_tools))
        for source, before, after in zip(original_tools, before_tools, packed_tools, strict=True):
            self.assertEqual({k: v for k, v in source.items() if k not in {"inputSchema", "outputSchema"}},
                             {k: v for k, v in after.items() if k not in {"inputSchema", "outputSchema"}})
            for direction in ("inputSchema", "outputSchema"):
                with self.subTest(tool=source["name"], direction=direction):
                    Draft202012Validator.check_schema(after[direction])
                    self.assertEqual(json.dumps(expanded_mcp_schema(source[direction])[0], sort_keys=True),
                                     json.dumps(expanded_mcp_schema(after[direction])[0], sort_keys=True))
                    # Shipped request parsing directly inspects these nodes.
                    self.assertEqual({k: v for k, v in before[direction].items() if k != "$defs"},
                                     {k: v for k, v in after[direction].items() if k != "$defs"})
                    self.assertLessEqual(after[direction].get("$defs", {}).keys(), before[direction].get("$defs", {}).keys())
                    # Public definitions remain inspectable; private definitions
                    # may be inlined without changing their expanded contracts. The
                    # only removable private root keyword is an all-fields
                    # required list replaced by its exact minimum count.
                    for name, definition in before[direction].get("$defs", {}).items():
                        if name not in after[direction].get("$defs", {}):
                            continue
                        packed_definition = after[direction]["$defs"][name]
                        removed = definition.keys() - packed_definition.keys()
                        if removed:
                            self.assertEqual(removed, {"required"})
                            self.assertEqual(definition["type"], "object")
                            self.assertIs(definition["additionalProperties"], False)
                            self.assertFalse(definition.get("patternProperties"))
                            self.assertEqual(set(definition["required"]), set(definition["properties"]))
                            self.assertEqual(packed_definition["minProperties"],
                                             max(len(definition["properties"]), definition.get("minProperties", 0)))
        # The installed CLI omits optional outputSchema metadata from eager
        # discovery (#10781), while direct L5 discovery retains both contracts.
        # Exercise the actual bounded transport, including its local tools;
        # the full input/output equivalence assertions above still apply.
        import importlib.util
        import sys

        cli_dir = ROOT.parents[3] / "modules/gateway/cli"
        spec = importlib.util.spec_from_file_location("l5_contract_cli", cli_dir / "adp-mcp.py")
        cli = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(cli_dir))
        try:
            spec.loader.exec_module(cli)
        finally:
            sys.path.pop(0)
        with patch.object(cli, "gateway_request", side_effect=lambda path, *_: {
                "tools": packed_tools if path == "/v1/l5/mcp/tools/list" else []}), \
                patch.object(cli.native_handoff, "ready", side_effect=cli.native_handoff.UnavailableError("not installed")):
            advertised = cli.handle({"method": "tools/list"})["tools"]
        self.assertLess(len(json.dumps(advertised, separators=(",", ":")).encode()), 512 * 1024)
        actual = {tool["name"]: tool for tool in advertised if tool["name"].startswith("l5___")}
        self.assertEqual(set(actual), {tool["name"] for tool in packed_tools})
        for tool in packed_tools:
            self.assertEqual(actual[tool["name"]], {key: value for key, value in tool.items() if key != "outputSchema"})

        # Validate real accepted/rejected request fixtures through each applicable
        # full MCP envelope, independently of reference expansion comparisons.
        examples = json.loads(original["examples.json"])
        by_operation = {t["x-http-operation"]: t for t in packed_tools}
        checked = 0
        for name, _method, _suffix, request, *_ in OPERATIONS:
            if name not in by_operation:
                continue
            schema = by_operation[name]["inputSchema"]
            for example in examples:
                if example["schema"] != request:
                    continue
                payload = {key: '"revision"' if key == "if_match" else "example-value-0001"
                           for key in schema.get("required", []) if key != "input"}
                payload["input"] = example["value"]
                self.assertEqual(Draft202012Validator(schema, format_checker=FormatChecker()).is_valid(payload),
                                 example["valid"], (name, example))
                checked += 1
        self.assertGreaterEqual(checked, 12)

    def test_mcp_packing_preserves_literals_recursive_refs_and_siblings(self):
        literal = {"$ref": "#a0", "$defs": {"c0": {"const": False}}, "$id": "data", "examples": [True, 0, None]}
        leaf = {"type": "object", "properties": {"payload": {"const": literal}},
                "required": ["payload"], "additionalProperties": False,
                "description": "A repeated complete schema with instance-valued annotations. " * 3,
                "default": literal, "examples": [literal], "x-metadata": literal}
        schema = {"type": "object", "properties": {"input": {"$ref": "#/$defs/PublicRoot"}},
                  "required": ["input"], "additionalProperties": False, "$defs": {
                      "PublicRoot": {"type": "object", "properties": {**{str(i): leaf for i in range(24)},
                          "linked": {"$ref": "#/$defs/Node", "required": ["next"]},
                          "boolean": {"enum": [False, 1, literal]}}, "additionalProperties": False},
                      "Node": {"type": "object", "properties": {"name": {"type": "string", "minLength": 2},
                          "next": {"$ref": "#/$defs/Node"}}, "required": ["name"], "additionalProperties": False},
                      "c0": False}}
        frozen = json.dumps(schema, sort_keys=True)
        packed = pack_mcp_schema(schema)
        self.assertEqual(frozen, json.dumps(schema, sort_keys=True))
        self.assertEqual(packed["$defs"]["c0"], False)
        self.assertEqual(schema["properties"], packed["properties"])
        self.assertLess(len(json.dumps(packed)), len(json.dumps(schema)))
        Draft202012Validator.check_schema(packed)
        good = {"input": {"0": {"payload": literal}, "linked": {"name": "root", "next": {"name": "leaf"}}, "boolean": False}}
        bad_literal = copy.deepcopy(good)
        bad_literal["input"]["0"]["payload"]["examples"][0] = 1
        cases = [(good, True), ({"input": {"boolean": 1}}, True), ({"input": {"boolean": True}}, False),
                 (bad_literal, False), ({"input": {"linked": {"name": "root"}}}, False),
                 ({"input": {"linked": {"name": "root", "next": {"name": 1}}}}, False),
                 ({"input": {"0": {"payload": literal, "extra": 1}}}, False), ({}, False)]
        for instance, expected in cases:
            self.assertEqual(Draft202012Validator(schema).is_valid(instance), expected)
            self.assertEqual(Draft202012Validator(packed).is_valid(instance), expected)
        for value in (True, False):
            self.assertIs(pack_mcp_schema(value), value)
        self.assertEqual(pack_mcp_schema(packed), packed)

    def test_mcp_private_closed_object_packing_preserves_missing_extra_and_typed_fields(self):
        from itertools import product

        literal = {"type": "object", "properties": {"x": {}}, "required": ["x"], "additionalProperties": False}
        leaf = {"type": "object", "properties": {
            "name": {"type": "string", "minLength": 2}, "count": {"type": "integer"}, "literal": {"const": literal}},
            "required": ["name", "count", "literal"], "additionalProperties": False,
            "default": literal, "examples": [literal]}
        public = {"type": "object", "properties": {"item": {"$ref": "#/$defs/PrivateLeaf"}},
                  "required": ["item"], "additionalProperties": False}
        cases = [leaf, {**leaf, "required": ["name"]}, {**leaf, "additionalProperties": True},
                 {**leaf, "patternProperties": {"^extra": {"type": "string"}}},
                 {**leaf, "minProperties": 2}, {**leaf, "minProperties": 4},
                 {**leaf, "maxProperties": 2}, {**leaf, "dependentRequired": {"name": ["other"]}}]
        missing = object()
        instances = [False, 0, None, "text", [], {}, {"name": "ok", "count": 1, "literal": literal, "extra": "ok"}]
        for name, count, value in product([missing, "ok", "x", 1], [missing, 1, True, "1"], [missing, literal, {}]):
            instances.append({key: item for key, item in (("name", name), ("count", count), ("literal", value))
                              if item is not missing})
        for private in cases:
            schema = {"$ref": "#/$defs/PublicRoot", "$defs": {"PublicRoot": public, "PrivateLeaf": private}}
            frozen = json.dumps(schema, sort_keys=True)
            packed = pack_mcp_schema(schema)
            self.assertEqual(json.dumps(schema, sort_keys=True), frozen)
            self.assertEqual(packed["$defs"]["PublicRoot"]["required"], ["item"])
            expanded = expanded_mcp_schema(packed)[0]["properties"]["item"]
            self.assertEqual(expanded["default"], literal)
            self.assertEqual(expanded["examples"], [literal])
            before, after = Draft202012Validator(schema), Draft202012Validator(packed)
            for instance in instances:
                self.assertEqual(before.is_valid({"item": instance}), after.is_valid({"item": instance}), (private, instance))
            self.assertFalse(after.is_valid({}))
            self.assertFalse(after.is_valid({"item": {"name": "ok", "count": 1, "literal": literal}, "extra": 1}))

    def test_mcp_private_inlining_keeps_public_roots_cycles_and_reference_siblings(self):
        literal = {"$ref": "#/$defs/Leaf", "$defs": {"private": False}}
        schema = {"$ref": "#/$defs/Public", "$defs": {
            "Public": {"type": "object", "properties": {
                "single": {"$ref": "#/$defs/Leaf"}, "left": {"$ref": "#/$defs/Shared"},
                "right": {"$ref": "#/$defs/Shared"}, "node": {"$ref": "#/$defs/Node"},
                "bounded": {"$ref": "#/$defs/Sibling", "minimum": 3},
                "denied": {"$ref": "#/$defs/False"}},
                "required": ["single", "left", "right"], "additionalProperties": False},
            "Leaf": {"type": "string", "minLength": 2, "default": literal},
            "Shared": {"type": "object", "properties": {"value": {"type": "integer"}},
                       "required": ["value"], "additionalProperties": False, "examples": [literal]},
            "Node": {"type": "object", "properties": {"name": {"type": "string"}, "next": {"$ref": "#/$defs/Node"}},
                     "required": ["name"], "additionalProperties": False},
            "Sibling": {"type": "integer", "maximum": 5}, "False": False,
            "CycleA": {"$ref": "#/$defs/CycleB"}, "CycleB": {"$ref": "#/$defs/CycleA"}}}
        frozen = json.dumps(schema, sort_keys=True)
        packed = pack_mcp_schema(schema)
        self.assertEqual(json.dumps(schema, sort_keys=True), frozen)
        self.assertEqual(packed["$ref"], schema["$ref"])
        self.assertEqual(packed["$defs"]["Public"]["required"], schema["$defs"]["Public"]["required"])
        self.assertEqual(set(packed["$defs"]), {"Public", "Node", "Sibling", "CycleA", "CycleB"})
        self.assertEqual(packed["$defs"]["Public"]["properties"]["single"]["default"], literal)
        self.assertLess(len(json.dumps(packed)), len(json.dumps(schema)))
        Draft202012Validator.check_schema(packed)
        good = {"single": "ok", "left": {"value": 1}, "right": {"value": 2}}
        cases = [(good, True), ({**good, "node": {"name": "root", "next": {"name": "leaf"}}}, True),
                 ({**good, "bounded": 3}, True), ({**good, "bounded": 2}, False), ({**good, "bounded": 6}, False),
                 ({**good, "single": "x"}, False), ({**good, "right": {"value": True}}, False),
                 ({**good, "node": {"next": {"name": "leaf"}}}, False), ({**good, "denied": None}, False),
                 ({**good, "extra": 1}, False), ({}, False), ([], False)]
        for instance, expected in cases:
            self.assertEqual(Draft202012Validator(schema).is_valid(instance), expected)
            self.assertEqual(Draft202012Validator(packed).is_valid(instance), expected)

    def test_mcp_reference_audit_rejects_missing_and_ambiguous_anchors(self):
        from referencing.exceptions import NoSuchAnchor
        from validate import walk_mcp_refs

        literal = {"$ref": "#unknown", "$anchor": "same"}
        valid = {"$ref": "#target", "required": ["nested"], "$defs": {
            "Public": {"$anchor": "target", "properties": {"literal": {"const": literal}}}}}
        walk_mcp_refs(valid)
        # A sibling schema must also be checked, never discarded beside $ref.
        unknown = {**valid, "properties": {"nested": {"$ref": "#unknown"}}}
        with self.assertRaises(NoSuchAnchor):
            walk_mcp_refs(unknown)
        duplicate = copy.deepcopy(valid)
        duplicate["$defs"]["Other"] = {"$anchor": "target", "type": "integer"}
        with self.assertRaisesRegex(AssertionError, "Ambiguous MCP anchor"):
            walk_mcp_refs(duplicate)

    def test_mcp_packing_leaves_other_reference_scopes_unchanged(self):
        leaf = {"type": "string", "description": "Repeated schema. " * 20}
        original = {"$ref": "#/$defs/PublicRoot", "$defs": {
            "PublicRoot": {"properties": {str(i): leaf for i in range(24)}}}}
        fences = [{"$id": "https://example.org/schema"}, {"$anchor": "existing"},
                  {"$dynamicAnchor": "dynamic"}, {"$dynamicRef": "#dynamic"},
                  {"$recursiveAnchor": True}, {"$recursiveRef": "#"},
                  {"$schema": "https://json-schema.org/draft/2019-09/schema"},
                  {"$vocabulary": {"https://example.org/vocabulary": True}},
                  {"$defs": {"local": {"type": "string"}}}, {"definitions": {}},
                  {"dependencies": {"other": {"type": "string"}}}]
        for reference in ("https://example.org/schema", "./other.json", "#unknown", "#/$defs/missing",
                          "#/$defs/PublicRoot/properties/0", "#/$defs/name~1with~0tokens", "#"):
            fences.append({"$ref": reference})
        for fence in fences:
            with self.subTest(fence=fence):
                schema = copy.deepcopy(original)
                schema["$defs"]["PublicRoot"]["properties"]["0"].update(fence)
                self.assertEqual(pack_mcp_schema(schema), schema)

    def test_continuum_source_mapping_is_explicit_and_backwards_compatible(self):
        result = {"environment_id": "environment-example", "scan_id": "scan-example", "issues": [],
                  "artifacts": [], "remediation_state": "review_required", "fixed": False}
        self.valid("ContinuumResult", result)
        mapping = {"schema_version": "1.0", "native_repository_name": "source", "repository_root": "libs/",
                   "manifest_sha256": "a" * 64, "source_ref": RECORD}
        self.valid("ContinuumResult", {**result, "source_path_mapping": mapping})
        for root in ("", "libs/"):
            self.valid("ContinuumSourcePathMapping", {**mapping, "repository_root": root})
        for root in ("../", "./", "/libs/", "libs/python/", "libs\\", "libs\x00/"):
            self.valid("ContinuumSourcePathMapping", {**mapping, "repository_root": root}, False)
        self.valid("ContinuumSourcePathMapping", {**mapping, "source_ref": {**RECORD, "record_revision": "HEAD"}}, False)
        self.valid("ContinuumSourcePathMapping", {**mapping, "shell": "untrusted"}, False)

    def test_continuum_ci_and_waiting_stage_cross_every_receipt_transport(self):
        ci = {"head_revision": "a" * 40, "state": "passed", "reason_codes": []}
        continuation = {"schema": "continuum-continuation/v1", "mode": "server",
                        "operation_id": "00000000-0000-4000-8000-000000000001", "state": "waiting",
                        "stage": "waiting_ci", "reason_code": "required_check_pending",
                        "updated_at": "2026-01-01T00:00:00Z", "expires_at": "2026-01-02T00:00:00Z", "retry_at": None}
        receipt = {"state": "pr_ready_unverified", "task_request": {}, "idempotency_key": "example-key",
                   "fixed": False, "task_id": "repair-task", "task_observation": {}, "auto_rescan": False,
                   "delivery_mode": "auto_merge", "publication": {
                       "provider": "github", "url": "https://github.com/example/repository/pull/1", "number": 1,
                       "branch": "repair", "head_revision": "a" * 40, "validation_status": "passed"},
                   "ci": ci, "continuation": continuation}
        cases = [receipt]
        for state in ("pending", "blocked"):
            cases.append({**receipt, "ci": {**ci, "state": state, "reason_codes": ["required_check_" + state]},
                          "continuation": {**continuation, "stage": "waiting_ci"}})
        operations = [name for name, _method, _path, _input, output, *_ in OPERATIONS
                      if output == "ContinuumRemediationReceipt"]
        for value in cases:
            self.valid("ContinuumRemediationReceipt", value)
            for operation in operations:
                self.tool_valid(operation, "output", {"data": value, "http_status": 200})
        invalid = [
            {**receipt, "review": {"task_id": "unexpected-second-task"}},
            {**receipt, "ci": {**ci, "head_revision": "HEAD"}},
            {**receipt, "ci": {**ci, "state": "approved"}},
            {**receipt, "merge": {"state": "waiting", "head_revision": "a" * 40, "reason_codes": [], "ci": ci}},
            {**receipt, "continuation": {**continuation, "stage": "waiting_anything"}},
        ]
        for value in invalid:
            self.valid("ContinuumRemediationReceipt", value, False)
            for operation in operations:
                self.tool_valid(operation, "output", {"data": value, "http_status": 200}, False)

    def test_continuum_owner_review_context_input_is_bounded(self):
        base = {'repository_alias':'product-repo','acceptance_criteria':['Existing regressions pass.']}
        self.valid('ContinuumRemediationInput', base)
        selected = {**base,'patch_artifact_ids':['patch-one','patch-two'],
                    'review_constraints':['Preserve the existing callback contract.', 'Preserve idempotent retries.']}
        self.valid('ContinuumRemediationInput', selected)
        for value in (None, {}, '', [''], [' \n\t'], [1], ['x' * 2001], ['x'] * 21):
            self.valid('ContinuumRemediationInput', {**base,'review_constraints':value}, False)
        for value in ([], ['patch'] * 2, ['x'] * 21):
            self.valid('ContinuumRemediationInput', {**base,'patch_artifact_ids':value}, False)
        receipt = {'state':'reviewed','task_request':{},'idempotency_key':'example','fixed':False,
                   'patch_artifact_ids':['patch-one','patch-two'], 'review_constraints':selected['review_constraints']}
        self.valid('ContinuumRemediationReceipt', receipt)

    def test_finops_trigger_does_not_weaken_source_only_service_contracts(self):
        trigger = {"trigger_id": "inquiry-example", "kind": "manual", "enabled": True,
                   "capability": "cost_inquiry", "binding_id": "binding-example", "source_refs": []}
        self.valid("FinopsConfigurationInput", {"service_id": "finops", "finops": {
            "agent_mode": "adopt", "native_agent_ref": "agent-example", "native_agent_display_name": "Example Agent"},
            "triggers": [trigger]})
        self.valid("FinopsTrigger", {**trigger, "capability": "code_review"}, False)
        self.valid("FinopsTrigger", {key: value for key, value in trigger.items() if key != "binding_id"}, False)
        self.valid("Trigger", {**trigger, "capability": "code_review", "debounce_seconds": 0}, False)

    def test_submit_run_service_variants_remain_disjoint(self):
        examples = json.loads((ROOT / "examples.json").read_text())
        runs = [example["value"] for example in examples
                if example["schema"] == "RunInput" and example["valid"]]
        security = next(run for run in runs if "service_id" not in run)
        runs.append({**security, "service_id": "security"})
        for run in runs:
            original_service = run.get("service_id", "security")
            arguments = {
                "product_id": SCOPE["product_id"], "project_id": SCOPE["project_id"],
                "service_id": original_service, "input": run,
                "idempotency_key": "inquiry-key-123456",
            }
            with self.subTest(service=original_service, explicit="service_id" in run):
                self.valid("RunInput", run)
                self.tool_valid("submitRun", "input", arguments)
            for service_id in self.schema["$defs"]["ServiceId"]["enum"]:
                if service_id == original_service:
                    continue
                invalid = {**run, "service_id": service_id}
                with self.subTest(original_service=original_service, service=service_id):
                    self.valid("RunInput", invalid, False)
                    self.tool_valid("submitRun", "input", {
                        **arguments, "service_id": service_id, "input": invalid,
                    }, False)

    def test_finops_three_client_configuration_and_cost_result_contract(self):
        choices = {"service_id": "finops", "finops": {"agent_mode": "create"}, "enabled": True}
        self.valid("ConfigurationInput", choices)
        self.tool_valid("saveConfiguration", "input", {
            "product_id": SCOPE["product_id"], "project_id": SCOPE["project_id"],
            "service_id": "finops", "input": choices, "idempotency_key": "configuration-key-123456",
            "if_match": '"config-one"',
        })
        self.valid("ConfigurationInput", {**choices, "finops": {"agent_mode": "create", "secret_access_key": "invalid"}}, False)
        self.valid("ConfigurationInput", {**choices, "capabilities": ["threat_model"]}, False)
        config = {**CONFIGURATION, "settings": {**SETTINGS, **choices, "capabilities": [], "triggers": []}}
        self.valid("Configuration", config)
        self.tool_valid("getConfiguration", "output", {"data": config, "http_status": 200, "etag": '"config-one"'})

        artifact = {"artifact_id": "answer-example", "version": "version-1", "sha256": "2" * 64}
        measure = {"amount": None, "currency": "USD", "estimated": None,
                   "source_refreshed_at": None, "freshness_reason": "not_reported", "coverage": "unavailable"}
        query = {"start": "2026-01-01", "end": "2026-02-01", "metric": "UnblendedCost",
                 "granularity": "MONTHLY", "group_by": ["SERVICE"], "currency": "USD"}
        result = {"scope": SCOPE, "result_id": "result-example", "revision": 1, "kind": "finops_cost_inquiry",
                  "run_id": "run-example", "query": query, "scope_digest": "3" * 64, "binding_generation": 1,
                  "attribution": "unknown", "attribution_evidence": [],
                  "native": {"status": "outcome_unknown", "conversation_id": None, "turn_id": None,
                             "answer_artifact": artifact, "observed_at": None, "measure": measure},
                  "oracle": {"collection_id": "collection-example", "query_hash": "4" * 64,
                             "observed_at": None, "pages": [artifact], "measure": {
                                 **measure, "amount": "-12.3400", "estimated": False, "coverage": "complete"}},
                  "comparison": {"state": "incomparable", "delta": None, "display_quantum": None,
                                 "reason": "native_unavailable"},
                  "billing_scope": {"account_ids": ["000000000000"], "view_ref": "view-example",
                                    "snapshot_artifact": artifact}}
        self.valid("Result", result)
        self.tool_valid("getResult", "output", {"data": result, "http_status": 200, "etag": '"1"'})
        self.valid("Result", {**result, "coverage": "complete"}, False)

    def test_enabled_trigger_requires_a_complete_target(self):
        self.valid("Trigger", TRIGGER)
        for missing in (("capability",), ("binding_id",), ("capability", "binding_id")):
            self.valid("Trigger", {key: value for key, value in TRIGGER.items() if key not in missing}, False)
        self.valid("Trigger", {**TRIGGER, "source_refs": []}, False)

    def test_disabled_draft_and_schedule_requirements(self):
        draft = {key: value for key, value in TRIGGER.items() if key not in {"capability", "binding_id"}}
        self.valid("Trigger", {**draft, "enabled": False})
        self.valid("Trigger", {key: value for key, value in TRIGGER.items() if key != "schedule"}, False)

    def test_two_capabilities_and_bindings_have_unambiguous_run_inputs(self):
        self.valid("ConfigurationInput", SETTINGS)
        expected_targets = [("code_review", "binding-code", RECORD), ("threat_model", "binding-model", DOCUMENT)]
        for trigger, (capability, binding, source) in zip(SETTINGS["triggers"], expected_targets):
            run = {"configuration_revision": 7, "capability": trigger["capability"],
                   "binding_id": trigger["binding_id"], "sources": trigger["source_refs"]}
            self.valid("RunInput", run)
            self.assertEqual((run["capability"], run["binding_id"], run["sources"]), (capability, binding, [source]))

    def test_unsupported_capability_rejected_at_each_entry(self):
        unsupported = "endpoint_scan"
        self.valid("ConfigurationInput", {**SETTINGS, "capabilities": ["code_review", unsupported]}, False)
        self.valid("Trigger", {**TRIGGER, "capability": unsupported}, False)
        run = {"configuration_revision": 7, "binding_id": "binding-code",
               "capability": unsupported, "sources": [RECORD]}
        self.valid("RunInput", run, False)
        options = {"connections": [], "sources": [], "regions": [],
                   "capabilities": [unsupported], "unavailable_reasons": []}
        self.valid("Options", options, False)
        self.assertEqual(self.schema["$defs"]["Capability"]["enum"], ["threat_model", "code_review", "vulnerability_remediation"])

    def test_unknown_configuration_and_provider_fields_are_rejected(self):
        run = {"configuration_revision": 7, "binding_id": "binding-code",
               "capability": "code_review", "sources": [RECORD]}
        self.valid("RunInput", run)
        self.valid("RunInput", {**run, "provider_role_arn": "not-a-client-input"}, False)
        self.valid("RunInput", {**run, "sources": [RECORD | {"native_id": "not-a-client-input"}]}, False)
        self.valid("ConfigurationInput", SETTINGS)
        self.valid("ConfigurationInput", {**SETTINGS, "account_wide_requirements": {}}, False)
        self.valid("ConfigurationInput", {**SETTINGS, "triggers": [TRIGGER | {"provider_job_id": "unknown"}]}, False)
        self.valid("BindingInput", {"action": "create", "configuration_revision": 7,
                                    "access_key": "not-a-client-input"}, False)

    def test_security_run_inputs_have_capability_specific_sources(self):
        common = {"configuration_revision": 7, "binding_id": "binding-example"}
        review = {**common, "capability": "code_review", "sources": [RECORD]}
        model = {**common, "capability": "threat_model", "sources": [DOCUMENT]}
        self.valid("RunInput", review)
        self.valid("RunInput", {**review, "pr_base": "base-1", "pr_head": "head-1"})
        self.valid("RunInput", model)
        for invalid in ({**review, "sources": [DOCUMENT]}, {**model, "sources": [RECORD]},
                        {**model, "pr_base": "base-1", "pr_head": "head-1"},
                        {**review, "sources": [RECORD | {"provider_space_id": "unverified"}]}):
            self.valid("RunInput", invalid, False)

    def test_pinned_lifecycle_across_two_assessments_and_publication(self):
        scenarios = {entry["id"]: entry for entry in json.loads((ROOT / "scenarios.json").read_text())}
        first, second = (scenarios[name] for name in ("bounded-assessment", "assessment-after-source-update"))
        for run in (first, second):
            admitted = run["admitted_input"]
            serialized = json.dumps(admitted, sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual(run["input_hash"], hashlib.sha256(serialized).hexdigest())
            self.assertEqual(run["owner"], "execution_worker")
            self.assertEqual(run["provider_submits"], 1)
            self.assertEqual(run["states"].count("submitting"), 1)
            self.assertFalse(run["binding_deleted"])
        self.assertNotEqual(first["run_id"], second["run_id"])
        self.assertEqual(first["binding_id"], second["binding_id"])
        self.assertEqual(first["admitted_input"]["binding_generation"], second["admitted_input"]["binding_generation"])
        self.assertNotEqual(first["admitted_input"]["source_revision"], second["admitted_input"]["source_revision"])
        self.assertNotEqual(first["input_hash"], second["input_hash"])
        self.assertEqual(scenarios["binding-revoked"]["owner"], "lifecycle_api")
        publication = scenarios["publication-recovery"]
        self.assertEqual(publication["run_id"], first["run_id"])
        self.assertEqual(publication["owner"], "publication_worker")
        self.assertEqual(publication["provider_submits"], 0)
        self.assertEqual(publication["states"], ["pending", "publishing", "retry_wait", "publishing", "published"])

    def test_only_typed_profile_fields_can_be_overridden(self):
        self.valid("Override", {"field": "classification", "reason": "Reviewed exception", "value": "internal"})
        self.valid("Override", {"field": "source_refs", "reason": "Approved source", "value": [RECORD]})
        for invalid in ({"field": "organization_requirements", "reason": "Not local", "value": "off"},
                        {"field": "classification", "reason": "Wrong type", "value": [RECORD]},
                        {"field": "region", "reason": "Wrong type", "value": [RECORD]}):
            self.valid("Override", invalid, False)

    def test_source_audited_compatibility_and_package_boundaries(self):
        repository = ROOT.parents[3]
        matrix = json.loads((ROOT / "compatibility.json").read_text())
        self.assertEqual(len({row["id"] for row in matrix}), len(matrix))
        self.assertEqual({row["component"] for row in matrix},
                         {"host", "core", "adapter", "migrations", "build", "infra"})
        required = {"profile", "product", "broker", "task", "core", "adapter", "archive",
                    "sdk-host", "provider-gap", "migrations", "build", "lambda-grant",
                    "dispatch", "router", "cli", "mcp", "release"}
        self.assertEqual({row["id"] for row in matrix}, required)
        for row in matrix:
            with self.subTest(row=row["id"]):
                source_path = repository / row["source"]
                self.assertTrue(source_path.is_file(), source_path)
                self.assertIn(row["evidence"], source_path.read_text())
                self.assertTrue(row["owner"] and row["checkpoint"])
                self.assertNotIn("modules/l5-services/", row["target"])
                self.assertTrue(row["target"].startswith(("modules/L5-services/", "modules/gateway/",
                                                         "docs/l5-services/", ".github/workflows/")))
        self.assertIn("1.43.114", next(row for row in matrix if row["id"] == "sdk-host")["checkpoint"])
        self.assertIn("not an approved SDK", next(row for row in matrix if row["id"] == "sdk-host")["checkpoint"])

    def test_link_intent_retains_each_selected_space_and_config_version(self):
        for space in ("space-alpha", "space-beta"):
            request = {"action": "link", "configuration_revision": 7,
                       "native_resource_ref": {**RECORD, "record_type": "agent_space", "record_id": space}}
            self.valid("BindingInput", request)
            intent = json.loads(json.dumps(setup_intent(request)))
            self.valid("SetupIntent", intent)
            self.assertEqual(intent["request"], request)
            missing = copy.deepcopy(intent)
            del missing["request"]["native_resource_ref"]
            self.valid("SetupIntent", missing, False)

    def test_cleanup_requires_confirmation_generation_and_creation_receipt(self):
        request = {"action": "cleanup", "configuration_revision": 7,
                   "binding_id": "binding-owned", "owned_cleanup_confirmed": True}
        intent = {**setup_intent(request), "binding_generation": 4, "owned_resource_receipt": ARTIFACT}
        self.valid("SetupIntent", intent)
        for missing in ("binding_generation", "owned_resource_receipt", "authorization"):
            self.valid("SetupIntent", {key: value for key, value in intent.items() if key != missing}, False)
        intent["request"] = {key: value for key, value in request.items() if key != "owned_cleanup_confirmed"}
        self.valid("SetupIntent", intent, False)

    def test_status_projection_is_not_setup_intent(self):
        status = {"operation_id": "operation-example", "action": "link", "state": "accepted", "revision": 1, "gaps": []}
        self.valid("Operation", status)
        self.valid("SetupIntent", status, False)

    def test_pinned_source_requests_reject_aliases_and_unbounded_reads(self):
        request = {"source_ref": RECORD, "exclusions": [], "delegation_id": "delegation-example",
                   "delegation_revision": 3, "max_bytes": 1048576, "max_files": 100,
                   "retain_until": "2026-01-02T00:00:00Z"}
        self.valid("SourceSnapshotRequest", request)
        for alias in ("latest", "HEAD", "null"):
            self.valid("SourceSnapshotRequest", {**request, "source_ref": {**RECORD, "record_revision": alias}}, False)
        self.valid("SourceSnapshotRequest", {**request, "max_bytes": 1073741825}, False)
        self.valid("SourceSnapshotRequest", {**request, "max_files": 100001}, False)
        self.valid("SourceSnapshotRequest", {**request, "access_token": "forbidden-field"}, False)

    def test_document_receipt_carries_content_and_manifest_integrity(self):
        content = b"Example architecture document.\n"
        digest = hashlib.sha256(content).hexdigest()
        file = {"source_ref": DOCUMENT, "path": "architecture.txt", "bytes": len(content), "sha256": digest}
        manifest = {"source_ref": DOCUMENT, "files": [file], "exclusions": []}
        encoded = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
        receipt = {"snapshot_id": "snapshot-example", "source_ref": DOCUMENT,
                   "content": {**ARTIFACT, "artifact_id": "document-example", "sha256": digest, "bytes": len(content), "media_type": "text/plain"},
                   "file_manifest": {**ARTIFACT, "sha256": hashlib.sha256(encoded).hexdigest(), "bytes": len(encoded)},
                   "file_count": 1, "exclusions": [], "expires_at": "2026-01-02T00:00:00Z"}
        self.valid("SourceFileManifest", manifest)
        self.valid("SourceSnapshot", receipt)
        del receipt["content"]["sha256"]
        self.valid("SourceSnapshot", receipt, False)

    def test_source_read_requires_the_current_work_context(self):
        request = {"delegation_id": "delegation-example", "delegation_revision": 3,
                   "operation_id": "run-example", "attempt_id": "attempt-example", "lease_fence": 2}
        self.valid("SourceReadRequest", request)
        for missing in ("lease_fence", "attempt_id", "delegation_revision"):
            self.valid("SourceReadRequest", {key: value for key, value in request.items() if key != missing}, False)

    def test_mcp_read_edit_and_stale_edit_exchange(self):
        # Handwritten transport examples. The 412 is a specified response, not a
        # claim that this design PR implements a conditional-write handler.
        read = {"data": CONFIGURATION, "http_status": 200, "etag": '"opaque-config-a7"'}
        self.tool_valid("getConfiguration", "output", read)
        edit = {"product_id": "product-example", "project_id": "project-example", "service_id": "security",
                "input": SETTINGS, "idempotency_key": "edit-example", "if_match": read["etag"]}
        self.tool_valid("saveConfiguration", "input", edit)
        saved = {"data": {**CONFIGURATION, "revision": 8}, "http_status": 200, "etag": '"opaque-config-b8"'}
        self.tool_valid("saveConfiguration", "output", saved)
        stale_edit = {**edit, "idempotency_key": "stale-edit-example"}
        self.tool_valid("saveConfiguration", "input", stale_edit)
        self.assertNotEqual(stale_edit["if_match"], saved["etag"])
        self.valid("McpError", {"http_status": 412, "error": {"code": "stale_etag", "message": "Read current version before editing", "retryable": False, "request_id": "request-example"}})
        self.tool_valid("getConfiguration", "output", {"data": CONFIGURATION, "http_status": 200}, False)

    def test_tokens_are_strong_and_returned_for_empty_triage(self):
        for token in ('W/"weak"', "7", '"contains space"'):
            self.valid("ETag", token, False)
        self.tool_valid("listTriage", "output", {"data": {"items": []}, "http_status": 200, "etag": '"empty-triage-head"'})
        self.tool_valid("listTriage", "output", {"data": {"items": []}, "http_status": 200}, False)
        self.tool_valid("refreshConfiguration", "input", {"product_id": "product-example", "project_id": "project-example", "service_id": "security", "input": {"profile_ref": RECORD}, "idempotency_key": "refresh-example"}, False)

    def test_monitoring_defaults_require_resolution_before_admission(self):
        self.valid("MonitoringPolicy", {})
        self.valid("EffectiveMonitoringPolicy", {}, False)
        effective = {"poll_interval_seconds": 600, "poll_grace_seconds": 300}
        self.valid("EffectiveMonitoringPolicy", effective)
        self.valid("ConfigurationInput", {**SETTINGS, "monitoring": effective})
        properties = self.schema["$defs"]["MonitoringPolicy"]["properties"]
        self.assertEqual(properties["poll_interval_seconds"]["default"], 600)
        self.assertEqual(properties["poll_grace_seconds"]["default"], 300)
        self.assertNotIn("default", properties["stall_after_seconds"])

    def test_monitoring_configuration_is_bounded(self):
        self.valid("MonitoringPolicy", {"poll_interval_seconds": 600, "stall_after_seconds": 7200})
        for value in (0, 901, 600.5):
            self.valid("MonitoringPolicy", {"poll_interval_seconds": value}, False)
        self.valid("MonitoringPolicy", {"poll_grace_seconds": 0}, False)
        self.valid("MonitoringPolicy", {"stall_after_seconds": 86401}, False)
        self.valid("MonitoringPolicy", {"restart_stalled_job": True}, False)

    def test_optional_provider_fields_and_unknown_status_survive_observation(self):
        observation = {"observed_at": "2026-01-01T00:10:00Z", "native_job_ref": JOB,
                       "native_status": "IN_PROGRESS", "outcome": "running", "progress_coverage": "unavailable"}
        self.valid("ProviderObservation", observation)
        self.valid("ProviderObservation", {**observation, "native_status": "FUTURE_PROVIDER_STATE", "outcome": "unknown"})
        partial = {**observation, "progress_coverage": "partial",
                   "phases": [{"name": "STATIC_ANALYSIS", "native_status": "IN_PROGRESS"}],
                   "tasks": {"running": 3, "completed": 2, "failed": 1, "stopped": 0, "unknown": 0}}
        self.valid("ProviderObservation", partial)
        self.valid("ProviderObservation", {**partial, "heartbeat_at": "2026-01-01T00:10:00Z"}, False)

    def test_failed_poll_and_native_failure_are_separate_records(self):
        running = {"observed_at": "2026-01-01T00:10:00Z", "native_job_ref": JOB,
                   "native_status": "IN_PROGRESS", "outcome": "running", "progress_coverage": "unavailable"}
        monitoring = {"state": "degraded", "progress_state": "unknown", "poll_attempts": 2,
                      "consecutive_poll_errors": 1, "last_successful_poll_at": "2026-01-01T00:10:00Z",
                      "last_poll_attempt_at": "2026-01-01T00:20:00Z", "next_poll_at": "2026-01-01T00:30:00Z",
                      "last_poll_error": {"code": "transport_timeout"}, "latest_observation": running}
        self.valid("RunMonitoring", monitoring)
        failed = {**running, "native_status": "FAILED", "outcome": "failed", "error": {"code": "CLIENT_ERROR", "message": "Example source access failure"}}
        self.valid("ProviderObservation", failed)
        self.valid("RunMonitoring", {**monitoring, "state": "failed"}, False)
        self.assertIn("failed", self.schema["$defs"]["Run"]["properties"]["provider_state"]["enum"])


if __name__ == "__main__":
    unittest.main()
