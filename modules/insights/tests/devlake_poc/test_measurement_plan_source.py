"""Native acceptance, protected artifact and consumer tests for S01 definitions."""

import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
MAPPING = ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"


def definition():
    return {
        "schema_version": "devlake-measurement-plan/1", "version": 1, "missing_input": "unavailable",
        "contracts": {
            "measurement_plan": hashlib.sha256((ROOT / "docs/engineering-insights/devlake-poc/measurement-plan.md").read_bytes()).hexdigest(),
            "pilot_bounds": hashlib.sha256((ROOT / "docs/engineering-insights/devlake-poc/pilot-contract.json").read_bytes()).hexdigest(),
        },
        "limits": {"controlled_updates": 20, "minimum_observation_hours": 48, "freshness_p95_minutes": 15,
                   "worker_vcpu_per_job": 1, "worker_memory_mib_per_job": 512,
                   "incremental_storage_gib_per_cell": 5, "total_incremental_budget_usd": 50},
        "metrics": {
            "freshness_p95_minutes": {"formula": "nearest-rank-p95((first-authorized-read-at-source-at)/60)",
                                      "denominator": "all-frozen-updates"},
            "query_seconds": {"formula": "nearest-rank-p95(query-seconds)", "denominator": "all-observed-queries"},
            "worker_vcpu_per_job": {"formula": "whole-attempt-peak", "denominator": "all-owned-job-attempts"},
            "worker_memory_mib_per_job": {"formula": "whole-attempt-peak", "denominator": "all-owned-job-attempts"},
            "incremental_storage_gib_per_cell": {"formula": "physical-size-minus-baseline", "denominator": "all-selected-cells"},
            "cost_usd": {"formula": "compare-estimate-and-attributable-bill", "denominator": "full-campaign"},
        },
        "reconciliation": {"identity": ["update_id", "revision"], "duplicates": "reject", "foreign_updates": "reject",
                           "unauthorized_reads": "unavailable", "negative_lags": "unavailable"},
    }


class MeasurementPlanSourceTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import measurement_plan
        import measurement_plan_source
        import verify_campaign

        self.contract = measurement_plan
        self.source = measurement_plan_source
        self.verify = verify_campaign
        self.mapping = json.loads(MAPPING.read_bytes())
        self.row = next(row for row in self.mapping["criteria"] if row["criterion_id"] == "S01-AC-03")
        self.definition = definition()
        self.body = "Controlled S01 requirement body, not an approval comment"
        self.requirement = hashlib.sha256(self.body.encode()).hexdigest()
        self.flow_id = "00000000-0000-4000-8000-000000000001"
        self.decision_id = "00000000-0000-4000-8000-000000000002"
        self.pins = {"source_revision": "a" * 40, "definition_revision": "b" * 40,
                     "run_id": "123", "run_attempt": "2",
                     "component_digests": {name: "c" * 64 for name in verify_campaign.COMPONENTS}}
        self.manifest = {**self.pins, "dispatch_revision": "d" * 40, "campaign_id": "controlled-campaign",
                         "requirements": [{"issue_number": 8888, "body_sha256": self.requirement}],
                         "measurement_plan": {"document_sha256": measurement_plan.digest(self.definition),
                                              "accepted_plan_hash": "e" * 64, "accepted_plan_version": 6,
                                              "flow_id_sha256": hashlib.sha256(self.flow_id.encode()).hexdigest()}}
        self.config = {"gateway": {"url": "https://gateway.example.invalid", "allowed_hosts": ["gateway.example.invalid"],
                                   "authorization": "Bearer controlled-secret", "flow_id": self.flow_id,
                                   "decision_id": self.decision_id}}
        self.plans = [{"version": 6, "plan_hash": "e" * 64, "accepted_by_decision_id": self.decision_id,
                       "superseded_at": None, "created_at": "2026-10-29T00:00:00+00:00", "plan_document": {
                           "intent_ref": "8887", "devlake_measurement_plan": {
                               "campaign_id": self.manifest["campaign_id"], "source_revision": self.pins["source_revision"],
                               "document_sha256": self.manifest["measurement_plan"]["document_sha256"],
                               "requirement_revision": self.requirement},
                           "nodes": [{"issue_ref": "8888", "repository_identity": "aws-e/adp",
                                      "requirement_revision": self.requirement}]}}]
        self.workflow = {"id": 123, "run_attempt": 2, "head_sha": "d" * 40, "event": "workflow_dispatch",
                         "path": ".github/workflows/devlake-poc-qualify.yml", "created_at": "2026-10-30T00:00:00+00:00"}
        self.calls = []
        self.moment = datetime(2026, 11, 2, tzinfo=timezone.utc)

    def native(self, url, authorization, allowed_hosts):
        self.assertEqual(url, self.config["gateway"]["url"] + "/api/orchestration/flows/" + self.flow_id + "/plans")
        self.assertEqual(authorization, self.config["gateway"]["authorization"])
        self.assertEqual(allowed_hosts, self.config["gateway"]["allowed_hosts"])
        self.calls.append(url)
        raw = json.dumps(self.plans, sort_keys=True).encode()
        return json.loads(raw), hashlib.sha256(raw).hexdigest()

    def provider(self, path):
        self.calls.append(path)
        if path == "repos/aws-e/adp/actions/runs/123":
            return json.dumps(self.workflow).encode()
        if path == "repos/aws-e/adp/issues/8888":
            return json.dumps({"number": 8888, "repository_url": "https://api.github.com/repos/aws-e/adp",
                               "state": "open", "body": self.body}).encode()
        raise AssertionError("unexpected provider path: " + path)

    def observe(self):
        return self.source.observe(self.manifest, self.mapping, self.definition, self.config,
                                   read=self.native, request=self.provider, clock=lambda: self.moment)

    def test_accepts_only_the_native_bound_definition_without_measuring_the_soak(self):
        receipt = self.observe()
        self.contract.validate_receipt(receipt, self.row, self.manifest)
        self.assertEqual((receipt["criterion_id"], receipt["outcome"]), ("S01-AC-03", "pass"))
        self.assertEqual(receipt["observations"]["measurement_plan"]["scope"], "native-accepted-measurement-definition")
        self.assertNotIn("controlled-secret", json.dumps(receipt))
        self.assertNotIn(self.body, json.dumps(receipt))
        self.assertEqual(len(self.calls), 6)
        self.assertNotIn("status", receipt)

    def test_absent_changed_foreign_or_superseded_acceptance_is_rejected(self):
        original = copy.deepcopy(self.plans)
        for change in ({"superseded_at": "2026-10-30T00:00:00Z"}, {"accepted_by_decision_id": None},
                       {"accepted_by_decision_id": "00000000-0000-4000-8000-000000000003"},
                       {"version": 7}, {"plan_hash": "f" * 64}, {"plan_document": {}}):
            self.plans = [{**copy.deepcopy(original[0]), **change}]
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.observe()
        self.plans = original * 2
        with self.assertRaises(ValueError):
            self.observe()

    def test_approval_boolean_and_altered_definitions_cannot_earn_a_pass(self):
        original = copy.deepcopy(self.definition)
        for field, value in (("controlled_updates", 19), ("minimum_observation_hours", 47),
                             ("freshness_p95_minutes", 16), ("worker_vcpu_per_job", True),
                             ("worker_memory_mib_per_job", 0), ("total_incremental_budget_usd", float("nan"))):
            self.definition = copy.deepcopy(original)
            self.definition["limits"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.observe()
        self.definition = {**original, "approved": True}
        with self.assertRaises(ValueError):
            self.observe()
        self.definition = copy.deepcopy(original)
        self.definition["limits"]["total_incremental_budget_usd"] = 51
        with self.assertRaisesRegex(ValueError, "digest"):
            self.observe()

    def test_denominators_reconciliation_and_missing_input_policy_cannot_change(self):
        original = copy.deepcopy(self.definition)
        for section, key, value in (("metrics", "cost_usd", {"formula": "tagged-daily-total"}),
                                    ("reconciliation", "duplicates", "ignore")):
            self.definition = copy.deepcopy(original)
            self.definition[section][key] = value
            with self.subTest(section=section), self.assertRaises(ValueError):
                self.observe()
        self.definition = {**original, "missing_input": "pass"}
        with self.assertRaises(ValueError):
            self.observe()

    def test_accepted_definition_cannot_raise_existing_resource_or_budget_caps(self):
        for field, value in (("worker_vcpu_per_job", 3), ("worker_memory_mib_per_job", 4097),
                             ("incremental_storage_gib_per_cell", 11), ("total_incremental_budget_usd", 101)):
            document = definition()
            document["limits"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "bounds"):
                self.contract.validate(document)

    def test_accepted_definition_requires_the_complete_versioned_contract(self):
        for field in ("measurement_plan", "pilot_bounds"):
            for replacement in (None, "0" * 64):
                document = definition()
                if replacement is None:
                    del document["contracts"][field]
                else:
                    document["contracts"][field] = replacement
                with self.subTest(field=field, replacement=replacement), self.assertRaisesRegex(ValueError, "contract"):
                    self.contract.validate(document)

    def test_current_requirement_and_acceptance_before_pilot_are_required(self):
        self.body += " changed"
        with self.assertRaisesRegex(ValueError, "requirement revision changed"):
            self.observe()
        self.body = self.body.removesuffix(" changed")
        self.plans[0]["created_at"] = "2026-10-31T00:00:00Z"
        with self.assertRaisesRegex(ValueError, "before the pilot"):
            self.observe()

    def test_current_native_inputs_must_survive_independent_readback(self):
        original = self.native
        reads = 0

        def changed(*args):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.plans[0]["plan_hash"] = "f" * 64
            return original(*args)

        with self.assertRaisesRegex(ValueError, "changed during readback"):
            self.source.observe(self.manifest, self.mapping, self.definition, self.config,
                                read=changed, request=self.provider, clock=lambda: self.moment)

    def test_consumer_rejects_changed_native_binding_or_definition(self):
        original = self.observe()
        for change in ({"document_sha256": "0" * 64}, {"accepted_plan_hash": "0" * 64},
                       {"accepted_plan_version": 7}, {"flow_id_sha256": "0" * 64},
                       {"requirement_revision": "0" * 64}, {"campaign_id": "foreign"},
                       {"accepted_at": "2026-10-31T00:00:00Z"}, {"definition": {"approved": True}}):
            receipt = copy.deepcopy(original)
            receipt["observations"]["measurement_plan"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.contract.validate_receipt(receipt, self.row, self.manifest)

    def test_workflow_checks_merged_source_before_running_the_native_reader(self):
        workflow = (ROOT / ".github/workflows/devlake-poc-measurement-plan-source.yml").read_text()
        self.assertIn("environment: adp-devlake-campaign", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertLess(workflow.index("git merge-base --is-ancestor"), workflow.index("measurement_plan_source.py"))
        self.assertIn('[[ "$SOURCE_REVISION" =~ ^[a-f0-9]{40}$ ]]', workflow)
        self.assertIn("name: devlake-s01-ac03-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertNotIn("id-token: write", workflow)

    def test_source_cli_artifact_reader_and_real_closure_consumer_preserve_partial_result(self):
        from modules.insights.tests.devlake_poc.test_closure_campaign import ClosureReceiptTests, PrivateStore
        from modules.insights.tests.devlake_poc.test_s07 import provider_fixture
        import closure_receipt

        selected_criterion = self.contract.CRITERION_ID
        definition_key = self.contract.KEY
        workflow_path = (".github/workflows/devlake-poc-evaluation-contract-source.yml" if selected_criterion == "S01-AC-01"
                         else ".github/workflows/devlake-poc-measurement-plan-source.yml")
        artifact_prefix = "devlake-s01-ac" + selected_criterion[-2:]

        campaign = ClosureReceiptTests()
        campaign.setUp()
        self.addCleanup(campaign.doCleanups)
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        campaign.manifest.update(source_revision=revision, campaign_id="pilot-fixture",
                                 **{definition_key: self.manifest[definition_key]}, requirements=self.manifest["requirements"],
                                 acceptance_mapping_sha256=hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        campaign.manifest["s08"]["source_revision"] = revision
        campaign.manifest["provider_selection"], _ = provider_fixture(
            revision, campaign.manifest["run_id"], campaign.manifest["run_attempt"])
        campaign.manifest["pilot"]["dispatch_revision"] = "d" * 40
        for criterion_id, reference in campaign.manifest["criteria"].items():
            observation = json.loads(campaign.by_artifact[reference["ref"]])
            observation["source_revision"] = revision
            raw = json.dumps(observation, sort_keys=True).encode()
            campaign.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        self.plans[0]["plan_document"]["devlake_" + definition_key]["campaign_id"] = "pilot-fixture"
        campaign.bindings[selected_criterion].update(workflow=workflow_path,
                                                     artifact=artifact_prefix + "-{run_id}-{run_attempt}")
        original_reader = campaign.reader_module.approved_reader

        def artifact_provider(path):
            if path == "repos/aws-e/adp/actions/runs/903":
                return json.dumps({"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                                   "event": "workflow_dispatch", "conclusion": "success",
                                   "path": workflow_path}).encode()
            if path == "repos/aws-e/adp/actions/runs/903/attempts/1/jobs?per_page=100":
                return json.dumps({"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                              "run_id": 903, "runner_name": "controlled-runner"}]}).encode()
            raw = campaign.github(path)
            if path == "repos/aws-e/adp/actions/artifacts/" + campaign.manifest["criteria"][selected_criterion]["ref"]:
                document = json.loads(raw)
                document["workflow_run"]["id"] = 903
                document["name"] = artifact_prefix + "-903-1"
                return json.dumps(document).encode()
            return raw

        def reader(manifest, mapping, bindings, *, phase):
            return original_reader(manifest, mapping, campaign.bindings, artifact_provider, phase=phase)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            campaign.sealed_pilot(root)
            manifest_path, definition_path, config_path = (root / name for name in ("manifest.json", "definition.json", "config.json"))
            for path, value in ((manifest_path, campaign.manifest), (definition_path, self.definition), (config_path, self.config)):
                path.write_text(json.dumps(value))
                path.chmod(0o600)
            output = root / "observation.json"
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "aws-e/adp", "SOURCE_REVISION": revision}), \
                    patch.object(self.source.native_source, "gateway_read", side_effect=self.native), \
                    patch.object(self.source.source_reader, "_github", side_effect=self.provider), \
                    patch.object(self.source, "_clock", return_value=self.moment):
                self.source.main(["--manifest", str(manifest_path), "--definition", str(definition_path),
                                  "--config", str(config_path), "--output", str(output), "--criterion-id", selected_criterion])
            produced = output.read_bytes()
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            reference = campaign.manifest["criteria"][selected_criterion]
            campaign.by_artifact[reference["ref"]] = produced
            reference["sha256"] = hashlib.sha256(produced).hexdigest()
            manifest_path.write_text(json.dumps(campaign.manifest))
            closure_output = root / "closure.json"
            environment = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "f" * 40, "ADP_DEVLAKE_WORKFLOW_SHA": "f" * 40,
                           "adp_source_revision": revision, "adp_definition_revision": campaign.manifest["definition_revision"],
                           "GITHUB_RUN_ID": "300", "GITHUB_RUN_ATTEMPT": "1", "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(campaign.bindings),
                           "ADP_DEVLAKE_PROVIDER_SELECTION": json.dumps(campaign.manifest["provider_selection"])}
            with patch.dict(os.environ, environment), patch.object(campaign.reader_module, "approved_reader", side_effect=reader), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(self.verify.main(["--phase", "closure", "--manifest", str(manifest_path),
                                                   "--plan", str(MAPPING), "--output", str(closure_output)]), 2)
            receipt = json.loads(closure_output.read_bytes())
            self.assertEqual(receipt["criteria"][selected_criterion]["outcome"], "pass")
            self.assertEqual((receipt["status"], receipt["required_passed"], receipt["required_not_run"]), ("incomplete", 1, 48))
            store = PrivateStore()
            pilot_revision = campaign.manifest["pilot"]["source_revision"]
            digest = closure_receipt.publish(store, root, "pilot-fixture", pilot_revision, closure_output, revision)
            with tempfile.TemporaryDirectory() as restarted:
                campaign.sealed_pilot(Path(restarted))
                restored, restored_digest = closure_receipt.verify(store, Path(restarted), "pilot-fixture", pilot_revision, revision)
            self.assertEqual(restored_digest, digest)
            self.assertEqual(restored, receipt)
            with self.assertRaises(ValueError):
                self.verify.native_closure_envelope(receipt, campaign.plan,
                                                    {**self.verify._pilot_pins(campaign.manifest), "dispatch_revision": "f" * 40},
                                                    "devlake-closure-300-1")
            for outcome in ("fail", "skipped", "not-run"):
                negative = {**json.loads(produced), "outcome": outcome,
                            "observations": {definition_key: {"status": "unavailable"}}}
                raw = json.dumps(negative, sort_keys=True).encode()
                campaign.by_artifact[reference["ref"]] = raw
                reference["sha256"] = hashlib.sha256(raw).hexdigest()
                negative_result = self.verify.closure_document(
                    campaign.manifest, campaign.plan,
                    reader(campaign.manifest, campaign.plan, campaign.bindings, phase="closure"))
                self.assertEqual(negative_result["criteria"][selected_criterion]["outcome"], outcome)
                self.assertEqual(negative_result["required_passed"], 0)
                self.assertEqual(negative_result["status"], "fail" if outcome == "fail" else "incomplete")
            for change in ({"observer": "controlled-scenario-runner"}, {"source_revision": "0" * 40}):
                altered = {**json.loads(produced), **change}
                raw = json.dumps(altered, sort_keys=True).encode()
                campaign.by_artifact[reference["ref"]] = raw
                reference["sha256"] = hashlib.sha256(raw).hexdigest()
                with self.subTest(change=change), self.assertRaises(ValueError):
                    self.verify.closure_document(campaign.manifest, campaign.plan,
                                                 reader(campaign.manifest, campaign.plan, campaign.bindings, phase="closure"))
            campaign.by_artifact[reference["ref"]] = produced
            reference["sha256"] = hashlib.sha256(produced).hexdigest()
            campaign.bindings[selected_criterion]["workflow"] = ".github/workflows/foreign.yml"

            def foreign_provider(path):
                raw = artifact_provider(path)
                if path == "repos/aws-e/adp/actions/runs/903":
                    document = json.loads(raw)
                    document["path"] = ".github/workflows/foreign.yml"
                    return json.dumps(document).encode()
                return raw

            foreign_reader = original_reader(campaign.manifest, campaign.plan, campaign.bindings, foreign_provider, phase="closure")
            with self.assertRaisesRegex(ValueError, "requires its protected native source workflow"):
                self.verify.closure_document(campaign.manifest, campaign.plan, foreign_reader)


if __name__ == "__main__":
    unittest.main()
