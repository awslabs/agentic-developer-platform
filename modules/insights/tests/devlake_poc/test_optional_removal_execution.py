"""Native execution readback for durable optional-resource deletion attempts."""

import copy
import datetime
import hashlib
import importlib
import json
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_optional_resource_cleanup import ResourceFixture, cleanup


class OptionalRemovalExecutionTests(ResourceFixture, unittest.TestCase):
    def setUp(self):
        self.setup_resources()
        self.finalizer_revision = "b" * 40
        self.responses = {}

    def context(self, run_id="101", mode="manual"):
        return {"repository": "aws-e/adp", "workflow": ".github/workflows/insights-poc-finalize.yml",
                "job": "probe", "source_revision": self.finalizer_revision, "dispatch_revision": "c" * 40,
                "run_id": run_id, "run_attempt": "1", "mode": mode, "actor": "example-operator"}

    def retire(self, execution=None):
        return cleanup.retire(self.scope, self.intent, self.selection, self.store, "pilot", "a" * 40,
                              self.provider, self.read_state, self.aws, lambda: self.now, execution=execution)

    def record(self, receipt):
        return {"pilot_id": "devlake-" + self.finalizer_revision, "finalizer_revision": self.finalizer_revision,
                "campaign": {"campaign_id": "pilot", "source_revision": "a" * 40},
                "optional_resources": {"connectors": self.intent}, "optional_cleanup": [receipt]}

    def native_records(self):
        for key, raw in self.store.objects.items():
            attempt = json.loads(raw)
            if "execution" not in attempt:
                continue
            context = attempt["execution"]
            started = cleanup.finalizer_execution.instant(attempt["at"]) - datetime.timedelta(seconds=1)
            finished = self.now + datetime.timedelta(seconds=1)
            base = f"repos/aws-e/adp/actions/runs/{context['run_id']}/attempts/{context['run_attempt']}"
            self.responses[base] = {
                "id": int(context["run_id"]), "run_attempt": int(context["run_attempt"]),
                "head_sha": context["dispatch_revision"], "status": "completed",
                "repository": {"full_name": "aws-e/adp"}, "actor": {"login": context["actor"]},
                "event": "schedule" if context["mode"] == "scheduled" else "workflow_dispatch",
                "path": context["workflow"] + "@refs/heads/main"}
            self.responses[base + "/jobs?per_page=100"] = {"total_count": 1, "jobs": [{
                "id": int(context["run_id"]) + 1000, "run_id": int(context["run_id"]),
                "head_sha": context["dispatch_revision"], "status": "completed", "name": context["job"],
                "conclusion": "success", "runner_name": "controlled-runner", "started_at": started.isoformat(),
                "completed_at": finished.isoformat()}]}

    def native_read(self, path):
        self.assertIn(path, self.responses)
        return json.dumps(self.responses[path], sort_keys=True).encode()

    def observe(self, receipt, request=None):
        return cleanup.observe_execution(self.store, self.record(receipt), [receipt],
                                         request=request or self.native_read,
                                         clock=lambda: self.now + datetime.timedelta(seconds=2))

    def test_recorded_removals_are_independently_attributed_without_claiming_closure(self):
        receipt = self.retire(self.context())
        self.native_records()
        proof = self.observe(receipt)
        self.assertEqual(proof["status"], "complete")
        self.assertEqual(proof["verified_attempts"], receipt["removal_history"]["attempts"])
        self.assertGreater(proof["verified_attempts"], 0)
        self.assertEqual((proof["missing_attempts"], proof["unknown_attempts"]), (0, 0))
        self.assertEqual(proof["source_revision"], self.finalizer_revision)
        self.assertNotEqual(proof["source_revision"], receipt["source_revision"])
        measured = {"scope": "registered-artifacts-only", "states": {"api": "absent"},
                    "pilot_id": "devlake-" + self.finalizer_revision,
                    "optional_owned_resources": {"count": 1}, "optional_removal_execution": proof,
                    "optional_removal_recovery": {"scope": "independent-optional-removal-history",
                                                  "histories": {receipt["intent_sha256"]: receipt["removal_history"]}}}
        source = importlib.import_module("infrastructure_source")
        consumer = importlib.import_module("verify_campaign")
        mapping_path = Path(__file__).resolve().parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
        raw = mapping_path.read_bytes()
        manifest = {"source_revision": self.finalizer_revision, "definition_revision": "d" * 40,
                    "run_id": "123", "run_attempt": "1", "component_digests": {name: "e" * 64 for name in consumer.COMPONENTS},
                    "acceptance_mapping_sha256": hashlib.sha256(raw).hexdigest()}
        measurement = {**consumer._pilot_pins(manifest), "scope": "live-source-measurement", "phase": "finalized",
                       "observations": {"cleanup": measured}}
        criterion = source.cleanup_criterion(manifest, measurement)
        encoded = json.dumps(criterion).encode()
        manifest["criteria"] = {"S08-AC-03": {"ref": "cleanup", "sha256": hashlib.sha256(encoded).hexdigest()}}
        row = consumer.required_closure_criteria(json.loads(raw))["S08-AC-03"]
        result = consumer._criterion_document(manifest, {"S08-AC-03": row}, lambda reference: encoded, "closure", measurement)
        self.assertEqual(result["criteria"]["S08-AC-03"]["outcome"], "not-run")
        count = len(self.deletions)
        self.assertEqual(self.retire(self.context("102", "scheduled")), receipt)
        self.assertEqual(len(self.deletions), count)
        self.assertEqual(self.observe(receipt), proof)

    def test_failure_and_retry_provenance_survive_a_new_interpreter(self):
        self.denied = True
        with self.assertRaisesRegex(ValueError, "remains present"):
            self.retire(self.context())
        snapshot = {"objects": [[list(key), raw.decode()] for key, raw in self.store.objects.items()],
                    "now": (self.now + datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)).isoformat()}
        script = """import datetime, json, sys
from modules.insights.tests.devlake_poc.test_optional_removal_execution import OptionalRemovalExecutionTests
snapshot = json.load(sys.stdin)
fixture = OptionalRemovalExecutionTests('runTest')
fixture.setUp()
fixture.now = datetime.datetime.fromisoformat(snapshot['now'])
fixture.store.objects = {tuple(key): raw.encode() for key, raw in snapshot['objects']}
receipt = fixture.retire(fixture.context('102', 'scheduled'))
fixture.native_records()
print(json.dumps({'receipt': receipt, 'execution': fixture.observe(receipt)}))
"""
        result = subprocess.run([sys.executable, "-c", script], input=json.dumps(snapshot), text=True,
                                capture_output=True, check=True, timeout=30, cwd=Path(__file__).resolve().parents[4])
        observed = json.loads(result.stdout)
        self.assertEqual(observed["execution"]["modes"], ["manual", "scheduled"])
        self.assertEqual(observed["execution"]["status"], "complete")
        self.assertEqual(observed["receipt"]["removal_history"]["recovered_resources"], 1)

    def test_legacy_attempts_remain_unattributed(self):
        receipt = self.retire()
        proof = self.observe(receipt, mock.Mock(side_effect=AssertionError("no invented native execution")))
        self.assertEqual(proof["status"], "incomplete")
        self.assertEqual(proof["missing_attempts"], receipt["removal_history"]["attempts"])
        self.assertEqual(proof["verified_attempts"], 0)

    def test_lost_provider_acknowledgement_retains_verified_absence(self):
        self.lost_ack = self.store.lost_ack = True
        receipt = self.retire(self.context())
        self.native_records()
        proof = self.observe(receipt)
        self.assertEqual((proof["status"], proof["unknown_attempts"]), ("complete", 0))
        self.assertEqual(receipt["removal_history"]["failed_attempts"], 0)

    def test_missing_observation_remains_unknown_after_restart(self):
        save = cleanup.workload_cleanup._save

        def interrupted(store, campaign_id, revision, stage, value):
            if stage.endswith("-observation"):
                raise OSError("interrupted before readback publication")
            return save(store, campaign_id, revision, stage, value)

        with mock.patch.object(cleanup.workload_cleanup, "_save", side_effect=interrupted), self.assertRaises(OSError):
            self.retire(self.context())
        self.now += datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)
        receipt = self.retire(self.context("102"))
        self.native_records()
        proof = self.observe(receipt)
        self.assertEqual((proof["status"], proof["unknown_attempts"]), ("incomplete", 1))

    def test_foreign_unfinished_or_changed_native_jobs_are_refused(self):
        receipt = self.retire(self.context())
        self.native_records()
        baseline = copy.deepcopy(self.responses)
        run = "repos/aws-e/adp/actions/runs/101/attempts/1"
        for field, value in (("head_sha", "f" * 40), ("status", "in_progress"), ("event", "push"),
                             ("run_attempt", 2), ("repository", {"full_name": "foreign/repository"})):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "native finalizer workflow"):
                self.responses = copy.deepcopy(baseline)
                self.responses[run][field] = value
                self.observe(receipt)
        self.responses = copy.deepcopy(baseline)
        self.responses[run + "/jobs?per_page=100"]["jobs"][0]["conclusion"] = "skipped"
        with self.assertRaisesRegex(ValueError, "native finalizer job"):
            self.observe(receipt)
        self.responses = copy.deepcopy(baseline)
        calls = {}

        def changing(path):
            calls[path] = calls.get(path, 0) + 1
            if calls[path] == 2:
                self.responses[path]["changed"] = True
            return self.native_read(path)

        with self.assertRaisesRegex(ValueError, "changed during readback"):
            self.observe(receipt, changing)

    def test_execution_identity_must_match_finalizer_not_campaign_revision(self):
        receipt = self.retire({**self.context(), "source_revision": "a" * 40})
        with self.assertRaisesRegex(ValueError, "execution identity"), mock.patch.object(
                cleanup.finalizer_execution, "native_job", side_effect=AssertionError("reject before native read")):
            self.observe(receipt)

    def test_changed_private_execution_cannot_reuse_sealed_receipt(self):
        receipt = self.retire(self.context())
        key = next(key for key, raw in self.store.objects.items() if "execution" in json.loads(raw))
        changed = json.loads(self.store.objects[key])
        changed["execution"]["run_id"] = "999"
        self.store.objects[key] = cleanup.workload_cleanup._bytes(changed)
        with self.assertRaisesRegex(ValueError, "observation differs from its attempt"):
            self.observe(receipt)

    def test_invalid_execution_context_refuses_before_effects(self):
        with self.assertRaisesRegex(ValueError, "execution identity"):
            self.retire({**self.context(), "repository": "foreign/repository"})
        self.assertEqual(self.deletions, [])
        self.assertEqual(self.store.objects, {})

    def test_missing_history_or_forged_counters_cannot_claim_verified_execution(self):
        receipt = self.retire(self.context())
        self.native_records()
        proof = self.observe(receipt)
        measured = {"pilot_id": "devlake-" + self.finalizer_revision, "optional_owned_resources": {"count": 1},
                    "optional_removal_execution": proof, "optional_removal_recovery": {
                        "scope": "independent-optional-removal-history",
                        "histories": {receipt["intent_sha256"]: receipt["removal_history"]}}}
        for field, value in (("verified_attempts", 0), ("missing_attempts", 1), ("unknown_attempts", 1),
                             ("missing_histories", 1), ("history_sha256", "0" * 64), ("modes", []),
                             ("source_revision", "a" * 40)):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "optional removal execution"):
                changed = copy.deepcopy(measured)
                changed["optional_removal_execution"][field] = value
                cleanup.validate_recovery_measurement(changed)
        measured.pop("optional_removal_recovery")
        with self.assertRaisesRegex(ValueError, "optional removal execution"):
            cleanup.validate_recovery_measurement(measured)


if __name__ == "__main__":
    unittest.main()
