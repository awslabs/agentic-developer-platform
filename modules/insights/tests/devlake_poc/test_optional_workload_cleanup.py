"""Controlled Terraform ownership and optional Deployment retirement contracts."""

import copy
import datetime
import hashlib
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_campaign_cleanup import CampaignFixture
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore

import intent_ledger
import operating_batch_source
import optional_workload_cleanup as cleanup


class OptionalWorkloadTests(unittest.TestCase):
    def setUp(self):
        self.scope = ("pilot", "table", "000000000000", "us-east-1", "finalizer", "publisher", "label")
        self.intent = intent_ledger.connectors(
            {"aws_account_id": self.scope[2], "aws_region": self.scope[3], "environment": "dev"},
            "registry.example.test/api@sha256:" + "a" * 64)
        self.selection = {"kubeconfig": "/private/kubeconfig"}
        self.store = IntentStore()
        self.now = datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc)
        self.uid = "11111111-1111-1111-1111-111111111111"
        self.namespace, self.name = self.intent["owned"]["kubernetes_deployment"].split("/")
        self.deployment = {"metadata": {"namespace": self.namespace, "name": self.name,
                                         "uid": self.uid, "resourceVersion": "20"},
                           "spec": {"template": {"spec": {"containers": [{"image": self.intent["image"]}]}}}}
        self.state = {"version": 4, "serial": 4, "lineage": "terraform-state", "resources": [{
            "mode": "managed", "type": "kubernetes_deployment_v1", "name": "api",
            "instances": [{"attributes": {"metadata": [copy.deepcopy(self.deployment["metadata"])]}}]}]}
        self.selection["state_sha256"] = hashlib.sha256(json.dumps(self.state).encode()).hexdigest()
        self.replicasets = []
        self.pods = []
        self.deletes = []
        self.lost_ack = False
        self.denied = False
        self.state_reads = 0

    def read_state(self, scope, intent):
        self.assertEqual((scope, intent), (self.scope, self.intent))
        self.state_reads += 1
        return json.dumps(self.state).encode()

    def provider(self, config, verb, kind, name, body=None):
        self.assertEqual(config, {**self.selection, "namespace": self.namespace})
        if verb == "get":
            if kind == "deployment":
                self.assertEqual(name, self.name)
                return copy.deepcopy(self.deployment)
            return {"metadata": {}, "items": copy.deepcopy(self.replicasets if kind == "replicasets" else self.pods)}
        self.assertEqual((verb, kind, name), ("delete", "deployment", self.name))
        self.assertEqual(body, {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                                "preconditions": {"uid": self.uid, "resourceVersion": "20"}})
        self.deletes.append(body)
        if self.denied:
            raise ValueError("denied")
        self.deployment = None
        self.replicasets = []
        if self.lost_ack:
            raise ValueError("acknowledgement lost")
        return {}

    def retire(self):
        return cleanup.retire(self.scope, self.intent, self.selection, self.store, "pilot", "a" * 40,
                              self.provider, self.read_state, lambda: self.now)

    def test_retirement_and_fresh_store_replay_preserve_shared_pods(self):
        self.pods = [{"metadata": {"namespace": self.namespace, "uid": "22222222-2222-2222-2222-222222222222"}}]
        with mock.patch.dict(os.environ, {"FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false"}):
            first = self.retire()
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.store.objects)
        self.store = fresh
        self.state = None
        self.assertEqual(self.retire(), first)
        self.assertEqual(first["scope"], "optional-deployment-only")
        self.assertEqual(first["outcome"], "absent")
        self.assertEqual(self.state_reads, 1)
        self.assertEqual(len(self.deletes), 1)
        self.assertEqual(len(self.pods), 1)

    def test_lost_delete_ack_is_reconciled_without_repeating_delete(self):
        self.lost_ack = True
        self.assertEqual(self.retire()["outcome"], "absent")
        self.retire()
        self.assertEqual(len(self.deletes), 1)

    def test_saved_receipt_cannot_hide_a_replacement_deployment(self):
        replacement = copy.deepcopy(self.deployment)
        self.retire()
        replacement["metadata"]["uid"] = "22222222-2222-2222-2222-222222222222"
        self.deployment = replacement
        with self.assertRaisesRegex(ValueError, "Terraform ownership"):
            self.retire()
        self.assertEqual(len(self.deletes), 1)

    def test_preexisting_orphan_does_not_become_an_absence_receipt(self):
        self.deployment = None
        self.pods = [{"metadata": {"namespace": self.namespace, "uid": "33333333-3333-3333-3333-333333333333",
                                    "ownerReferences": [{"uid": "22222222-2222-2222-2222-222222222222",
                                                         "kind": "ReplicaSet", "name": self.name + "-old"}]}}]
        with self.assertRaisesRegex(ValueError, "children are still present"):
            self.retire()
        self.assertEqual(self.deletes, [])
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.store.objects))

    def test_orphaned_pod_blocks_receipt_after_replicaset_disappears_and_restart(self):
        replica_uid = "22222222-2222-2222-2222-222222222222"
        self.replicasets = [{"metadata": {"namespace": self.namespace, "uid": replica_uid,
                                           "ownerReferences": [{"uid": self.uid, "kind": "Deployment"}]}}]
        self.pods = [{"metadata": {"namespace": self.namespace, "uid": "33333333-3333-3333-3333-333333333333",
                                    "ownerReferences": [{"uid": replica_uid, "kind": "ReplicaSet", "name": "owned-replica"}]}}]
        with self.assertRaisesRegex(ValueError, "children are still present"):
            self.retire()
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.store.objects)
        self.store = fresh
        with self.assertRaisesRegex(ValueError, "children are still present"):
            self.retire()
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.store.objects))
        self.pods = []
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(len(self.deletes), 1)

    def test_foreign_uid_or_incomplete_terraform_state_prevents_deletion(self):
        original = copy.deepcopy(self.state)
        for change in (lambda: self.state.update(resources=[]),
                       lambda: self.state["resources"].append(copy.deepcopy(self.state["resources"][0])),
                       lambda: self.state["resources"][0]["instances"][0]["attributes"]["metadata"][0].update(uid="bad"),
                       lambda: self.state["resources"][0]["instances"][0]["attributes"]["metadata"][0].update(
                           uid="22222222-2222-2222-2222-222222222222")):
            self.state = copy.deepcopy(original)
            self.store = IntentStore()
            change()
            self.selection["state_sha256"] = hashlib.sha256(json.dumps(self.state).encode()).hexdigest()
            with self.assertRaisesRegex(ValueError, "Terraform"):
                self.retire()
        self.assertEqual(self.deletes, [])

    def test_changed_state_or_deployed_image_cannot_be_adopted_at_cleanup(self):
        self.state["serial"] += 1
        with self.assertRaisesRegex(ValueError, "Terraform state pin differs"):
            self.retire()
        self.state["serial"] -= 1
        self.deployment["spec"]["template"]["spec"]["containers"][0]["image"] = "foreign-image"
        with self.assertRaisesRegex(ValueError, "Terraform ownership"):
            self.retire()
        self.assertEqual(self.deletes, [])

    def test_paginated_children_refuse_before_deletion(self):
        def paginated(config, verb, kind, name, body=None):
            value = self.provider(config, verb, kind, name, body)
            if kind == "replicasets":
                value["metadata"]["continue"] = "next"
            return value

        with self.assertRaisesRegex(ValueError, "incomplete"):
            cleanup.retire(self.scope, self.intent, self.selection, self.store, "pilot", "a" * 40,
                           paginated, self.read_state, lambda: self.now)
        self.assertEqual(self.deletes, [])

    def test_failed_delete_is_bounded_and_does_not_write_absence_receipt(self):
        self.denied = True
        for attempt in range(3):
            with self.assertRaisesRegex(ValueError, "still present"):
                self.retire()
            with self.assertRaisesRegex(ValueError, "in flight"):
                self.retire()
            self.now += datetime.timedelta(seconds=60)
        with self.assertRaisesRegex(ValueError, "retry limit"):
            self.retire()
        self.assertEqual(len(self.deletes), 3)
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.store.objects))

    def test_ownership_storage_outage_prevents_effects(self):
        self.store.put_object = mock.Mock(side_effect=ValueError("unavailable"))
        with self.assertRaisesRegex(ValueError, "write was not confirmed"):
            self.retire()
        self.assertEqual(self.deletes, [])

    def test_missing_state_cannot_invent_ownership(self):
        with self.assertRaisesRegex(ValueError, "state unavailable"):
            cleanup.retire(self.scope, self.intent, self.selection, self.store, "pilot", "a" * 40,
                           self.provider, mock.Mock(side_effect=ValueError("state unavailable")))
        self.assertEqual(self.deletes, [])

    def test_native_transport_uses_exact_bucket_owner_and_registered_state_key(self):
        def read(label, *arguments):
            self.assertEqual(label, self.scope[6])
            self.assertEqual(arguments[:-1], ("s3api", "get-object", "--bucket", "adp-terraform-state-000000000000",
                                              "--key", self.intent["state_key"], "--expected-bucket-owner", self.scope[2]))
            raw = json.dumps(self.state).encode()
            Path(arguments[-1]).write_bytes(raw)
            return {"ContentLength": len(raw)}

        with mock.patch.object(cleanup.finalize, "aws", side_effect=read):
            self.assertEqual(json.loads(cleanup.terraform_state(self.scope, self.intent)), self.state)

    def test_native_delete_transport_uses_uid_and_resource_version_preconditions(self):
        body = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                "preconditions": {"uid": self.uid, "resourceVersion": "20"}}
        with mock.patch.object(cleanup.subprocess, "run", return_value=mock.Mock(stdout=b"{}")) as run:
            cleanup.kubernetes({**self.selection, "namespace": self.namespace}, "delete", "deployment", self.name, body)
        self.assertEqual(run.call_args.args[0][-4:],
                         ["--raw", f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{self.name}", "-f", "-"])
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), body)


