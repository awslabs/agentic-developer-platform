"""Controlled native Job deletion, durable ownership and independent Pod readback."""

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

from modules.insights.tests.devlake_poc import test_workload_source as workload_tests
from modules.insights.tests.devlake_poc.test_campaign_cleanup import CampaignFixture


cleanup = importlib.import_module("workload_cleanup")
workload_source = importlib.import_module("workload_source")
operating_batch_source = importlib.import_module("operating_batch_source")
IntentStore = workload_tests.IntentStore


class WorkloadCleanupTests(unittest.TestCase):
    def setUp(self):
        self.fixture = workload_tests.WorkloadSourceTests("runTest")
        self.fixture.setUp()
        self.fixture.admit()
        self.fixture.assigned["metadata"]["resourceVersion"] = "50"
        self.pods = []
        self.deleted = []
        self.lost_ack = False
        self.denied = False
        self.now = datetime.datetime(2026, 11, 3, tzinfo=datetime.timezone.utc)

    def provider(self, config, verb, kind, name, body=None):
        self.assertEqual(config, self.fixture.config)
        if verb == "get" and kind == "job":
            return copy.deepcopy(self.fixture.assigned)
        if verb == "get" and kind == "pods":
            return {"metadata": {}, "items": copy.deepcopy(self.pods)}
        if verb == "delete" and kind == "job":
            self.assertEqual(body, {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                                    "preconditions": {"uid": self.fixture.assigned["metadata"]["uid"],
                                                      "resourceVersion": self.fixture.assigned["metadata"]["resourceVersion"]}})
            self.deleted.append(name)
            if self.denied:
                raise ValueError("denied")
            self.fixture.assigned = None
            if self.lost_ack:
                raise ValueError("lost acknowledgement")
            return {}
        raise AssertionError((verb, kind, name))

    def retire(self, store=None):
        return cleanup.retire(self.fixture.config, store or self.fixture.store, "pilot", "a" * 40, 0,
                              self.provider, lambda: self.now)

    def test_off_state_retirement_preserves_unrelated_pods_and_private_config(self):
        self.pods = [{"metadata": {"namespace": self.fixture.config["namespace"], "name": "shared"}}]
        with mock.patch.dict(os.environ, {"FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false",
                                          "DEVLAKE_COLLECTION_ENABLED": "false"}):
            receipt = self.retire()
        self.assertEqual(receipt["outcome"], "absent")
        self.assertEqual(len(self.deleted), 1)
        self.assertEqual(self.pods[0]["metadata"]["name"], "shared")
        self.assertNotIn(self.fixture.job["authorization"], json.dumps(receipt))
        self.assertEqual(self.retire(), receipt)
        self.assertEqual(len(self.deleted), 1)

    def test_lost_delete_and_storage_ack_resume_with_fresh_store(self):
        self.lost_ack = True
        self.fixture.store.lost_ack = True
        receipt = self.retire()
        fresh = IntentStore()
        fresh.objects = self.fixture.store.objects
        self.assertEqual(self.retire(fresh), receipt)
        self.assertEqual(len(self.deleted), 1)

    def test_failed_delete_retries_only_after_lease_with_same_uid_and_bound(self):
        self.denied = True
        for attempt in range(cleanup.MAX_ATTEMPTS):
            with self.assertRaisesRegex(ValueError, "cleanup is pending"):
                self.retire()
            with self.assertRaisesRegex(ValueError, "may still be active"):
                self.retire()
            self.assertEqual(len(self.deleted), attempt + 1)
            self.now += datetime.timedelta(seconds=cleanup.LEASE_SECONDS)
        with self.assertRaisesRegex(ValueError, "retry bound"):
            self.retire()
        self.assertEqual(len(self.deleted), cleanup.MAX_ATTEMPTS)

    def test_failed_delete_can_resume_without_product_or_secret_access(self):
        self.denied = True
        with self.assertRaisesRegex(ValueError, "pending"):
            self.retire()
        self.denied = False
        self.now += datetime.timedelta(seconds=cleanup.LEASE_SECONDS)
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(len(self.deleted), 2)

    def test_resource_version_conflict_does_not_delete_a_changed_job(self):
        def conflict(config, verb, kind, name, body=None):
            if verb == "delete":
                self.assertEqual(body["preconditions"]["resourceVersion"], "50")
                self.fixture.assigned["metadata"]["resourceVersion"] = "51"
                raise ValueError("precondition conflict")
            return self.provider(config, verb, kind, name, body)

        with self.assertRaisesRegex(ValueError, "pending"):
            cleanup.retire(self.fixture.config, self.fixture.store, "pilot", "a" * 40, 0,
                           conflict, lambda: self.now)
        self.assertEqual(self.deleted, [])
        self.now += datetime.timedelta(seconds=cleanup.LEASE_SECONDS)
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(len(self.deleted), 1)

    def test_foreign_replacement_uid_is_never_deleted(self):
        self.fixture.assigned["metadata"]["uid"] = "33333333-3333-3333-3333-333333333333"
        with self.assertRaisesRegex(ValueError, "not durably owned"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_assignment_is_persisted_before_product_recheck_can_revoke(self):
        self.fixture.store = IntentStore()
        original = self.fixture.product
        calls = 0

        def revoked(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ValueError("revoked")
            return original(*args)

        with self.assertRaisesRegex(ValueError, "revoked"):
            workload_source.admit(self.fixture.config, self.fixture.store, "pilot", 0,
                                  self.fixture.store.parent, self.fixture.provider, revoked)
        self.assertEqual(self.retire()["outcome"], "absent")

    def test_missing_assignment_cannot_adopt_a_job_by_name(self):
        key = next(key for key in self.fixture.store.objects if key[2].startswith("workload-assignment-"))
        del self.fixture.store.objects[key]
        with self.assertRaisesRegex(ValueError, "not durably owned"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_changed_selection_or_parent_refuses_before_deletion(self):
        self.fixture.store.parent = "f" * 64
        with self.assertRaisesRegex(ValueError, "intent differs"):
            self.retire()
        self.fixture.store.parent = "e" * 64
        self.fixture.config["namespace"] = "foreign"
        with self.assertRaisesRegex(ValueError, "intent differs"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_corrupt_and_foreign_assignment_refuse_before_deletion(self):
        key = next(key for key in self.fixture.store.objects if key[2].startswith("workload-assignment-"))
        original = self.fixture.store.objects[key]
        self.fixture.store.objects[key] = b"corrupt"
        with self.assertRaisesRegex(ValueError, "corrupt"):
            self.retire()
        foreign = json.loads(original)
        foreign["campaign_id"] = "foreign"
        self.fixture.store.objects[key] = cleanup._bytes(foreign)
        with self.assertRaisesRegex(ValueError, "assignment differs"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_persisted_assignment_cannot_be_rebound_to_new_job(self):
        self.fixture.assigned["metadata"]["uid"] = "33333333-3333-3333-3333-333333333333"
        with self.assertRaisesRegex(ValueError, "assignment differs"):
            self.fixture.admit()

    def test_pending_pods_prevent_absence_even_after_job_disappears(self):
        metadata = self.fixture.assigned["metadata"]
        self.pods = [{"metadata": {"namespace": self.fixture.config["namespace"], "name": "owned-pod",
                                   "ownerReferences": [{"kind": "Job", "name": metadata["name"],
                                                        "uid": metadata["uid"], "controller": True}]}}]
        with self.assertRaisesRegex(ValueError, "cleanup is pending"):
            self.retire()
        self.assertEqual(len(self.deleted), 1)
        with self.assertRaisesRegex(ValueError, "cleanup is pending"):
            self.retire()
        self.pods.clear()
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(len(self.deleted), 1)

    def test_foreign_labelled_pod_and_truncated_inventory_refuse(self):
        self.pods = [{"metadata": {"namespace": self.fixture.config["namespace"],
                                   "labels": {"job-name": self.fixture.assigned["metadata"]["name"]}}}]
        with self.assertRaisesRegex(ValueError, "Pod owner differs"):
            self.retire()
        self.pods.clear()

        def truncated(config, verb, kind, name, body=None):
            result = self.provider(config, verb, kind, name, body)
            if kind == "pods":
                result["metadata"]["continue"] = "next"
            return result

        with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            cleanup.retire(self.fixture.config, self.fixture.store, "pilot", "a" * 40, 0, truncated)
        self.assertEqual(self.deleted, [])

    def test_deleting_job_is_observed_without_another_delete(self):
        self.fixture.assigned["metadata"]["deletionTimestamp"] = self.now.isoformat()
        with self.assertRaisesRegex(ValueError, "pending"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_absent_unstarted_job_needs_no_fabricated_assignment(self):
        self.fixture.assigned = None
        self.fixture.store = IntentStore()
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(self.deleted, [])
        with self.assertRaisesRegex(ValueError, "cannot recreate"):
            self.fixture.admit()

    def test_cleanup_receipt_is_rechecked_and_prevents_readmission(self):
        original = copy.deepcopy(self.fixture.assigned)
        self.retire()
        with self.assertRaisesRegex(ValueError, "cannot recreate"):
            self.fixture.admit()
        self.fixture.assigned = original
        with self.assertRaisesRegex(ValueError, "receipt differs"):
            self.retire()
        self.assertEqual(len(self.deleted), 1)

    def test_lost_lease_write_without_readback_prevents_delete(self):
        def unavailable(**kwargs):
            raise ValueError("unavailable")

        self.fixture.store.put_object = unavailable
        with self.assertRaisesRegex(ValueError, "write was not confirmed"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_transport_selects_only_job_endpoint_and_uid_preconditions(self):
        body = {"apiVersion": "v1", "kind": "DeleteOptions", "propagationPolicy": "Foreground",
                "preconditions": {"uid": self.fixture.assigned["metadata"]["uid"], "resourceVersion": "50"}}
        with mock.patch.object(cleanup.subprocess, "run", return_value=mock.Mock(stdout=b'{}')) as run:
            cleanup.kubernetes(self.fixture.config, "delete", "job", "devlake-example", body)
        command = run.call_args.args[0]
        self.assertIn("/apis/batch/v1/namespaces/devlake-cell/jobs/devlake-example", command)
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), body)
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertIn("/private/kubeconfig", command)
        with self.assertRaisesRegex(ValueError, "unsupported"):
            cleanup.kubernetes(self.fixture.config, "delete", "namespace", "devlake-cell", body)

    def test_unsettled_creator_does_not_expire_and_can_cancel_without_creating(self):
        self.fixture.assigned = None
        self.fixture.store.objects.clear()
        reservation = cleanup.reserve_creation(self.fixture.config, self.fixture.store, "pilot", 0)
        for days in (0, 1):
            self.now += datetime.timedelta(days=days)
            with self.assertRaisesRegex(ValueError, "in flight or unknown"):
                self.retire()
            self.assertFalse(any("cleanup-receipt" in key[2] for key in self.fixture.store.objects))
        with self.assertRaisesRegex(ValueError, "cancelled"):
            cleanup.check_creation_open(self.fixture.config, self.fixture.store, "pilot", reservation)
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(self.deleted, [])

    def test_creation_reservation_is_shared_across_windows_and_not_stolen(self):
        self.fixture.store.objects.clear()
        reservation = cleanup.reserve_creation(self.fixture.config, self.fixture.store, "pilot", 0)
        with self.assertRaisesRegex(ValueError, "already reserved"):
            cleanup.reserve_creation(self.fixture.config, self.fixture.store, "pilot", 1)
        with self.assertRaisesRegex(ValueError, "in flight or unknown"):
            cleanup.retire(self.fixture.config, self.fixture.store, "pilot", "a" * 40, 1, self.provider)
        identity, stage = cleanup._creation_key(self.fixture.config, "pilot")
        self.assertEqual(cleanup._read(self.fixture.store, "pilot", "a" * 40, stage), reservation)
        self.assertEqual(reservation["identity"], identity)
        self.assertEqual(self.deleted, [])

    def test_ambiguous_create_does_not_allow_absence_or_blind_retry(self):
        self.fixture.assigned = None
        self.fixture.store.objects.clear()
        pending = []

        def delayed(config, verb, kind, name, body=None):
            if verb == "create":
                pending.append((config, verb, kind, name, copy.deepcopy(body)))
                raise ValueError("request timed out before acknowledgement")
            return self.fixture.provider(config, verb, kind, name, body)

        with self.assertRaisesRegex(ValueError, "Job differs"):
            workload_source.admit(self.fixture.config, self.fixture.store, "pilot", 0,
                                  self.fixture.store.parent, delayed, self.fixture.product)
        with self.assertRaisesRegex(ValueError, "already reserved"):
            workload_source.admit(self.fixture.config, self.fixture.store, "pilot", 0,
                                  self.fixture.store.parent, delayed, self.fixture.product)
        with self.assertRaisesRegex(ValueError, "in flight or unknown"):
            self.retire()
        self.assertEqual(len(pending), 1)
        self.fixture.provider(*pending[0])
        with self.assertRaisesRegex(ValueError, "in flight or unknown"):
            self.retire()
        self.assertFalse(any("cleanup-receipt" in key[2] for key in self.fixture.store.objects))

    def test_foreign_settlement_cannot_release_a_creator(self):
        self.fixture.store.objects.clear()
        reservation = cleanup.reserve_creation(self.fixture.config, self.fixture.store, "pilot", 0)
        _, stage = cleanup._creation_key(self.fixture.config, "pilot")
        false_receipt = {**reservation, "owner": "f" * 32, "outcome": "cancelled",
                         "job_uid": None, "assignment_sha256": None}
        self.fixture.store.objects[self.fixture.store._key("pilot", "a" * 40, stage + "-settled")] = (
            cleanup._bytes(false_receipt))
        with self.assertRaisesRegex(ValueError, "settlement differs"):
            self.retire()
        self.assertEqual(self.deleted, [])

    def test_unconfirmed_settlement_does_not_release_a_creator(self):
        self.fixture.assigned = None
        self.fixture.store.objects.clear()
        original = self.fixture.store.put_object

        def unavailable(**kwargs):
            if kwargs["Key"][2].endswith("-settled"):
                raise ValueError("settlement storage unavailable")
            return original(**kwargs)

        self.fixture.store.put_object = unavailable
        with self.assertRaisesRegex(ValueError, "write was not confirmed"):
            self.fixture.admit()
        self.assertIsNotNone(self.fixture.assigned)
        with self.assertRaisesRegex(ValueError, "in flight or unknown"):
            self.retire()
        self.assertEqual(self.deleted, [])
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.fixture.store.objects)
        self.fixture.store = fresh
        resumed = self.fixture.admit()
        self.assertEqual(resumed["job_uid"], self.fixture.assigned["metadata"]["uid"])
        self.assertEqual(self.fixture.calls.count(("create", "job")), 2)
        self.fixture.assigned["metadata"]["resourceVersion"] = "51"
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(len(self.deleted), 1)

    def test_resumed_creation_requires_original_assignment_across_windows(self):
        _, stage = cleanup._creation_key(self.fixture.config, "pilot")
        self.fixture.store.objects.pop(("pilot", "a" * 40, stage + "-settled"))
        resumed = workload_source.admit(self.fixture.config, self.fixture.store, "pilot", 1,
                                        self.fixture.store.parent, self.fixture.provider, self.fixture.product)
        settled = cleanup._read(self.fixture.store, "pilot", "a" * 40, stage + "-settled")
        self.assertEqual(settled["window"], 0)
        self.assertEqual(settled["job_uid"], resumed["job_uid"])
        self.assertEqual(self.fixture.calls.count(("create", "job")), 1)

    def test_resumed_creation_rejects_changed_original_ownership(self):
        _, stage = cleanup._creation_key(self.fixture.config, "pilot")
        self.fixture.store.objects.pop(("pilot", "a" * 40, stage + "-settled"))
        original = copy.deepcopy(self.fixture.store.objects)
        assignment_stage = "workload-assignment-00-" + self.fixture.assigned["metadata"]["name"]
        for field, value in (("job_uid", "99999999-9999-9999-9999-999999999999"),
                             ("parent_sha256", "f" * 64), ("template_sha256", "f" * 64),
                             ("source_revision", "b" * 40)):
            with self.subTest(field=field):
                self.fixture.store.objects = copy.deepcopy(original)
                assignment = cleanup._read(self.fixture.store, "pilot", "a" * 40, assignment_stage)
                assignment[field] = value
                self.fixture.store.objects[("pilot", "a" * 40, assignment_stage)] = cleanup._bytes(assignment)
                with self.assertRaisesRegex(ValueError, "creation.*assignment"):
                    workload_source.admit(self.fixture.config, self.fixture.store, "pilot", 1,
                                          self.fixture.store.parent, self.fixture.provider, self.fixture.product)
                self.assertIsNone(cleanup._read(self.fixture.store, "pilot", "a" * 40, stage + "-settled"))
        self.assertEqual(self.fixture.calls.count(("create", "job")), 1)

    def test_resumed_creation_does_not_invent_missing_assignment(self):
        _, stage = cleanup._creation_key(self.fixture.config, "pilot")
        self.fixture.store.objects.pop(("pilot", "a" * 40, stage + "-settled"))
        assignment_stage = "workload-assignment-00-" + self.fixture.assigned["metadata"]["name"]
        self.fixture.store.objects.pop(("pilot", "a" * 40, assignment_stage))
        with self.assertRaisesRegex(ValueError, "creation original assignment differs"):
            self.fixture.admit()
        self.assertIsNone(cleanup._read(self.fixture.store, "pilot", "a" * 40, assignment_stage))
        self.assertIsNone(cleanup._read(self.fixture.store, "pilot", "a" * 40, stage + "-settled"))
        self.assertEqual(self.fixture.calls.count(("create", "job")), 1)

    def test_competing_cleanup_wins_conditional_reservation_write(self):
        self.fixture.assigned = None
        self.fixture.store.objects.clear()
        identity, stage = cleanup._creation_key(self.fixture.config, "pilot")
        original = self.fixture.store.put_object
        competing = False

        def race(**kwargs):
            nonlocal competing
            if kwargs["Key"][2] == stage and not competing:
                competing = True
                cleanup.fence_creation(self.fixture.config, self.fixture.store, "pilot")
            return original(**kwargs)

        self.fixture.store.put_object = race
        with self.assertRaisesRegex(ValueError, "write was not confirmed"):
            self.fixture.admit()
        self.assertEqual(cleanup._read(self.fixture.store, "pilot", "a" * 40, stage),
                         {"identity": identity, "owner": None, "window": None})
        self.assertIsNone(self.fixture.assigned)
        self.assertEqual(self.retire()["outcome"], "absent")


class CampaignWorkerCleanupTests(CampaignFixture):
    def setUp(self):
        super().setUp()
        store, _ = self.store()
        worker = workload_tests.WorkloadSourceTests("runTest")
        worker.setUp()
        worker.config["source_revision"] = self.source_revision
        worker.config["worker_role_arn"] = f"arn:aws:iam::{self.account}:role/fixture-worker"
        worker.config["sample_count"] = 1
        worker.store.parent = store.verify_chain(self.campaign_id, self.source_revision, -1)
        workload_source.admit(worker.config, worker.store, self.campaign_id, 0, worker.store.parent,
                              worker.provider, worker.product)
        worker.assigned["metadata"]["resourceVersion"] = "50"
        sources = {"campaign_id": self.campaign_id, "source_revision": self.source_revision,
                   "windows": {f"window-{index:02}": {
                       "collection": {"source_revision": self.source_revision, "job": worker.job},
                       "profile": {"source_revision": self.source_revision}} for index in range(12)}}
        sources["windows"]["window-00"]["workload"] = worker.config
        worker.store.objects[worker.store._key(self.campaign_id, self.source_revision, "source-inventory")] = (
            operating_batch_source._inventory_bytes(sources, self.campaign_id, self.source_revision))
        original_read = worker.store._read
        worker.store._read = lambda campaign_id, revision, stage: (
            store._read(campaign_id, revision, stage) if stage == "initial" else
            original_read(campaign_id, revision, stage))
        self.worker, self.sources = worker, sources
        patched = mock.patch.object(cleanup, "finalize", self.finalize)
        patched.start()
        self.addCleanup(patched.stop)

    def test_expiry_fences_admission_paused_before_creation(self):
        self.worker.assigned = None
        for key in list(self.worker.store.objects):
            if key[2] != "source-inventory":
                del self.worker.store.objects[key]
        interrupted = False

        def cleanup_provider(config, verb, kind, name, body=None):
            if (verb, kind) == ("get", "job"):
                return copy.deepcopy(self.worker.assigned)
            if (verb, kind) == ("get", "pods"):
                return {"metadata": {}, "items": []}
            raise AssertionError((verb, kind))

        def admission_provider(config, verb, kind, name, body=None):
            nonlocal interrupted
            if (verb, kind) == ("get", "job") and not interrupted:
                interrupted = True
                self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                     source_config=self.sources)
                self.assertIn("finalization_complete", self.record)
            return self.worker.provider(config, verb, kind, name, body)

        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}), \
                mock.patch.object(cleanup, "kubernetes", side_effect=cleanup_provider):
            with self.assertRaisesRegex(ValueError, "cleanup|creation"):
                workload_source.admit(self.worker.config, self.worker.store, self.campaign_id, 0,
                                      self.worker.store.parent, admission_provider, self.worker.product)
            self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                 source_config=self.sources)
        self.assertTrue(interrupted)
        self.assertIsNone(self.worker.assigned)
        self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
        self.assertIn("finalization_complete", self.record)

    def _cleanup_overlaps_create_request(self, mode, action):
        self.worker.assigned = None
        for key in list(self.worker.store.objects):
            if key[2] != "source-inventory":
                del self.worker.store.objects[key]
        interrupted = False

        def cleanup_provider(config, verb, kind, name, body=None):
            if (verb, kind) == ("get", "job"):
                return copy.deepcopy(self.worker.assigned)
            if (verb, kind) == ("get", "pods"):
                return {"metadata": {}, "items": []}
            if (verb, kind) == ("delete", "job"):
                self.assertEqual(body["preconditions"]["uid"], self.worker.assigned["metadata"]["uid"])
                self.worker.assigned = None
                return {}
            raise AssertionError((verb, kind))

        def admission_provider(config, verb, kind, name, body=None):
            nonlocal interrupted
            if verb == "create":
                interrupted = True
                with self.assertRaisesRegex(ValueError, "in flight or unknown"):
                    self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                         source_config=self.sources, mode=mode, action=action)
                self.assertNotIn("finalization_complete", self.record)
                self.assertEqual(self.deletions, [])
                self.worker.provider(config, verb, kind, name, body)
                self.worker.assigned["metadata"]["resourceVersion"] = "50"
                raise ValueError("creation acknowledgement lost")
            return self.worker.provider(config, verb, kind, name, body)

        event = "schedule" if mode == "scheduled" else "workflow_dispatch"
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": event}), \
                mock.patch.object(cleanup, "kubernetes", side_effect=cleanup_provider):
            workload_source.admit(self.worker.config, self.worker.store, self.campaign_id, 0,
                                  self.worker.store.parent, admission_provider, self.worker.product)
            self.assertNotIn("finalization_complete", self.record)
            self.assertIsNotNone(self.worker.assigned)
            self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                 source_config=self.sources, mode=mode)
        self.assertTrue(interrupted)
        self.assertIsNone(self.worker.assigned)
        self.assertIn("finalization_complete", self.record)

    def test_expiry_waits_for_inflight_create_and_reconciles_its_job(self):
        self._cleanup_overlaps_create_request("scheduled", "probe")

    def test_manual_failure_waits_for_inflight_create_and_reconciles_its_job(self):
        self._cleanup_overlaps_create_request("manual", "failure")

    def test_sealed_expiry_runs_job_cleanup_before_artifacts_and_fresh_resume(self):
        worker, sources = self.worker, self.sources
        calls = []

        def provider(config, verb, kind, name, body=None):
            calls.append((verb, kind))
            if verb == "get" and kind == "job":
                return copy.deepcopy(worker.assigned)
            if verb == "get" and kind == "pods":
                return {"metadata": {}, "items": []}
            if verb == "delete" and kind == "job":
                self.assertEqual(self.record["finalization_requested"]["reason"], "expiry")
                self.assertEqual(self.deletions, [])
                worker.assigned = None
                raise ValueError("lost delete ack")
            raise AssertionError((verb, kind))

        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler",
                                          "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false"}), \
                mock.patch.object(cleanup, "kubernetes", side_effect=provider):
            self.cleanup.handoff(worker.store, self.campaign_id, self.source_revision, source_config=sources)
            self.cleanup.handoff(worker.store, self.campaign_id, self.source_revision, source_config=sources)
        self.assertEqual(calls.count(("delete", "job")), 1)
        self.assertEqual(len(self.deletions), 1)
        self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
        self.assertTrue(any(key[2].startswith("workload-cleanup-receipt-") for key in worker.store.objects))

    def test_manual_abort_cli_uses_same_sealed_cleanup_path(self):
        source_path = Path(self.temporary.name) / "source.json"
        source_path.write_text(json.dumps(self.sources))
        source_path.chmod(0o600)
        calls = []

        def provider(config, verb, kind, name, body=None):
            calls.append((verb, kind))
            if verb == "get" and kind == "job":
                return copy.deepcopy(self.worker.assigned)
            if verb == "get" and kind == "pods":
                return {"metadata": {}, "items": []}
            if verb == "delete" and kind == "job":
                self.assertEqual(self.record["finalization_requested"]["reason"], "abort")
                self.worker.assigned = None
                return {}
            raise AssertionError((verb, kind))

        arguments = ["campaign_cleanup.py", "--config", "unused-private-store.json", "--campaign-id",
                     self.campaign_id, "--revision", self.source_revision, "--source-config", str(source_path),
                     "--mode", "manual", "--action", "abort"]
        with mock.patch.dict(os.environ, {"ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                          "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision}), \
                mock.patch.object(sys, "argv", arguments), \
                mock.patch.object(self.cleanup.checkpoint_store, "Store", return_value=self.worker.store), \
                mock.patch.object(cleanup, "kubernetes", side_effect=provider):
            self.cleanup.main()
        self.assertEqual(calls.count(("delete", "job")), 1)
        self.assertEqual(self.record["finalization_requested"]["reason"], "abort")
        self.assertEqual(len(self.deletions), 1)

    def test_altered_source_selection_prevents_worker_and_artifact_effects(self):
        self.sources["windows"]["window-00"]["workload"]["run_index"] = 2
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}), \
                mock.patch.object(cleanup, "kubernetes", side_effect=AssertionError("unexpected provider call")):
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                     source_config=self.sources)
        self.assertEqual(self.deletions, [])

    def test_changed_terminal_binding_prevents_worker_and_artifact_effects(self):
        original = self.finalize.get_registered

        def changed(*args, **kwargs):
            scope, previous, record = original(*args, **kwargs)
            record["campaign"]["launch_sha256"] = "f" * 64
            return scope, previous, record

        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}), \
                mock.patch.object(cleanup, "finalize", mock.Mock(get_registered=changed)), \
                mock.patch.object(cleanup, "kubernetes", side_effect=AssertionError("unexpected provider call")):
            with self.assertRaisesRegex(ValueError, "terminal campaign authority"):
                self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                     source_config=self.sources)
        self.assertEqual(self.deletions, [])

    def test_failed_worker_readback_prevents_artifact_retirement(self):
        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule"}), \
                mock.patch.object(cleanup, "kubernetes", side_effect=ValueError("worker readback unavailable")):
            with self.assertRaisesRegex(ValueError, "worker readback unavailable"):
                self.cleanup.handoff(self.worker.store, self.campaign_id, self.source_revision,
                                     source_config=self.sources)
        self.assertEqual(self.deletions, [])
        self.assertNotIn("finalization_complete", self.record)

    def test_nonterminal_probe_does_not_run_workload_cleanup(self):
        self.record["expires_at"] = (datetime.datetime.now(datetime.timezone.utc) +
                                     datetime.timedelta(days=1)).isoformat()
        retire = mock.Mock(side_effect=AssertionError("nonterminal worker deletion"))
        self.artifacts.run("manual", retire_workloads=retire)
        retire.assert_not_called()
        self.assertEqual(self.deletions, [])


