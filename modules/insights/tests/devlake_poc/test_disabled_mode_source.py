"""Controlled replica observations through protected cleanup and independent readback."""

import copy
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_campaign_cleanup import CampaignFixture
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore

import disabled_mode_source as source
import infrastructure_source
import operating_batch_source
import optional_workload_cleanup
import shared_state_source


DEPLOYMENT_UID = "00000000-0000-0000-0000-000000000001"
REPLICASET_UID = "00000000-0000-0000-0000-000000000002"


class DisabledModeTests(CampaignFixture):
    def setUp(self):
        super().setUp()
        _, client = self.store()
        self.private = IntentStore()
        self.private.objects[(self.campaign_id, self.source_revision, "initial")] = client.snapshot
        self.private.parent = hashlib.sha256(client.snapshot).hexdigest()
        self.selected = {"kubeconfig": str(Path(self.temporary.name) / "cluster.yaml"), "namespace": "adp",
                         "deployments": [{"name": "gateway", "uid": DEPLOYMENT_UID, "container": "gateway",
                                          "image": "example.invalid/gateway@sha256:" + "c" * 64}]}
        self.sources = {"campaign_id": self.campaign_id, "source_revision": self.source_revision,
                        "windows": {f"window-{index:02}": {key: {"source_revision": self.source_revision}
                                                          for key in ("collection", "profile")}
                                    for index in range(12)}, source.KEY: self.selected}
        operating_batch_source.publish_inventory(self.sources, self.private, self.campaign_id, self.source_revision)
        container = {"name": "gateway", "image": self.selected["deployments"][0]["image"], "env": [
            {"name": source.mode.MASTER, "value": "false"},
            {"name": source.mode.COLLECTION, "value": "false"},
            {"name": "UNRELATED_SECRET", "value": "private-fixture-secret"}]}
        self.deployment = {"metadata": {"namespace": "adp", "name": "gateway", "uid": DEPLOYMENT_UID,
                                        "generation": 2, "resourceVersion": "17"},
                           "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "gateway"}},
                                    "template": {"spec": {"containers": [container]}}},
                           "status": {"observedGeneration": 2, "replicas": 2, "readyReplicas": 2,
                                      "updatedReplicas": 2, "availableReplicas": 2}}
        self.replicasets = [{"metadata": {"namespace": "adp", "uid": REPLICASET_UID, "ownerReferences": [
            {"kind": "Deployment", "uid": DEPLOYMENT_UID, "controller": True}]}}]
        self.pods = [{"metadata": {"namespace": "adp", "uid": f"00000000-0000-0000-0001-{index:012}", "labels": {"app": "gateway"},
                                   "ownerReferences": [{"kind": "ReplicaSet", "uid": REPLICASET_UID, "controller": True}]},
                      "spec": {"containers": [copy.deepcopy(container)]},
                      "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                                 "containerStatuses": [{"name": "gateway", "ready": True,
                                                        "state": {"running": {"startedAt": "2026-11-01T00:00:00Z"}},
                                                        "containerID": f"containerd://container-{index}",
                                                        "imageID": container["image"]}]}}
                     for index in range(2)]
        self.requests = []
        self.continue_token = ""
        self.unavailable = False
        transport = mock.patch.object(optional_workload_cleanup.subprocess, "run", side_effect=self.execute)
        transport.start()
        self.addCleanup(transport.stop)

    def execute(self, command, **options):
        self.requests.append(command)
        self.assertEqual(command[:6], ["kubectl", "--kubeconfig", self.selected["kubeconfig"],
                                     "--namespace", "adp", "--request-timeout=30s"])
        self.assertEqual(command[6], "get")
        self.assertEqual(options["stderr"], subprocess.DEVNULL)
        self.assertEqual(options["timeout"], 35)
        if self.unavailable:
            raise OSError("private transport error")
        if command[7:9] == ["deployment", "gateway"]:
            document = self.deployment
        else:
            self.assertEqual(command[7], "--raw")
            kind = "replicasets" if "/replicasets?" in command[8] else "pods"
            self.assertTrue(command[8].endswith("?limit=200"))
            document = {"metadata": {"continue": self.continue_token},
                        "items": self.replicasets if kind == "replicasets" else self.pods}
        return subprocess.CompletedProcess(command, 0, json.dumps(document).encode())

    def source_path(self):
        path = Path(self.temporary.name) / "sources.json"
        path.write_text(json.dumps(self.sources))
        path.chmod(0o600)
        return path

    def run_cleanup(self, mode="scheduled", action="probe"):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule" if mode == "scheduled" else "workflow_dispatch",
                                         "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                         "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision}), \
                mock.patch.object(self.checkpoint_store, "Store", return_value=self.private), \
                mock.patch.object(sys, "argv", ["campaign_cleanup.py", "--config", str(self.config),
                    "--source-config", str(self.source_path()), "--campaign-id", self.campaign_id,
                    "--revision", self.source_revision, "--mode", mode, "--action", action]):
            self.cleanup.main()

    def observed(self):
        with mock.patch.object(infrastructure_source.finalize, "revision", return_value=self.revision), \
                mock.patch.object(infrastructure_source.finalize, "aws", self.aws), \
                mock.patch.object(self.checkpoint_store, "Store", return_value=self.private):
            return infrastructure_source.collect({"source_revision": self.revision, "optional_cleanup": {
                "campaign_sources": str(self.source_path()), "campaign_store": str(self.config)}},
                self.revision, "finalized")["observations"]["cleanup"]

    def test_disabled_replicas_are_observed_before_effects_and_after_fresh_restart(self):
        original_delete = self.aws

        def checked_delete(*arguments, **options):
            if "batch-delete-image" in arguments:
                self.assertIn(source.FIELD, self.record)
                self.assertGreater(len(self.requests), 0)
            return original_delete(*arguments, **options)

        with mock.patch.object(self.finalize, "aws", checked_delete):
            self.run_cleanup()
        self.assertEqual(len(self.deletions), 1)
        original_count = len(self.requests)
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.private.objects), self.private.parent
        self.private = fresh
        self.run_cleanup()
        self.assertEqual(len(self.requests), original_count)
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["before"]["status"], "disabled")
        self.assertEqual(cleanup[source.KEY]["after"]["status"], "disabled")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "not-run")
        self.assertNotIn("private-fixture-secret", json.dumps(cleanup))
        self.assertNotIn("private-fixture-secret", str(self.private.objects))

    def test_enabled_replica_before_cleanup_is_not_replaced_by_later_disabled_state(self):
        self.pods[0]["spec"]["containers"][0]["env"][0]["value"] = "true"
        self.run_cleanup("manual", "failure")
        self.pods[0]["spec"]["containers"][0]["env"][0]["value"] = "false"
        self.run_cleanup("manual", "failure")
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["before"]["status"], "enabled")
        self.assertEqual(cleanup[source.KEY]["after"]["status"], "disabled")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "fail")
        self.assertEqual(len(self.deletions), 1)

    def test_enabled_replica_after_cleanup_produces_failure(self):
        self.run_cleanup()
        self.pods[1]["spec"]["containers"][0]["env"][1]["value"] = "true"
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["after"]["status"], "enabled")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "fail")

    def test_missing_dynamic_duplicate_or_invalid_flags_cannot_prove_disabled(self):
        environment = self.pods[0]["spec"]["containers"][0]["env"]
        for replacement in (None, {"name": source.mode.MASTER, "valueFrom": {"secretKeyRef": {"name": "flags", "key": "enabled"}}},
                            {"name": source.mode.MASTER, "value": "invalid"},
                            {"name": source.mode.MASTER, "value": ""}):
            with self.subTest(replacement=replacement):
                self.pods[0]["spec"]["containers"][0]["env"] = [entry for entry in environment if entry["name"] != source.mode.MASTER]
                if replacement is not None:
                    self.pods[0]["spec"]["containers"][0]["env"].append(replacement)
                self.assertEqual(source.read_state(self.selected)["status"], "unavailable")
        self.pods[0]["spec"]["containers"][0]["env"] = environment + [environment[0]]
        self.assertEqual(source.read_state(self.selected)["status"], "unavailable")

    def test_incomplete_rollout_or_missing_running_replicas_is_unavailable(self):
        original = copy.deepcopy(self.deployment)
        for patch in ({"observedGeneration": 1}, {"replicas": 3}, {"updatedReplicas": 1}, {"availableReplicas": 1}):
            with self.subTest(patch=patch):
                self.deployment["status"].update(patch)
                self.assertEqual(source.read_state(self.selected)["status"], "unavailable")
                self.deployment = copy.deepcopy(original)
        for phase in ("Succeeded", "Failed", "Pending"):
            self.pods[0]["status"]["phase"] = phase
            self.assertEqual(source.read_state(self.selected)["status"], "unavailable")

    def test_old_terminating_enabled_replica_is_not_ignored(self):
        old = copy.deepcopy(self.pods[0])
        old["metadata"].update(uid="00000000-0000-0000-0000-000000000003", deletionTimestamp="2026-11-01T00:00:01Z")
        old["spec"]["containers"][0]["env"][0]["value"] = "true"
        self.pods.append(old)
        self.assertEqual(source.read_state(self.selected)["status"], "enabled")

    def test_foreign_owner_or_changed_runtime_image_cannot_prove_disabled(self):
        self.pods[0]["metadata"]["ownerReferences"][0]["uid"] = "foreign-replicaset"
        self.assertEqual(source.read_state(self.selected)["status"], "unavailable")
        self.pods[0]["metadata"]["ownerReferences"][0]["uid"] = REPLICASET_UID
        self.pods[0]["status"]["containerStatuses"][0]["imageID"] = "example.invalid/image@sha256:" + "d" * 64
        self.assertEqual(source.read_state(self.selected)["status"], "unavailable")

    def test_deployment_or_replica_changes_during_inspection_remain_unavailable(self):
        original = optional_workload_cleanup.kubernetes
        counts = {}

        def changing(config, verb, kind, name):
            counts[kind] = counts.get(kind, 0) + 1
            result = original(config, verb, kind, name)
            if kind == "deployment" and counts[kind] == 2:
                result["metadata"]["resourceVersion"] = "18"
            return result

        self.assertEqual(source.read_state(self.selected, changing)["status"], "unavailable")
        counts.clear()

        def rotating(config, verb, kind, name):
            counts[kind] = counts.get(kind, 0) + 1
            result = original(config, verb, kind, name)
            if kind == "pods" and counts[kind] == 2:
                result["items"][0]["metadata"]["uid"] = "00000000-0000-0000-0000-000000000005"
            return result

        self.assertEqual(source.read_state(self.selected, rotating)["status"], "unavailable")

    def test_duplicate_or_foreign_inventory_cannot_be_accepted_as_complete(self):
        for inventory in (self.pods, self.replicasets):
            with self.subTest(kind=inventory):
                inventory.append(copy.deepcopy(inventory[0]))
                with self.assertRaisesRegex(ValueError, "repeats"):
                    source.read_state(self.selected)
                inventory.pop()
        self.pods[0]["metadata"]["namespace"] = "foreign"
        with self.assertRaisesRegex(ValueError, "identity"):
            source.read_state(self.selected)

    def test_known_enabled_baseline_survives_unavailable_post_cleanup_readback(self):
        self.deployment["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = "true"
        self.run_cleanup()
        self.unavailable = True
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["before"]["status"], "enabled")
        self.assertEqual(cleanup[source.KEY]["after"]["status"], "unavailable")
        self.assertEqual(source.cleanup_outcome(cleanup), "fail")

    def test_enabled_observation_is_not_lost_when_other_readbacks_fail(self):
        self.deployment["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = "true"
        self.pods[0]["spec"]["containers"] = None
        self.assertEqual(source.read_state(self.selected)["status"], "enabled")
        self.selected["deployments"].append({**self.selected["deployments"][0], "name": "unavailable-service",
                                             "uid": "00000000-0000-0000-0000-000000000009"})
        counts = {}
        original = optional_workload_cleanup.kubernetes

        def interrupted(config, verb, kind, name):
            counts[kind] = counts.get(kind, 0) + 1
            if name == "unavailable-service" or kind == "replicasets" and counts[kind] == 2:
                raise ValueError("readback unavailable")
            return original(config, verb, kind, name)

        self.assertEqual(source.read_state(self.selected, interrupted)["status"], "enabled")

    def test_pagination_and_malformed_readback_cannot_interrupt_cleanup_or_pass(self):
        self.continue_token = "more"
        self.run_cleanup()
        self.assertEqual(len(self.deletions), 1)
        self.continue_token = ""
        self.deployment["spec"]["template"]["spec"]["containers"] = None
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["before"]["status"], "unavailable")
        self.assertEqual(cleanup[source.KEY]["after"]["status"], "unavailable")
        self.assertEqual(shared_state_source.cleanup_outcome(cleanup), "not-run")

    def test_transport_failure_keeps_cleanup_reachable_and_is_not_zero_work(self):
        self.unavailable = True
        self.run_cleanup()
        self.unavailable = False
        cleanup = self.observed()
        self.assertEqual(cleanup[source.KEY]["before"], {"status": "unavailable", "readback_sha256": None})
        self.assertEqual(cleanup[source.KEY]["after"]["status"], "disabled")
        self.assertEqual(len(self.deletions), 1)

    def test_unacknowledged_baseline_write_is_reconciled_without_recapture(self):
        previous = self.private.client.put_object
        failures = []

        def lost_ack(**request):
            previous(**request)
            if request["Key"][-1] == source.STAGE:
                failures.append(request["Key"])
                raise OSError("lost acknowledgement")

        with mock.patch.object(self.private.client, "put_object", side_effect=lost_ack):
            self.run_cleanup()
        self.assertEqual(len(failures), 1)
        self.assertEqual(self.observed()[source.KEY]["before"]["status"], "disabled")

    def test_started_but_unpublished_baseline_cannot_be_recaptured(self):
        self.record["finalization_requested"] = {"reason": "failure", "at": self.record["expires_at"]}
        expected = source.context(self.sources, self.private, self.record)
        source.workload_cleanup._save(self.private, self.campaign_id, self.source_revision, source.STAGE + "-started", expected)
        self.run_cleanup("manual", "failure")
        self.assertEqual(self.observed()[source.KEY]["before"]["status"], "unavailable")

    def test_changed_source_or_omitted_baseline_cannot_be_consumed(self):
        self.run_cleanup()
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = self.private.objects.pop(key)
        with self.assertRaisesRegex(ValueError, "baseline"):
            self.observed()
        self.private.objects[key] = baseline
        self.selected["deployments"][0]["uid"] = "00000000-0000-0000-0000-000000000003"
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.observed()

    def test_omitting_config_or_tampering_with_baseline_is_rejected(self):
        self.run_cleanup()
        selection = self.sources.pop(source.KEY)
        with self.assertRaisesRegex(ValueError, "protected cleanup binding"):
            self.observed()
        self.sources[source.KEY] = selection
        key = (self.campaign_id, self.source_revision, source.STAGE)
        baseline = json.loads(self.private.objects[key])
        baseline["measurement"]["status"] = "enabled"
        self.private.objects[key] = source.workload_cleanup._bytes(baseline)
        with self.assertRaisesRegex(ValueError, "protected ledger"):
            self.observed()

    def test_no_baseline_can_be_added_as_success_after_cleanup(self):
        self.run_cleanup()
        for stage in (source.STAGE, source.STAGE + "-started"):
            del self.private.objects[(self.campaign_id, self.source_revision, stage)]
        source.before_cleanup(self.sources, self.private, self.record)
        baseline = source.workload_cleanup._read(self.private, self.campaign_id, self.source_revision, source.STAGE)
        self.assertEqual(baseline["measurement"]["status"], "unavailable")

    def test_selected_readback_does_not_allow_startup_or_full_cleanup_pass(self):
        with self.assertRaisesRegex(ValueError, "not connected"):
            operating_batch_source.preflight(self.sources, self.campaign_id, self.source_revision)
        self.run_cleanup()
        proof = self.observed()
        self.assertEqual(source.cleanup_outcome(proof), "not-run")
        proof[source.KEY]["before"]["status"] = "pass"
        with self.assertRaisesRegex(ValueError, "measurement"):
            source.cleanup_outcome(proof)