class OptionalCampaignCleanupTests(CampaignFixture):
    def test_protected_cli_retires_optional_deployment_without_claiming_full_s08_cleanup(self):
        fixture = OptionalWorkloadTests("runTest")
        fixture.setUp()
        fixture.intent = intent_ledger.connectors(
            {"aws_account_id": self.account, "aws_region": "us-east-1", "environment": "dev"},
            self.record["artifacts"]["api"]["repository_uri"] + "@" + self.record["artifacts"]["api"]["digest"])
        fixture.deployment["spec"]["template"]["spec"]["containers"][0]["image"] = fixture.intent["image"]
        self.record["optional_resources"] = {"connectors": fixture.intent}
        sources = {"campaign_id": self.campaign_id, "source_revision": self.source_revision,
                   "windows": {f"window-{window:02}": {"collection": {"source_revision": self.source_revision},
                                                        "profile": {"source_revision": self.source_revision}}
                               for window in range(12)}, "optional_workloads": {"connectors": fixture.selection}}
        source_path = Path(self.temporary.name) / "cleanup-source.json"
        source_path.write_text(json.dumps(sources))
        source_path.chmod(0o600)
        original, _ = self.store()
        raw = original._read(self.campaign_id, self.source_revision, "initial")
        store = fixture.store
        store.parent = hashlib.sha256(raw).hexdigest()
        store.objects[(self.campaign_id, self.source_revision, "initial")] = raw
        operating_batch_source.publish_inventory(sources, store, self.campaign_id, self.source_revision)
        arguments = ["campaign_cleanup.py", "--config", str(self.config), "--campaign-id", self.campaign_id,
                     "--revision", self.source_revision, "--source-config", str(source_path)]
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler",
                                          "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                          "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision,
                                          "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false"}), \
                mock.patch.object(sys, "argv", arguments), \
                mock.patch.object(self.cleanup.checkpoint_store, "Store", return_value=store), \
                mock.patch.object(cleanup, "kubernetes", side_effect=fixture.provider), \
                mock.patch.object(cleanup, "terraform_state", side_effect=lambda scope, intent: json.dumps(fixture.state).encode()):
            changed = copy.deepcopy(sources)
            changed["optional_workloads"]["connectors"]["kubeconfig"] = "/private/foreign"
            source_path.write_text(json.dumps(changed))
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                self.cleanup.main()
            self.assertEqual(fixture.deletes, [])
            source_path.write_text(json.dumps(sources))
            with self.assertRaisesRegex(ValueError, "optional resource cleanup"):
                self.cleanup.main()
            with self.assertRaisesRegex(ValueError, "optional resource cleanup"):
                self.cleanup.main()
        self.assertIsNone(fixture.deployment)
        self.assertEqual(len(fixture.deletes), 1)
        self.assertTrue(any(key[2].endswith("-receipt") for key in store.objects))
        self.assertNotIn("finalization_complete", self.record)
        self.assertEqual(self.deletions, [])


if __name__ == "__main__":
    unittest.main()
