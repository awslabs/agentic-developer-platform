import copy
import datetime
import importlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_finalizer import FinalizerFixture


class CleanupFixture(FinalizerFixture):
    def setUp(self):
        super().setUp()
        self.artifacts = importlib.import_module("finalize_artifacts")
        replacement = mock.patch.object(self.artifacts, "finalize", self.finalize)
        replacement.start()
        self.addCleanup(replacement.stop)
        self.images = {"api": {self.revision + "-api": self.digest,
                               "previous-good": "sha256:" + "d" * 64}, "worker": {}}
        self.untagged = {"api": [], "worker": []}
        self.deletions = []
        self.interrupted = 0
        self.denied = 0
        self.wrong_inventory = False
        self.actor = mock.patch.dict(os.environ, {"GITHUB_ACTOR": "example-operator"})
        self.actor.start()
        self.addCleanup(self.actor.stop)

    def aws(self, label, service, operation, *arguments):
        if service != "ecr" or operation == "describe-repositories":
            return super().aws(label, service, operation, *arguments)
        self.calls.append((service, operation, arguments))
        component = arguments[arguments.index("--repository-name") + 1].split("/")[-1]
        tag = self.revision + "-" + component
        images = self.images[component]
        if operation == "batch-get-image":
            if tag not in images:
                return {"images": [], "failures": [{"imageId": {"imageTag": tag},
                                                    "failureCode": "ImageNotFound"}]}
            return {"images": [{"registryId": self.account, "repositoryName": "devlake-poc/" + component,
                                "imageId": {"imageTag": tag, "imageDigest": images[tag]}}], "failures": []}
        if operation == "list-images":
            if "tagStatus=UNTAGGED" in arguments:
                return {"imageIds": [{"imageDigest": value} for value in self.untagged[component]]}
            inventory = [{"imageTag": name, "imageDigest": digest} for name, digest in images.items()]
            if self.wrong_inventory and tag in images:
                inventory = [{"imageTag": name, "imageDigest": "sha256:" + "e" * 64 if name == tag else digest}
                             for name, digest in images.items()]
            return {"imageIds": inventory}
        if operation == "batch-delete-image":
            self.deletions.append((component, tag))
            if self.denied:
                self.denied -= 1
                raise ValueError("cleanup authority unavailable")
            digest = images.pop(tag)
            if self.interrupted:
                self.interrupted -= 1
                raise ValueError("upload or deletion response lost")
            return {"imageIds": [{"imageDigest": digest, "imageTag": tag}], "failures": []}
        raise AssertionError(operation)

    def add_worker(self):
        self.record["artifacts"]["worker"] = {
            "repository_uri": f"{self.account}.dkr.ecr.us-east-1.amazonaws.com/devlake-poc/worker",
            "digest": "sha256:" + "c" * 64,
            "tag": self.revision + "-worker", "state": "registered",
        }
        self.images["worker"][self.revision + "-worker"] = "sha256:" + "c" * 64


class ToolCleanupTest(CleanupFixture):
    def test_partial_tool_cleanup_precedes_image_retirement_and_resumes(self):
        import tool_sources

        namespace = "s14-" + self.pilot
        resources = [{"kind": "Deployment", "name": "s14-" + tool, "namespace": namespace}
                     for tool in tool_sources.TOOLS]
        resources.append({"kind": "Namespace", "name": namespace, "namespace": ""})
        config = {"pilot_id": self.pilot, "revision": self.revision,
                  "expires_at": self.record["expires_at"], "operator": self.record["operator"],
                  "account": self.account, "region": "us-east-1", "namespace": namespace,
                  "cluster_ref": "sha256:" + "f" * 64, "context": "selected-fixture",
                  "images": {tool: "registry.invalid/" + tool + "@sha256:" + character * 64
                             for tool, character in zip(tool_sources.TOOLS, "abc")},
                  "resources": resources, "bindings": {provider: None for provider in tool_sources.TOOLS + tool_sources.EXTERNAL}}
        capacity = {"cluster_ref": "sha256:" + "f" * 64, "context": "selected-fixture", "free_cpu": 2,
                    "free_gib": 8, "free_disk_gib": 20,
                    "observed_at": datetime.datetime.now(datetime.timezone.utc).isoformat()}
        intent = tool_sources.plan(config, self.record, capacity)
        self.record["tool_sources"] = intent
        objects = {}
        for resource in resources:
            metadata = {"name": resource["name"], "labels": {"adp.dev/pilot": self.pilot,
                        "adp.dev/revision": self.revision}}
            if resource["namespace"]:
                metadata["namespace"] = resource["namespace"]
            observed = {"kind": resource["kind"], "metadata": metadata}
            if resource["kind"] == "Deployment":
                observed["spec"] = {"template": {"spec": {"containers": [
                    {"image": intent["images"][resource["name"].removeprefix("s14-")]}]}}}
            objects[tool_sources.identity(intent, resource)] = observed
        outsider = [True]
        class Client:
            def inspect(self, resource):
                return objects.get(tool_sources.identity(intent, resource))
            def delete(self, resource):
                objects.pop(tool_sources.identity(intent, resource))
            def empty(self, name):
                if outsider:
                    raise ValueError("namespace contains unrelated resource")
        with mock.patch.object(tool_sources, "finalize", self.finalize), \
             mock.patch.object(tool_sources, "Kubernetes", return_value=Client()):
            with self.assertRaisesRegex(ValueError, "unrelated"):
                self.artifacts.run("manual", "abort")
            self.assertEqual(len(self.record["tool_sources"]["receipts"]), 3)
            self.assertEqual(self.deletions, [])
            self.assertNotIn("finalization_complete", self.record)
            outsider.clear()
            self.artifacts.run("manual", "abort")
        self.assertEqual(len(self.record["tool_sources"]["receipts"]), 4)
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(self.images["api"], {"previous-good": "sha256:" + "d" * 64})
        with mock.patch.object(tool_sources, "Kubernetes", side_effect=AssertionError("duplicate cleanup")):
            self.artifacts.run("manual", "abort")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])


