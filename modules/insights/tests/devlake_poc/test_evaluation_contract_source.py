"""Accepted evaluation records earn only the S01 definition criterion."""

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from modules.insights.tests.devlake_poc import test_measurement_plan_source as measurement_tests

ROOT = measurement_tests.ROOT


class EvaluationContractSourceTests(unittest.TestCase):
    native = measurement_tests.MeasurementPlanSourceTests.native
    provider = measurement_tests.MeasurementPlanSourceTests.provider
    test_absent_changed_foreign_or_superseded_acceptance_is_rejected = (
        measurement_tests.MeasurementPlanSourceTests.test_absent_changed_foreign_or_superseded_acceptance_is_rejected)
    test_current_requirement_and_acceptance_before_pilot_are_required = (
        measurement_tests.MeasurementPlanSourceTests.test_current_requirement_and_acceptance_before_pilot_are_required)
    test_source_cli_artifact_reader_and_real_closure_consumer_preserve_partial_result = (
        measurement_tests.MeasurementPlanSourceTests.test_source_cli_artifact_reader_and_real_closure_consumer_preserve_partial_result)

    def setUp(self):
        measurement_tests.MeasurementPlanSourceTests.setUp(self)
        import evaluation_contract
        import measurement_plan

        self.contract = evaluation_contract
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        fields = json.loads(evaluation_contract.CONTRACTS["pilot_bounds"].read_bytes())["private_binding_fields"]
        self.records = {field: {"field": field, "state": "unverified", "details": {"note": "private readiness detail"}}
                        for field in fields}
        self.config["readiness_records"] = {}
        for field, record in self.records.items():
            path = Path(self.directory.name) / (field + ".json")
            path.write_text(json.dumps(record))
            path.chmod(0o600)
            self.config["readiness_records"][field] = str(path)
        self.definition = {"schema_version": "devlake-evaluation-contract/1", "version": 1,
                           "contracts": {name: hashlib.sha256(path.read_bytes()).hexdigest()
                                         for name, path in evaluation_contract.CONTRACTS.items()},
                           "readiness": {field: {"state": record["state"], "record_sha256": measurement_plan.digest(record)}
                                         for field, record in self.records.items()}}
        selected = self.manifest.pop("measurement_plan")
        selected["document_sha256"] = evaluation_contract.validate(self.definition)
        self.manifest["evaluation_contract"] = selected
        binding = self.plans[0]["plan_document"].pop("devlake_measurement_plan")
        binding["document_sha256"] = selected["document_sha256"]
        self.plans[0]["plan_document"]["devlake_evaluation_contract"] = binding
        self.row = next(row for row in self.mapping["criteria"] if row["criterion_id"] == "S01-AC-01")

    def observe(self):
        return self.source.observe(self.manifest, self.mapping, self.definition, self.config,
                                   read=self.native, request=self.provider, clock=lambda: self.moment, contract=self.contract)

    def test_records_unknown_readiness_without_granting_live_acceptance(self):
        receipt = self.observe()
        self.contract.validate_receipt(receipt, self.row, self.manifest)
        self.assertEqual((receipt["criterion_id"], receipt["scenario_id"], receipt["outcome"]), ("S01-AC-01", "SCN-01", "pass"))
        self.assertEqual({row["state"] for row in receipt["observations"]["evaluation_contract"]["definition"]["readiness"].values()},
                         {"unverified"})
        for private in ("private readiness detail", "controlled-secret", self.directory.name, self.body):
            self.assertNotIn(private, json.dumps(receipt))
        self.assertNotIn("status", receipt)

    def test_missing_changed_or_public_readiness_records_are_refused(self):
        field = next(iter(self.records))
        path = Path(self.config["readiness_records"][field])
        original = path.read_bytes()
        for value in ({**self.records[field], "state": "recorded"}, {**self.records[field], "details": {}},
                      {**self.records[field], "field": "foreign"}):
            path.write_text(json.dumps(value))
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.observe()
        path.write_bytes(original)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            self.observe()
        path.unlink()
        with self.assertRaises(ValueError):
            self.observe()

    def test_measurement_acceptance_cannot_authorize_the_evaluation_definition(self):
        document = self.plans[0]["plan_document"]
        document["devlake_measurement_plan"] = document.pop("devlake_evaluation_contract")
        with self.assertRaisesRegex(ValueError, "not bound"):
            self.observe()

    def test_definition_cannot_omit_contracts_or_convert_unknowns_to_pass(self):
        for name in self.definition["contracts"]:
            document = copy.deepcopy(self.definition)
            document["contracts"][name] = "0" * 64
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.contract.validate(document)
        field = next(iter(self.records))
        for replacement in ({"state": "pass", "record_sha256": "a" * 64}, {"approved": True},
                            {"state": "unverified", "record_sha256": None}):
            document = copy.deepcopy(self.definition)
            document["readiness"][field] = replacement
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                self.contract.validate(document)
        document = copy.deepcopy(self.definition)
        del document["readiness"][field]
        with self.assertRaises(ValueError):
            self.contract.validate(document)

    def test_altered_receipt_cannot_replace_native_acceptance_or_private_snapshot(self):
        original = self.observe()
        for change in ({"readiness_snapshot_sha256": "0" * 64}, {"accepted_plan_hash": "0" * 64},
                       {"campaign_id": "foreign"}, {"requirement_revision": "0" * 64}, {"definition": {"approved": True}}):
            receipt = copy.deepcopy(original)
            receipt["observations"]["evaluation_contract"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.contract.validate_receipt(receipt, self.row, self.manifest)

    def test_workflow_checks_reviewed_source_and_publishes_only_sanitized_receipt(self):
        workflow = (ROOT / ".github/workflows/devlake-poc-evaluation-contract-source.yml").read_text()
        self.assertIn("environment: adp-devlake-campaign", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertLess(workflow.index("git merge-base --is-ancestor"), workflow.index("measurement_plan_source.py"))
        self.assertIn("--criterion-id S01-AC-01", workflow)
        self.assertIn("name: devlake-s01-ac01-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertEqual(workflow.count("actions/upload-artifact"), 1)
        self.assertNotIn("id-token: write", workflow)
