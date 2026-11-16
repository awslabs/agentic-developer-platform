"""Real controlled Gateway observations reach both original campaign consumers."""

import copy
import hashlib
import io
import json
import subprocess
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "modules/insights/poc/devlake"))
import policy_realm_oracle as oracle
import policy_realm_source as source
import source_reader
import verify_campaign
from modules.insights.tests.devlake_poc import test_closure_campaign as closure_tests


class PolicyRealmSourceTests(unittest.TestCase):
    criterion_id = "S12-AC-02"

    @classmethod
    def setUpClass(cls):
        cls.observed = source.collect(cls.criterion_id)

    def setUp(self):
        self.closure = closure_tests.ClosureReceiptTests()
        self.closure.setUp()
        self.addCleanup(self.closure.doCleanups)
        self.manifest, self.plan = self.closure.manifest, self.closure.plan
        self.row = verify_campaign.required_pilot_criteria(self.plan)[self.criterion_id]
        self.receipt = source.observe(self.manifest, self.plan, lambda: copy.deepcopy(self.observed), criterion_id=self.criterion_id)
        self.reference = self.manifest["criteria"][self.criterion_id]
        self.install(self.receipt)

    def install(self, receipt):
        self.raw = json.dumps(receipt, sort_keys=True).encode()
        self.reference["sha256"] = hashlib.sha256(self.raw).hexdigest()
        self.closure.bindings[self.criterion_id] = {
            "workflow": ".github/workflows/devlake-poc-policy-realm-source.yml", "job": "observe",
            "artifact": "devlake-policy-" + self.criterion_id + "-{run_id}-{run_attempt}", "dispatch_revision": "c" * 40,
        }

    def request(self, path):
        prefix = "repos/aws-e/adp/actions/"
        binding = self.closure.bindings[self.criterion_id]
        if path == prefix + "artifacts/" + self.reference["ref"] + "/zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("observation.json", self.raw)
            return archive.getvalue()
        if path == prefix + "artifacts/" + self.reference["ref"]:
            document = {"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                        "name": binding["artifact"].format(run_id=903, run_attempt=1)}
        elif path == prefix + "runs/903":
            document = {"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                        "event": "workflow_dispatch", "conclusion": "success", "path": binding["workflow"]}
        elif path == prefix + "runs/903/attempts/1/jobs?per_page=100":
            document = {"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                     "run_id": 903, "runner_name": "controlled-runner"}]}
        else:
            return self.closure.github(path)
        return json.dumps(document).encode()

    def test_raw_route_proof_passes_only_its_controlled_criterion_in_both_consumers(self):
        reader = source_reader.approved_reader(self.manifest, self.plan, self.closure.bindings,
                                               self.request, phase="closure")
        closure = verify_campaign.closure_document(self.manifest, self.plan, reader)
        self.assertEqual(closure["criteria"][self.criterion_id]["outcome"], "pass")
        self.assertEqual((closure["status"], closure["required_passed"], closure["required_not_run"]),
                         ("incomplete", 1, 48))
        bindings = {key: value for key, value in self.closure.bindings.items() if not key.startswith("S08-")}
        reader = source_reader.approved_reader(self.manifest, self.plan, bindings, self.request)
        pilot = verify_campaign.pilot_document(self.manifest, self.plan, reader)
        self.assertEqual((pilot["required_passed"], pilot["required_not_run"]), (1, 45))
        self.assertEqual(self.receipt["observations"]["scope"], "controlled-authority-route-measurement")

    def test_widened_wrong_or_incomplete_observations_fail_after_republication(self):
        changes = (
            lambda result: result["responses"]["private"]["body"]["policy_envelope"]["required_policies"].pop(),
            lambda result: result["responses"]["private"]["body"]["destinations"].update(raw="shared-one/raw/"),
            lambda result: result["responses"]["false_shared"].update(status=200),
            lambda result: result["responses"]["unknown_root"]["body"].update(destinations={}),
            lambda result: result["responses"].pop("private_dependency_derive"),
            lambda result: result["identities"]["ci"].update(record_revision="new-revision"),
            lambda result: result["registry"]["dependencies"].pop(),
            lambda result: result["registry"]["cells"][0].update(object_prefix="private-same/"),
        )
        for change in changes:
            receipt = copy.deepcopy(self.receipt)
            change(receipt["observations"]["route_observations"])
            self.install(receipt)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "policy-realm"):
                verify_campaign._criterion_document(self.manifest, {self.criterion_id: self.row},
                                                     lambda _: self.raw, "pilot")

    def test_successful_unrelated_workflow_cannot_supply_policy_proof(self):
        self.closure.bindings[self.criterion_id]["workflow"] = ".github/workflows/unrelated.yml"
        reader = source_reader.approved_reader(self.manifest, self.plan, self.closure.bindings,
                                               self.request, phase="closure")
        with self.assertRaisesRegex(ValueError, "protected controlled source"):
            reader(self.reference["ref"])

    def test_wrong_revision_scope_and_pytest_status_cannot_replace_observations(self):
        for change in (
            lambda result: result.update(source_revision="f" * 40),
            lambda result: result["observations"].update(scope="live-provider-acceptance"),
            lambda result: result.update(observations={"scope": oracle.SCOPE, "route_observations": {"pytest": "pass"}}),
        ):
            receipt = copy.deepcopy(self.receipt)
            change(receipt)
            self.install(receipt)
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify_campaign._criterion_document(self.manifest, {self.criterion_id: self.row}, lambda _: self.raw, "pilot")

    def test_successful_process_without_observations_is_not_proof(self):
        with mock.patch.object(source.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"1 passed")), \
                self.assertRaisesRegex(ValueError, "complete observations"):
            source.collect(self.criterion_id)


class ContextAuthoritySourceTests(PolicyRealmSourceTests):
    criterion_id = "S12-AC-01"

    def consume(self, phase):
        bindings = {key: value for key, value in self.closure.bindings.items()
                    if phase == "closure" or not key.startswith("S08-")}
        reader = source_reader.approved_reader(self.manifest, self.plan, bindings, self.request, phase=phase)
        consumer = verify_campaign.closure_document if phase == "closure" else verify_campaign.pilot_document
        return consumer(self.manifest, self.plan, reader)

    def test_widened_wrong_or_incomplete_observations_fail_after_republication(self):
        changes = (
            lambda result: result["responses"]["same_read"]["body"]["destination"].update(database_ref="db-one"),
            lambda result: result["responses"]["other_read"]["body"].update(tenant_id=result["scopes"]["one"]["identity"]["tenant_id"]),
            lambda result: result["responses"]["forged_provenance"].update(status=201),
            lambda result: result["responses"]["foreign_handle"]["body"]["detail"].update(handle="foreign-handle"),
            lambda result: result["responses"].pop("stale_attempt"),
            lambda result: result["registry"]["work"][0].update(lease_owner="expired-attempt"),
            lambda result: result["registry"]["contexts"].append(dict(result["registry"]["contexts"][0])),
            lambda result: result["registry"]["delegations"][0].update(service_id="unregistered"),
            lambda result: result.update(registry_lookups=[]),
            lambda result: result["registry"]["remaining_work"].append("run-one"),
        )
        for change in changes:
            receipt = copy.deepcopy(self.receipt)
            change(receipt["observations"]["route_observations"])
            self.install(receipt)
            for phase in ("pilot", "closure"):
                with self.subTest(change=change, phase=phase), self.assertRaisesRegex(ValueError, "context-authority"):
                    self.consume(phase)

    def test_original_outcomes_and_criterion_boundaries_remain_explicit(self):
        for outcome in ("fail", "skipped", "not-run"):
            self.install({**self.receipt, "outcome": outcome})
            for phase in ("pilot", "closure"):
                with self.subTest(outcome=outcome, phase=phase):
                    result = self.consume(phase)
                    self.assertEqual(result["criteria"][self.criterion_id]["outcome"], outcome)
                    self.assertEqual(result["required_passed"], 0)
        changed = copy.deepcopy(self.receipt)
        changed.update(criterion_id="S12-AC-02", scenario_id="SCN-02", evidence_ref=oracle.REFERENCE)
        self.install(changed)
        for phase in ("pilot", "closure"):
            with self.subTest(phase=phase), self.assertRaisesRegex(ValueError, "provenance"):
                self.consume(phase)


class RevocationReplaySourceTests(ContextAuthoritySourceTests):
    criterion_id = "S12-AC-03"

    def test_widened_wrong_or_incomplete_observations_fail_after_republication(self):
        changes = (
            lambda result: result["transitions"].pop("source"),
            lambda result: result["transitions"]["module"]["disabled"]["owned"]["context"].update(revoked_at=None),
            lambda result: result["transitions"]["module"]["after"]["owned"]["work"].update(state="running"),
            lambda result: result["transitions"]["module"]["after"]["owned"]["context"].update(module_generation=3),
            lambda result: result["transitions"]["module"]["responses"]["disable"]["body"].update(generation=1),
            lambda result: result["transitions"]["source"]["after"]["owned"]["binding"].update(status="healthy"),
            lambda result: result["transitions"]["membership"]["after"]["owned"].update(membership=True),
            lambda result: result["transitions"]["cell"]["responses"]["foreign_after_replay"]["body"].update(handle="another-cell-handle"),
            lambda result: result["transitions"]["cell"]["responses"]["cross_cell_handle"].update(status=200),
            lambda result: result["transitions"]["cell"]["responses"]["expired_read"].update(status=200),
            lambda result: result["transitions"]["module"]["migration"]["after"].update(
                unique_keys=[["tenant_id", "consumer", "operation_id", "attempt_id"]]),
            lambda result: result["transitions"]["cell"]["after"]["owned"]["context"].update(created_at="2000-01-01T00:00:00+00:00"),
        )
        for change in changes:
            receipt = copy.deepcopy(self.receipt)
            change(receipt["observations"]["route_observations"])
            self.install(receipt)
            for phase in ("pilot", "closure"):
                with self.subTest(change=change, phase=phase), self.assertRaisesRegex(ValueError, "revocation-replay"):
                    self.consume(phase)


if __name__ == "__main__":
    unittest.main()
