"""Accepted retention through native transports, cleanup and independent readback."""

import base64
import copy
import datetime
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc import (
    test_evaluation_contract_source as evaluation_tests,
)
from modules.insights.tests.devlake_poc import (
    test_optional_resource_cleanup as resource_tests,
)
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore

cleanup = resource_tests.cleanup
retention = cleanup.optional_retention
measurement_plan = retention.measurement_plan


def collection_intent(image="registry.example.test/worker@sha256:" + "a" * 64, account="000000000000"):
    config = {"aws_account_id": account, "aws_region": "us-east-1", "environment": "dev",
              "cell_id": "fixture", "existing_db_resource_id": "db-FIXTURE", "database_name": "retained",
              "ca_configmap_name": "database-ca"}
    return cleanup.intent_ledger.collection(config, {**config, "worker_image": image, "schema_manifest_sha256": "c" * 64})


class RetentionTests(unittest.TestCase):
    def setUp(self):
        self.resource = resource_tests.OptionalResourceTests("runTest")
        self.resource.setup_resources(collection_intent())
        self.native = evaluation_tests.EvaluationContractSourceTests("runTest")
        self.native.setUp()
        self.addCleanup(self.native.doCleanups)
        self.now = self.resource.now
        self.native.moment = self.now
        self.campaign_id = "pilot"
        self.revision = "a" * 40
        self.configure()

    def configure(self):
        self.native.manifest["campaign_id"] = self.campaign_id
        binding = self.native.plans[0]["plan_document"]["devlake_evaluation_contract"]
        binding["campaign_id"] = self.campaign_id
        self.namespace = {field: self.resource.objects["kubernetes_namespace"]["metadata"][field] for field in ("name", "uid")}
        self.ca = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {
            "name": "database-ca", "namespace": self.namespace["name"],
            "uid": "22222222-2222-2222-2222-222222222222"}, "data": {"ca.pem": "controlled-ca"}}
        self.resource.extra_objects = [{"resource": "configmaps", "object": self.ca}]
        self.policy = {"scope": "optional-namespace-retention/1", "intent_sha256": measurement_plan.digest(self.resource.intent),
                       "namespace": self.namespace, "ca_configmap": {
                           "name": self.namespace["name"] + "/database-ca", "uid": self.ca["metadata"]["uid"],
                           "content_sha256": measurement_plan.digest({"data": self.ca["data"], "binaryData": {}})},
                       "retained": self.resource.intent["retained"], "owner": "fixture-operator",
                       "classification": "public-ca", "purpose": "bounded retained database access",
                       "expires_at": (self.now + datetime.timedelta(days=7)).isoformat(), "remaining_cost": retention.COST}
        record = self.native.records[retention.FIELD]
        record.update(state="recorded", details={retention.KEY: {measurement_plan.digest(self.resource.intent): self.policy}})
        self.record_path = Path(self.native.config["readiness_records"][retention.FIELD])
        self.record_path.write_text(json.dumps(record))
        self.native.definition["readiness"][retention.FIELD] = {
            "state": "recorded", "record_sha256": measurement_plan.digest(record)}
        digest = retention.evaluation_contract.validate(self.native.definition)
        self.native.manifest["evaluation_contract"]["document_sha256"] = digest
        binding["document_sha256"] = digest
        directory = Path(self.native.directory.name)
        self.definition_path, self.config_path = directory / "definition.json", directory / "native.json"
        for path, value in ((self.definition_path, self.native.definition), (self.config_path, self.native.config)):
            path.write_text(json.dumps(value))
            path.chmod(0o600)
        self.source = {"campaign_id": self.campaign_id, "source_revision": self.revision,
                       retention.KEY: {"definition": str(self.definition_path), "config": str(self.config_path)},
                       "optional_workloads": {"collection:fixture": self.resource.selection},
                       "windows": {f"window-{index:02}": {name: {"source_revision": self.revision}
                                                        for name in ("collection", "profile")} for index in range(12)}}
        self.native.manifest["acceptance_mapping_sha256"] = hashlib.sha256(retention.measurement_plan_source.MAPPING.read_bytes()).hexdigest()
        self.seal()
        self.intents = {"collection:fixture": self.resource.intent}

    def seal(self, files=None):
        files = {} if files is None else files
        files["manifest.json"] = base64.b64encode(json.dumps(self.native.manifest).encode()).decode()
        raw = json.dumps({"campaign_id": self.campaign_id, "revision": self.revision, "files": files}).encode()
        self.resource.store.objects[(self.campaign_id, self.revision, "initial")] = raw
        self.resource.store.parent = hashlib.sha256(raw).hexdigest()

    def accepted(self):
        return retention.accepted(self.source, self.resource.store, self.campaign_id, self.revision,
                                  self.intents, lambda: self.now, self.native.native, self.native.provider)

    def retire(self):
        proof = self.accepted()[measurement_plan.digest(self.resource.intent)]
        return cleanup.retire(self.resource.scope, self.resource.intent, self.resource.selection, self.resource.store,
                              self.campaign_id, self.revision, self.resource.provider, self.resource.read_state,
                              self.resource.aws, lambda: self.now, retention=proof)

    def test_preaccepted_retention_preserves_only_pinned_namespace_and_ca(self):
        receipt = self.retire()
        self.assertEqual(receipt["outcome"], "retained")
        self.assertEqual(receipt["scope"], "optional-owned-resource-disposition")
        self.assertNotIn("kubernetes_namespace", self.resource.deletions)
        self.assertIsNone(self.resource.role)
        self.assertTrue(all(value is None for kind, value in self.resource.objects.items() if kind != "kubernetes_namespace"))
        self.assertEqual(self.resource.extra_objects, [{"resource": "configmaps", "object": self.ca}])
        self.assertEqual(receipt["retention"]["policy"]["remaining_cost"]["shared_database"], "unverified")
        cleanup.validate_receipts([receipt], self.intents, {"campaign_id": self.campaign_id, "source_revision": self.revision}, self.now)
        self.assertNotIn("controlled-secret", json.dumps(receipt))

    def test_lost_ack_and_fresh_process_resume_recheck_retained_identity(self):
        self.resource.store.lost_ack = self.resource.lost_ack = True
        receipt = self.retire()
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.resource.store.objects), self.resource.store.parent
        self.resource.store = fresh
        count = len(self.resource.deletions)
        self.assertEqual(self.retire(), receipt)
        self.assertEqual(len(self.resource.deletions), count)
        self.ca["metadata"]["uid"] = "33333333-3333-3333-3333-333333333333"
        with self.assertRaisesRegex(ValueError, "ConfigMap differs"):
            self.retire()
        self.assertEqual(len(self.resource.deletions), count)

    def test_unaccepted_changed_or_stale_policy_refuses_before_resource_effects(self):
        for field, value in (("accepted_by_decision_id", None), ("superseded_at", self.now.isoformat()),
                             ("plan_hash", "0" * 64)):
            original = self.native.plans[0][field]
            with self.subTest(field=field):
                self.native.plans[0][field] = value
                with self.assertRaises(ValueError):
                    self.retire()
                self.assertEqual(self.resource.deletions, [])
                self.native.plans[0][field] = original
        self.now += datetime.timedelta(days=8)
        with self.assertRaisesRegex(ValueError, "expiry"):
            self.retire()
        self.assertEqual(self.resource.deletions, [])

    def test_changed_private_record_or_manifest_cannot_supply_retention(self):
        original = self.record_path.read_bytes()
        record = json.loads(original)
        record["details"][retention.KEY][measurement_plan.digest(self.resource.intent)]["owner"] = "other-owner"
        self.record_path.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            self.retire()
        self.record_path.write_bytes(original)
        self.native.manifest["evaluation_contract"]["accepted_plan_hash"] = "f" * 64
        self.seal()
        with self.assertRaises(ValueError):
            self.retire()
        self.assertEqual(self.resource.deletions, [])

    def test_missing_foreign_or_changed_ca_cannot_earn_retention(self):
        original = copy.deepcopy(self.ca)
        for mutation in (lambda: self.ca["data"].update({"ca.pem": "different"}),
                         lambda: self.ca["metadata"].update(uid="33333333-3333-3333-3333-333333333333"),
                         lambda: self.ca["metadata"].update(ownerReferences=[{"uid": "foreign"}]),
                         lambda: self.resource.extra_objects.clear()):
            with self.subTest(mutation=mutation):
                mutation()
                with self.assertRaises(ValueError):
                    self.retire()
                self.assertEqual(self.resource.deletions, [])
                self.ca.clear()
                self.ca.update(copy.deepcopy(original))
                self.resource.extra_objects = [{"resource": "configmaps", "object": self.ca}]

    def test_unaccepted_namespace_occupants_are_not_deleted(self):
        self.resource.extra_objects.append({"resource": "persistentvolumeclaims", "object": {"metadata": {
            "name": "shared", "namespace": self.namespace["name"]}}})
        with self.assertRaisesRegex(ValueError, "unowned resources"):
            self.retire()
        self.assertEqual(self.resource.deletions, [])

    def test_namespace_replacement_and_late_acceptance_refuse_before_effects(self):
        metadata = self.resource.objects["kubernetes_namespace"]["metadata"]
        original = metadata["uid"]
        metadata["uid"] = "33333333-3333-3333-3333-333333333333"
        with self.assertRaisesRegex(ValueError, "Terraform ownership"):
            self.retire()
        metadata["uid"] = original
        self.native.plans[0]["created_at"] = self.now.isoformat()
        with self.assertRaisesRegex(ValueError, "accepted before the pilot"):
            self.retire()
        self.assertEqual(self.resource.deletions, [])

    def test_new_occupant_during_cleanup_prevents_receipt_and_retry_preserves_it(self):
        shared = {"resource": "persistentvolumeclaims", "object": {"metadata": {
            "name": "shared", "namespace": self.namespace["name"]}}}
        original = self.resource.aws

        def interrupted(*arguments):
            result = original(*arguments)
            if arguments[2] == "delete-role":
                self.resource.extra_objects.append(shared)
            return result

        with mock.patch.object(self.resource, "aws", side_effect=interrupted), \
                self.assertRaisesRegex(ValueError, "still contains workloads or unaccepted resources"):
            self.retire()
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.resource.store.objects))
        count = len(self.resource.deletions)
        with self.assertRaisesRegex(ValueError, "unowned resources"):
            self.retire()
        self.assertEqual(len(self.resource.deletions), count)
        self.resource.extra_objects.remove(shared)
        self.assertEqual(self.retire()["outcome"], "retained")
        self.assertEqual(len(self.resource.deletions), count)

    def test_expired_historical_receipt_does_not_authorize_current_retention(self):
        receipt = self.retire()
        self.now += datetime.timedelta(days=8)
        cleanup.validate_receipts([receipt], self.intents, {"campaign_id": self.campaign_id, "source_revision": self.revision}, self.now)
        with self.assertRaisesRegex(ValueError, "expiry"):
            self.retire()

    def test_unrecorded_retention_and_missing_configuration_keep_refusal(self):
        original = self.record_path.read_bytes()
        record = json.loads(original)
        record["state"] = "unverified"
        self.record_path.write_text(json.dumps(record))
        with self.assertRaises(ValueError):
            self.retire()
        self.assertEqual(self.resource.deletions, [])
        self.record_path.write_bytes(original)
        del self.source[retention.KEY]
        self.assertEqual(self.accepted(), {})
        with self.assertRaisesRegex(ValueError, "qualified expiry and cost disposition"):
            self.resource.retire()
        self.assertNotIn("kubernetes_namespace", self.resource.deletions)

    def test_protected_receipt_cannot_turn_retention_into_absence(self):
        receipt = self.retire()
        for change in ({"outcome": "absent"}, {"scope": "optional-owned-resource-absence"},
                       {"retention": {"approved": True}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cleanup.validate_receipts([{**receipt, **change}], self.intents,
                                          {"campaign_id": self.campaign_id, "source_revision": self.revision}, self.now)

    def test_expiry_cli_retains_accepted_namespace_and_independently_rechecks_after_restart(self):
        self.exercise_cli("schedule")

    def test_manual_failure_cli_preserves_preaccepted_retention_without_another_approval(self):
        self.exercise_cli("workflow_dispatch")

    def exercise_cli(self, event):
        campaign = resource_tests.campaign_tests.CampaignFixture("runTest")
        campaign.setUp()
        self.addCleanup(campaign.doCleanups)
        campaign.add_worker()
        artifact = campaign.record["artifacts"]["worker"]
        self.resource.setup_resources(collection_intent(artifact["repository_uri"] + "@" + artifact["digest"], campaign.account))
        self.resource.scope = campaign.finalize.get_registered("finalizer", allow_expired=True)[0]
        # This CLI path uses the real clock; keep its accepted retention in force.
        self.now = self.native.moment = datetime.datetime.now(datetime.timezone.utc)
        self.configure()
        campaign.campaign_id, campaign.source_revision = self.campaign_id, self.revision
        campaign.launch.update(campaign_id=self.campaign_id, revision=self.revision)
        campaign.record["campaign"] = {"campaign_id": self.campaign_id, "source_revision": self.revision,
                                       "launch_sha256": hashlib.sha256(json.dumps(campaign.launch).encode()).hexdigest()}
        campaign.manifest = self.native.manifest
        campaign.record["optional_resources"] = self.intents
        deployment = resource_tests.workload_tests.OptionalWorkloadTests("runTest")
        deployment.setUp()
        deployment.intent, deployment.scope = self.resource.intent, self.resource.scope
        deployment.namespace, deployment.name = self.resource.intent["owned"]["kubernetes_deployment"].split("/")
        deployment.deployment["metadata"].update(namespace=deployment.namespace, name=deployment.name)
        deployment.deployment["spec"]["template"]["spec"]["containers"][0]["image"] = self.resource.intent["image"]
        self.resource.state["resources"][0]["instances"][0]["attributes"]["metadata"] = [deployment.deployment["metadata"]]
        self.resource.pin()
        deployment.selection = self.resource.selection
        store, _ = campaign.store()
        raw = store._read(self.campaign_id, self.revision, "initial")
        self.resource.store.objects[(self.campaign_id, self.revision, "initial")] = raw
        self.resource.store.parent = hashlib.sha256(raw).hexdigest()
        source_path = Path(self.native.directory.name) / "cleanup-source.json"
        source_path.write_text(json.dumps(self.source))
        source_path.chmod(0o600)
        resource_tests.operating_batch_source.publish_inventory(self.source, self.resource.store, self.campaign_id, self.revision)
        arguments = ["campaign_cleanup.py", "--config", str(campaign.config), "--campaign-id", self.campaign_id,
                     "--revision", self.revision, "--source-config", str(source_path)]
        if event == "workflow_dispatch":
            arguments += ["--mode", "manual", "--action", "failure"]
        self.resource.store.lost_ack = self.resource.lost_ack = deployment.lost_ack = True
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": event, "GITHUB_ACTOR": (
                                            campaign.record["operator"] if event == "workflow_dispatch" else "scheduler"),
                                          "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                          "ADP_DEVLAKE_CAMPAIGN_REVISION": self.revision,
                                          "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false"}), \
                mock.patch.object(sys, "argv", arguments), \
                mock.patch.object(campaign.cleanup.checkpoint_store, "Store", return_value=self.resource.store), \
                mock.patch.object(cleanup.optional_workload_cleanup, "kubernetes", side_effect=deployment.provider), \
                mock.patch.object(cleanup.optional_workload_cleanup, "terraform_state", side_effect=self.resource.read_state), \
                mock.patch.object(cleanup, "kubernetes", side_effect=self.resource.provider), \
                mock.patch.object(cleanup.finalize, "aws", side_effect=self.resource.aws), \
                mock.patch.object(retention.measurement_plan_source.native_source, "gateway_read", side_effect=self.native.native), \
                mock.patch.object(retention.measurement_plan_source.source_reader, "_github", side_effect=self.native.provider):
            campaign.cleanup.main()
            self.assertIn("finalization_complete", campaign.record)
            self.assertIn("shared database cost unverified", campaign.record["finalization_complete"]["remaining_cost"])
            self.assertEqual(campaign.record["optional_cleanup"][0]["outcome"], "retained")
            self.assertEqual(campaign.record["artifacts"]["worker"]["receipt"]["outcome"], "absent")
            count = len(self.resource.deletions)
            fresh = IntentStore()
            fresh.objects, fresh.parent = copy.deepcopy(self.resource.store.objects), self.resource.store.parent
            with mock.patch.object(campaign.cleanup.checkpoint_store, "Store", return_value=fresh):
                campaign.cleanup.main()
                self.assertEqual(len(self.resource.deletions), count)
                import infrastructure_source
                observed = infrastructure_source.finalized_cleanup(
                    self.revision, campaign.finalize.get_registered, campaign.artifacts.inspect_image,
                    {"campaign_store": campaign.config, "campaign_sources": source_path})
                self.assertEqual(observed["optional_owned_resources"]["scope"], "independent-owned-resource-disposition")
                measurement = {"scope": "live-source-measurement", "source_revision": self.revision, "phase": "finalized",
                               "observations": {"cleanup": observed}}
                self.assertEqual(infrastructure_source.cleanup_criterion(self.native.manifest, measurement)["outcome"], "not-run")
                self.ca["data"]["ca.pem"] = "changed-after-finalization"
                with self.assertRaisesRegex(ValueError, "ConfigMap differs"):
                    infrastructure_source.finalized_cleanup(
                        self.revision, campaign.finalize.get_registered, campaign.artifacts.inspect_image,
                        {"campaign_store": campaign.config, "campaign_sources": source_path})
        self.assertEqual(len(deployment.deletes), 1)
        self.assertNotIn("kubernetes_namespace", self.resource.deletions)