class CleanupWorkflowTests(unittest.TestCase):
    def test_workflow_passes_private_source_to_scheduled_and_manual_cleanup(self):
        root = Path(__file__).resolve().parents[4]
        workflow = (root / ".github/workflows/insights-poc-finalize.yml").read_text()
        block = workflow.split("- name: Verify selected finalizer identity and protected artifact ledger", 1)[1]
        script = textwrap.dedent(block.split("run: |", 1)[1].split("  billing-reconciliation:", 1)[0])
        command = 'python3() { printf "%s\\n" "$*" >> "$RUNNER_TEMP/calls"; }; ' + script
        for event, action in (("schedule", "probe"), ("workflow_dispatch", "failure")):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as directory:
                result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                                        env={**os.environ, "RUNNER_TEMP": directory, "EVENT": event,
                                             "ACTION": action, "ADP_DEVLAKE_CAMPAIGN_ID": "pilot",
                                             "ADP_DEVLAKE_CAMPAIGN_REVISION": "a" * 40,
                                             "ADP_DEVLAKE_STORE_CONFIG": '{"bucket":"private-store"}',
                                             "ADP_DEVLAKE_BATCH_SOURCE_CONFIG": '{"selection":"private"}',
                                             "ADP_DEVLAKE_NORMAL_COMPLETION": ""}, check=False)
                self.assertEqual(result.returncode, 0, result.stderr)
                arguments = (Path(directory) / "calls").read_text()
                self.assertIn("campaign_cleanup.py", arguments)
                self.assertIn("--source-config " + directory + "/cleanup-source.json", arguments)
                self.assertEqual("--mode manual --action failure" in arguments, event == "workflow_dispatch")
                source = Path(directory) / "cleanup-source.json"
                self.assertEqual(json.loads(source.read_text()), {"selection": "private"})
                self.assertEqual(source.stat().st_mode & 0o077, 0)