class ArtifactRecoveryTest(CleanupFixture):
    def rejected_delete(self, label, service, operation, *arguments):
        if service == "ecr" and operation == "batch-delete-image":
            response = {"imageIds": [], "failures": [{
                "imageId": {"imageTag": self.revision + "-api"}, "failureCode": "KmsError",
                "failureReason": "private provider diagnostic must not enter the ledger"}]}
            return copy.deepcopy(getattr(self, "rejection_response", response))
        return self.aws(label, service, operation, *arguments)

    def test_native_rejection_survives_restart_and_independent_cleanup_observation(self):
        with mock.patch.object(self.finalize, "aws", self.rejected_delete):
            with self.assertRaises(ValueError):
                self.artifacts.run("manual", "failure")
        failures = self.record["artifacts"]["api"]["cleanup"].get("deletion_failures")
        self.assertIsNotNone(failures, "native deletion rejection was discarded")
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["failure_code"], "KmsError")
        self.assertEqual(failures[0]["attempt"], 1)
        self.assertNotIn("private provider diagnostic", str(self.record))
        self.assertNotIn("finalization_complete", self.record)
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "protected-fixture.json"
            state.write_text(json.dumps({"record": self.record, "images": self.images}))
            resumed = subprocess.run([sys.executable, "-c", textwrap.dedent("""
                import json
                import sys
                from pathlib import Path
                from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture
                fixture = CleanupFixture()
                fixture.setUp()
                try:
                    state = json.loads(Path(sys.argv[1]).read_text())
                    fixture.record, fixture.images = state["record"], state["images"]
                    fixture.artifacts.run("manual")
                    import infrastructure_source
                    observed = infrastructure_source.finalized_cleanup(
                        fixture.revision, read=fixture.finalize.get_registered,
                        inspect=fixture.artifacts.inspect_image)
                    print(json.dumps({"record": fixture.record, "observed": observed}))
                finally:
                    fixture.doCleanups()
                """), str(state)], capture_output=True, text=True, timeout=30,
                cwd=Path(__file__).resolve().parents[4])
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            restored = json.loads(resumed.stdout)
        self.record, observed = restored["record"], restored["observed"]
        recovery = observed["artifact_deletion_recovery"]
        self.assertEqual(recovery["recovered_components"], ["api"])
        self.assertEqual(recovery["failure_count"], 1)
        self.assertEqual(self.record["artifacts"]["api"]["cleanup"]["attempts"], 2)
        self.assertEqual(self.record["artifacts"]["api"]["cleanup"]["deletion_failures"], failures)
        self.assertEqual(importlib.import_module("shared_state_source").cleanup_outcome(observed), "not-run")

    def test_foreign_or_ambiguous_provider_response_cannot_supply_rejection_evidence(self):
        baseline = copy.deepcopy(self.record)
        valid = {"imageId": {"imageTag": self.revision + "-api"}, "failureCode": "KmsError"}
        for response in (
            {"imageIds": [], "failures": [{**valid, "imageId": {"imageTag": "foreign"}}]},
            {"imageIds": [], "failures": [{**valid, "imageId": {
                "imageTag": self.revision + "-api", "imageDigest": "sha256:" + "f" * 64}}]},
            {"imageIds": [], "failures": [{**valid, "failureCode": "ImageNotFound"}]},
            {"imageIds": [], "failures": [{**valid, "failureCode": []}]},
            {"imageIds": [], "failures": [valid, valid]},
            {"imageIds": [{"imageTag": self.revision + "-api"}], "failures": [valid]},
        ):
            with self.subTest(response=response):
                self.record = copy.deepcopy(baseline)
                self.rejection_response = response
                with mock.patch.object(self.finalize, "aws", self.rejected_delete), self.assertRaises(ValueError):
                    self.artifacts.run("manual", "failure")
                self.assertNotIn("deletion_failures", self.record["artifacts"]["api"]["cleanup"])
                self.assertNotIn("finalization_complete", self.record)

    def test_rejection_requires_independent_present_image_readback(self):
        def vanished(label, service, operation, *arguments):
            response = self.rejected_delete(label, service, operation, *arguments)
            if service == "ecr" and operation == "batch-delete-image":
                self.images["api"].pop(self.revision + "-api")
            return response

        with mock.patch.object(self.finalize, "aws", vanished), self.assertRaisesRegex(ValueError, "readback"):
            self.artifacts.run("manual", "failure")
        self.assertNotIn("deletion_failures", self.record["artifacts"]["api"]["cleanup"])
        self.artifacts.run("manual")
        source = importlib.import_module("infrastructure_source")
        observed = source.finalized_cleanup(self.revision, read=self.finalize.get_registered,
                                           inspect=self.artifacts.inspect_image)
        self.assertNotIn("artifact_deletion_recovery", observed)

    def test_manifest_reference_rejection_with_exact_digest_is_recorded(self):
        self.rejection_response = {"imageIds": [], "failures": [{
            "imageId": {"imageTag": self.revision + "-api", "imageDigest": self.digest},
            "failureCode": "ImageReferencedByManifestList"}]}
        with mock.patch.object(self.finalize, "aws", self.rejected_delete), self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        failures = self.record["artifacts"]["api"]["cleanup"]["deletion_failures"]
        self.assertEqual(failures[0]["failure_code"], "ImageReferencedByManifestList")
        self.assertEqual(failures[0]["digest"], self.digest)

    def test_failure_identity_and_chronology_are_revalidated_before_resume(self):
        with mock.patch.object(self.finalize, "aws", self.rejected_delete), self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        baseline = copy.deepcopy(self.record)
        for field, value in (("pilot_id", "foreign"), ("component", "worker"), ("tag", "foreign"),
                             ("digest", "sha256:" + "f" * 64), ("attempt", 0), ("attempt", True),
                             ("attempt", 2), ("verified_at", "2000-01-01T00:00:00Z"),
                             ("verified_at", "2099-01-01T00:00:00Z"), ("failure_code", "invented"),
                             ("checks", ["batch-delete-image"])):
            with self.subTest(field=field, value=value):
                self.record = copy.deepcopy(baseline)
                self.record["artifacts"]["api"]["cleanup"]["deletion_failures"][0][field] = value
                with self.assertRaisesRegex(ValueError, "deletion failure"):
                    self.artifacts.run("manual")
                self.assertEqual(self.deletions, [])
        for value in (None, [], [baseline["artifacts"]["api"]["cleanup"]["deletion_failures"][0]] * 2):
            self.record = copy.deepcopy(baseline)
            self.record["artifacts"]["api"]["cleanup"]["deletion_failures"] = value
            with self.assertRaisesRegex(ValueError, "deletion failure"):
                self.artifacts.run("manual")

    def test_multiple_rejections_remain_bounded_and_require_later_recovery(self):
        for attempt in (1, 2):
            with mock.patch.object(self.finalize, "aws", self.rejected_delete), self.assertRaises(ValueError):
                self.artifacts.run("manual", "failure" if attempt == 1 else "probe")
        self.artifacts.run("manual")
        source = importlib.import_module("infrastructure_source")
        observed = source.finalized_cleanup(self.revision, read=self.finalize.get_registered,
                                           inspect=self.artifacts.inspect_image)
        self.assertEqual(observed["artifact_deletion_recovery"]["failure_count"], 2)
        self.record["artifacts"]["api"]["cleanup"]["attempts"] = 2
        with self.assertRaisesRegex(ValueError, "later verified cleanup"):
            source.finalized_cleanup(self.revision, read=self.finalize.get_registered,
                                     inspect=self.artifacts.inspect_image)

    def test_failure_record_lost_acknowledgement_does_not_duplicate_rejection(self):
        original_save = self.finalize.save

        def lost_ack(scope, previous, record):
            original_save(scope, previous, record)
            if record["artifacts"]["api"].get("cleanup", {}).get("deletion_failures"):
                raise ValueError("failure checkpoint acknowledgement lost")

        with mock.patch.object(self.finalize, "save", side_effect=lost_ack), \
                mock.patch.object(self.finalize, "aws", self.rejected_delete), \
                self.assertRaisesRegex(ValueError, "acknowledgement lost"):
            self.artifacts.run("manual", "failure")
        self.record = copy.deepcopy(self.record)
        self.artifacts.run("manual")
        self.assertEqual(len(self.record["artifacts"]["api"]["cleanup"]["deletion_failures"]), 1)
        self.assertEqual(len(self.deletions), 1)

    def test_optional_intent_fences_abort_before_image_cleanup(self):
        from intent_ledger import connectors

        self.record["optional_resources"] = {"connectors": connectors({
            "environment": "dev", "aws_account_id": self.account, "aws_region": "us-east-1"},
            self.uri + "@" + self.digest)}
        for attempt in range(2):
            with self.assertRaisesRegex(ValueError, "optional resource cleanup requires"):
                self.artifacts.run("manual", "abort" if attempt == 0 else "probe")
        self.assertEqual(self.record["finalization_requested"]["reason"], "abort")
        self.assertEqual(self.deletions, [])
        self.assertNotIn("receipt", self.record["artifacts"]["api"])
        self.assertNotIn("finalization_complete", self.record)

    def test_optional_intent_fences_scheduled_expiry_before_image_cleanup(self):
        from intent_ledger import connectors

        self.record["optional_resources"] = {"connectors": connectors({
            "environment": "dev", "aws_account_id": self.account, "aws_region": "us-east-1"},
            self.uri + "@" + self.digest)}
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) -
                                      datetime.timedelta(seconds=30)).isoformat()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            with self.assertRaisesRegex(ValueError, "optional resource cleanup requires"):
                self.artifacts.run("scheduled")
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_complete", self.record)

    def test_abort_deletes_only_owned_tag_and_keeps_approved_hold(self):
        self.add_worker()
        self.artifacts.run("manual", "hold", "worker")
        self.assertEqual(self.record["artifacts"]["worker"]["hold"]["operator"], "example-operator")
        self.artifacts.run("manual", "abort")
        self.assertEqual(self.record["finalization_requested"]["reason"], "abort")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.assertEqual(self.images["api"], {"previous-good": "sha256:" + "d" * 64})
        self.assertIn(self.revision + "-worker", self.images["worker"])
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertEqual(self.record["artifacts"]["worker"]["receipt"]["outcome"], "retained")
        self.assertIn("held artifacts", self.record["finalization_complete"]["remaining_cost"])
        self.role = "publisher-role"
        with self.assertRaisesRegex(ValueError, "terminal pilot"):
            self.finalize.preflight(self.uri, self.digest, "api")

    def test_failure_finalization_stays_reachable_without_campaign_observation_batch(self):
        from pathlib import Path

        self.assertFalse((Path(self.temporary.name) / "window-01.json").exists())
        self.artifacts.run("manual", "failure")
        self.assertEqual(self.record["finalization_requested"]["reason"], "failure")
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.assertEqual(self.images["api"], {"previous-good": "sha256:" + "d" * 64})
        self.artifacts.run("manual", "failure")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])

    def test_missing_held_image_and_forged_receipt_remain_incomplete(self):
        self.add_worker()
        self.artifacts.run("manual", "hold", "worker")
        self.images["worker"].clear()
        with self.assertRaisesRegex(ValueError, "held image is missing"):
            self.artifacts.run("manual", "abort")
        self.assertNotIn("receipt", self.record["artifacts"]["worker"])
        self.assertNotIn("finalization_complete", self.record)
        self.assertEqual(self.record["artifacts"]["worker"]["state"], "held")
        self.record["artifacts"]["api"]["receipt"]["digest"] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ValueError, "cleanup receipt differs"):
            self.finalize.get_registered("finalizer", allow_expired=True)

    def test_scheduled_expiry_reconciles_without_operator_action(self):
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) -
                                      datetime.timedelta(seconds=30)).isoformat()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            self.artifacts.run("scheduled")
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(self.images["api"]["previous-good"], "sha256:" + "d" * 64)

    def test_late_scheduler_cleanup_escalates_and_operator_acknowledges(self):
        self.record["expires_at"] = "2000-01-01T00:00:00Z"
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            with self.assertRaisesRegex(ValueError, "scheduler missed"):
                self.artifacts.run("scheduled")
        self.assertIn("finalization_complete", self.record)
        self.assertGreater(self.record["finalization_requested"]["scheduler_delay_seconds"], 3600)
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.artifacts.run("manual")
        self.assertIn("operator_acknowledged_at", self.record["finalization_requested"])
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            self.artifacts.run("scheduled")
        self.assertEqual(len(self.deletions), 1)

    def test_resume_after_deadline_requires_registered_operator(self):
        self.record["finalization_requested"] = {"reason": "failure", "at": "2000-01-01T00:00:00Z"}
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            with self.assertRaisesRegex(ValueError, "registered operator must resume manually"):
                self.artifacts.run("scheduled")
        self.artifacts.run("manual")
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")

    def test_lost_delete_response_retries_exact_intent_without_second_delete(self):
        self.interrupted = 1
        with self.assertRaisesRegex(ValueError, "response lost"):
            self.artifacts.run("manual", "failure")
        artifact = self.record["artifacts"]["api"]
        self.assertNotIn("receipt", artifact)
        self.assertNotIn("finalization_complete", self.record)
        self.assertEqual(artifact["cleanup"]["attempts"], 1)
        self.assertIsNone(artifact["cleanup"]["lease"])
        self.artifacts.run("manual")
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.assertEqual(artifact["cleanup"]["attempts"], 1)
        self.assertEqual(self.record["artifacts"]["api"]["cleanup"]["attempts"], 2)
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertNotIn("deletion_failures", self.record["artifacts"]["api"]["cleanup"])
        self.assertEqual(self.images["api"]["previous-good"], "sha256:" + "d" * 64)

    def test_wrong_digest_and_failed_cleanup_stop_at_bounded_retry(self):
        self.images["api"][self.revision + "-api"] = "sha256:" + "f" * 64
        for attempt in range(3):
            with self.assertRaisesRegex(ValueError, "not the registered artifact"):
                self.artifacts.run("manual", "abort" if attempt == 0 else "probe")
        before = len(self.calls)
        with self.assertRaisesRegex(ValueError, "retry limit reached"):
            self.artifacts.run("manual")
        self.assertEqual(len([call for call in self.calls[before:] if call[0] == "ecr"]), 0)
        self.assertEqual(self.record["artifacts"]["api"]["cleanup"]["attempts"], 3)
        self.assertNotIn("receipt", self.record["artifacts"]["api"])
        self.assertNotIn("finalization_complete", self.record)
        self.assertEqual(self.deletions, [])

    def test_lease_and_readback_failure_never_claim_cleanup(self):
        self.record["finalization_requested"] = {"reason": "abort", "at": "2026-01-01T00:00:00Z"}
        self.record["artifacts"]["api"]["cleanup"] = {
            "attempts": 1, "lease": {"id": "other", "expires_at": "2099-01-01T00:00:00Z"}}
        with self.assertRaisesRegex(ValueError, "another finalizer"):
            self.artifacts.run("manual")
        self.assertEqual(self.deletions, [])
        self.record["artifacts"]["api"]["cleanup"]["lease"]["expires_at"] = "2000-01-01T00:00:00Z"
        self.wrong_inventory = True
        with self.assertRaisesRegex(ValueError, "independent ECR image readback"):
            self.artifacts.run("manual")
        self.assertEqual(self.deletions, [])
        self.assertNotIn("receipt", self.record["artifacts"]["api"])

    def test_only_registered_operator_can_request_failure_or_hold(self):
        with mock.patch.dict(os.environ, {"GITHUB_ACTOR": "other-operator"}):
            for action in ("failure", "hold"):
                with self.assertRaisesRegex(ValueError, "registered operator"):
                    self.artifacts.run("manual", action, "api" if action == "hold" else None)
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}):
            with self.assertRaisesRegex(ValueError, "scheduler can only"):
                self.artifacts.run("scheduled", "abort")
        self.assertNotIn("finalization_requested", self.record)
        self.assertEqual(self.deletions, [])

    def test_schedule_before_expiry_uses_probe_without_deleting(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler"}):
            self.artifacts.run("scheduled")
        self.assertIn("scheduled", self.record["probes"])
        self.assertNotIn("finalization_requested", self.record)
        self.assertEqual(self.deletions, [])
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) +
                                      datetime.timedelta(minutes=30)).isoformat()
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}):
            self.artifacts.run("scheduled")
        self.assertNotIn("finalization_requested", self.record)
