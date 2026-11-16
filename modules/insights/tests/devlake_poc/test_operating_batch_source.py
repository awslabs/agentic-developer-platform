"""Exercise the protected source-to-sealed-batch path with transport doubles."""

import base64
import importlib.util
import io
import json
import hashlib
import os
import subprocess
import sys
import tempfile
import textwrap
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import MagicMock, patch

SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake"
sys.path.insert(0, str(SOURCE))

import billing_source
import checkpoint_store
import collection_result_source
import native_source
import operating_batch_source
import provider_profile_source
import served_result_source


class OperatingBatchSourceTests(unittest.TestCase):
    def setUp(self):
        from modules.insights.tests.devlake_poc.test_checkpoint_store import CheckpointStoreProcessTests
        from modules.insights.tests.devlake_poc.test_collection_result_source import CollectionResultSourceTests
        from modules.insights.tests.devlake_poc.test_s07 import ProviderProfileSourceTests

        self.storage = CheckpointStoreProcessTests("test_separate_process_restore_and_exact_retry")
        self.storage.setUp()
        self.addCleanup(self.storage.doCleanups)
        self.collection = CollectionResultSourceTests("test_distinct_readbacks_correlate_without_a_claimed_pass_or_private_ids")
        self.collection.setUp()
        self.addCleanup(self.collection.doCleanups)
        self.provider = ProviderProfileSourceTests("test_shared_jira_uses_observer_gateway_not_direct_provider_credentials")
        self.provider.setUp()
        self.addCleanup(self.provider.doCleanups)
        profile, self.responses, _, _ = self.provider.shared_jira_fixture()
        job = self.collection.config["job"]
        job.update(tenant_id="t", product_id="p", project_id="q",
                   url="https://gateway.example.test/v1/products/p/projects/q/collection-jobs/job-123")
        self.collection.observed.update(tenant_id="t", product_id="p", project_id="q")
        keys = []
        bindings = {}
        for key in self.collection.batch["source_keys"]:
            source = json.loads(key)
            source.update(TenantID="t", ProjectID="q")
            updated = json.dumps(source, separators=(",", ":"))
            keys.append(updated)
            bindings[updated] = self.collection.batch["source_bindings"][key]
        self.collection.batch.update(source_keys=keys, source_bindings=bindings)
        self.config = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                       "windows": {f"window-{index:02}": json.loads(json.dumps(
                           {"collection": self.collection.config, "profile": profile})) for index in range(12)}}
        self.collection.observed["completed_at"] = (self.storage.start + timedelta(hours=2)).isoformat()
        self.collection.observed["created_at"] = (self.storage.start + timedelta(minutes=30)).isoformat()
        self.collection.observed["attempt_started_at"] = (self.storage.start + timedelta(minutes=45)).isoformat()
        self.storage.write_private(self.storage.pilot / "manifest.json",
                                   {"campaign_id": "pilot-fixture", **self.provider.campaign})
        completed = self.storage.call("publish-initial", self.storage.root)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        spec = importlib.util.spec_from_file_location("fake_s3", self.storage.stub / "boto3.py")
        fake_s3 = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fake_s3)
        self.environment = patch.dict(os.environ, {"TEST_S3_ROOT": str(self.storage.store)})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.store = checkpoint_store.Store(self.storage.config, client=fake_s3.Client())
        self.now = self.storage.start + timedelta(hours=4, minutes=1)

    def collect(self, config, revision):
        return collection_result_source.collect(config, revision,
                                                self.collection.read, self.collection.sealed)

    def profile_read(self, address, authorization, hosts):
        if address not in self.responses:
            raise ValueError("independent provider response unavailable")
        return self.responses[address], "f" * 64

    def profile(self, config, manifest, revision):
        return provider_profile_source.collect_campaign(config, manifest, revision, self.profile_read)

    def pin_inventory(self, storage=collection_result_source.observe_storage):
        return operating_batch_source.publish_inventory(
            self.config, self.store, "pilot-fixture", self.storage.revision, storage=storage)

    def select_workload(self):
        from modules.insights.tests.devlake_poc.test_workload_source import (
            WorkloadSourceTests,
        )

        worker = WorkloadSourceTests("test_admit_assigns_worker_config_and_reads_back_actual_pod")
        worker.setUp()
        worker.job.update(self.collection.config["job"])
        selected = {**worker.config, "sample_count": 1}
        self.config["windows"]["window-00"]["workload"] = selected
        return selected

    def publish(self, config=None, storage=collection_result_source.observe_storage):
        try:
            self.store._read("pilot-fixture", self.storage.revision, "source-inventory")
        except checkpoint_store.MissingSnapshot:
            self.pin_inventory()
        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        return operating_batch_source.publish(self.config if config is None else config,
                                              self.store, root, "pilot-fixture", self.storage.revision, 0,
                                              collection=self.collect, profile=self.profile, storage=storage,
                                              clock=lambda: self.now,
                                              sleeper=lambda _: self.fail("unexpected wait"))

    def test_real_entrypoint_reads_distinct_sources_and_seals_only_observed_facts(self):
        result = self.publish()
        self.assertEqual(result, {"scope": "independent-operating-batch", "status": "incomplete", "replayed": False})
        self.assertEqual(len(self.collection.calls), 3)
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        import base64

        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["reads"], [])
        self.assertIn("first-authorized-served-read", batch["missing"])
        self.assertEqual(batch["source_observations"]["collection"]["observations"]["source_count"], 2)
        self.assertEqual(batch["source_observations"]["collection"]["observations"]["attempt_started_at"],
                         self.collection.observed["attempt_started_at"])
        self.assertEqual(batch["source_observations"]["collection"]["observations"]["job_completed_at"],
                         self.collection.observed["completed_at"])
        self.assertEqual(batch["source_observations"]["collection"]["observations"]["sealed_payload_bytes"], 550)
        self.assertTrue(any("resource" in item for item in batch["missing"]))
        self.assertIn("jira", batch["source_observations"]["profile"]["observations"])
        restored_root = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, restored_root, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertNotEqual(report["status"], "pass")
        restored = json.loads((restored_root / "pilot-fixture" / "window-00.json").read_text())
        self.assertEqual(restored["source_observations"]["collection"]["observations"]["job_completed_at"],
                         self.collection.observed["completed_at"])
        self.assertEqual(restored["source_observations"]["collection"]["observations"]["sealed_payload_bytes"], 550)
        self.assertEqual(report["freshness"]["status"], "incomplete")
        self.assertEqual(report["freshness"]["matched"], 0)
        with patch.object(self, "collect", side_effect=AssertionError("replayed source")):
            self.assertTrue(self.publish()["replayed"])

    def worker_termination(self, sample, assignment):
        completed = self.collection.observed["completed_at"]
        return {"scope": "independent-worker-pod-termination", "source_revision": self.storage.revision,
                "job_uid": assignment["job_uid"], "pod_uid": sample["pod_uid"],
                "container_id_sha256": sample["container_id_sha256"], "image": assignment["image"], "attempt_id_sha256": sample["attempt_id_sha256"],
                "resource_limits": sample["resource_limits"],
                "attempt_started_at": self.collection.observed["attempt_started_at"],
                "attempt_completed_at": completed, "terminated_at": completed}

    def test_selected_worker_samples_enter_sealed_batch_without_an_unearned_resource_pass(self):
        selected = self.select_workload()
        self.pin_inventory()
        assignment = {"job_uid": "selected-worker", "image": "pinned-image"}
        sample = {"scope": "independent-kubernetes-pod-metrics-sample", "source_revision": self.storage.revision,
                  "job_uid": "selected-worker", "image": "pinned-image", "attempt_id_sha256": "a" * 64,
                  "pod_uid": "selected-pod", "container_id_sha256": "b" * 64, "sampled_at": (self.storage.start + timedelta(hours=1)).isoformat(),
                  "vcpu": 0.15, "memory_mib": 128, "resource_limits": {"vcpu": 0.5, "memory_mib": 512}}
        calls = []

        def read_admission(config, store, campaign_id, window, parent, *, allow_create):
            self.assertIs(config, selected)
            self.assertFalse(allow_create)
            calls.append("admission")
            return assignment

        def read_sample(config, admitted, store, campaign_id, window, index, parent, *, read_only):
            self.assertIs(admitted, assignment)
            self.assertTrue(read_only)
            self.assertEqual(index, 0)
            calls.append("sample")
            return sample

        def publish_sample(current_sample=read_sample, termination=None):
            root = Path(tempfile.mkdtemp(dir=self.storage.root))
            return operating_batch_source.publish(
                self.config, self.store, root, "pilot-fixture", self.storage.revision, 0,
                collection=self.collect, profile=self.profile, clock=lambda: self.now,
                sleeper=lambda _: self.fail("unexpected wait"), workload_admit=read_admission,
                workload_sample=current_sample,
                workload_termination=termination or (lambda _, admitted: self.worker_termination(sample, admitted)))

        def missing_sample(*args, **kwargs):
            raise ValueError("selected worker resource sample is missing")

        with self.assertRaisesRegex(ValueError, "selected worker resource sample is missing"):
            publish_sample(missing_sample)
        with self.assertRaisesRegex(ValueError, "selected Product attempt or window"):
            publish_sample(lambda *args, **kwargs: {**sample, "sampled_at":
                           (self.storage.start - timedelta(seconds=1)).isoformat()})
        for invalid in (None, {"vcpu": 2, "memory_mib": float("nan")}, {"vcpu": 0.5}):
            with self.assertRaisesRegex(ValueError, "worker resource limits are invalid"):
                publish_sample(lambda *args, invalid=invalid, **kwargs: {**sample, "resource_limits": invalid})
        for changed in ({"pod_uid": "foreign-pod"}, {"container_id_sha256": "c" * 64},
                        {"terminated_at": (self.storage.start + timedelta(hours=5)).isoformat()}):
            with self.assertRaisesRegex(ValueError, "selected worker Pod termination differs"):
                publish_sample(termination=lambda _, admitted, changed=changed: {
                    **self.worker_termination(sample, admitted), **changed})
        self.assertEqual(publish_sample()["status"], "incomplete")
        self.assertEqual(calls[-2:], ["admission", "sample"])
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["source_observations"]["workload"]["samples"], [sample])
        self.assertEqual(batch["source_observations"]["workload"]["termination"],
                         self.worker_termination(sample, assignment))
        self.assertEqual(batch["source_observations"]["workload"]["resource_limits"],
                         {"vcpu": 0.5, "memory_mib": 512})
        self.assertNotIn("jobs", batch.get("measurements", {}))
        self.assertTrue(any("resource" in item for item in batch["missing"]))
        self.assertNotIn("vcpu", batch.get("measurements", {}))

    def test_scheduled_window_admits_once_and_consumes_the_same_durable_sample(self):
        self.select_workload()
        self.pin_inventory()
        current = [self.storage.start + timedelta(hours=1)]
        calls = []
        assignment = {"job_uid": "selected-worker", "image": "pinned-image"}
        sample = {"scope": "independent-kubernetes-pod-metrics-sample", "source_revision": self.storage.revision,
                  "job_uid": "selected-worker", "image": "pinned-image", "attempt_id_sha256": "a" * 64,
                  "pod_uid": "selected-pod", "container_id_sha256": "b" * 64, "sampled_at": current[0].isoformat(),
                  "resource_limits": {"vcpu": 0.5, "memory_mib": 512}}

        def admit(config, store, campaign_id, window, parent, *, allow_create):
            calls.append(("admit", allow_create))
            return assignment

        def sample_once(config, admitted, store, campaign_id, window, index, parent, *, read_only=False):
            calls.append(("sample", read_only))
            return sample

        def sleep(seconds):
            current[0] = self.storage.start + timedelta(hours=4, minutes=1)

        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        self.assertEqual(operating_batch_source.publish(
            self.config, self.store, root, "pilot-fixture", self.storage.revision, 0,
            collection=self.collect, profile=self.profile, clock=lambda: current[0], sleeper=sleep,
            workload_admit=admit, workload_sample=sample_once,
            workload_termination=lambda _, admitted: self.worker_termination(sample, admitted))["status"], "incomplete")
        self.assertEqual(calls, [("admit", True), ("sample", False),
                                 ("admit", False), ("sample", True)])

    def test_real_workload_source_publishes_and_consumes_sealed_sample(self):
        import workload_source

        from modules.insights.tests.devlake_poc.test_workload_source import (
            WorkloadSourceTests,
        )

        workload = WorkloadSourceTests("test_admit_assigns_worker_config_and_reads_back_actual_pod")
        workload.setUp()
        workload.job.update(self.collection.config["job"])
        workload.worker_config.update(TenantID=workload.job["tenant_id"], JobID=workload.job["job_id"])
        workload.secret["data"]["config.json"] = base64.b64encode(json.dumps(workload.worker_config).encode()).decode()
        workload.product_job.update({key: workload.job[key] for key in
                                     ("tenant_id", "product_id", "project_id", "job_id")})
        workload.test_admit_assigns_worker_config_and_reads_back_actual_pod()
        workload.product_job["created_at"] = (self.storage.start + timedelta(minutes=30)).isoformat()
        workload.product_job["attempt_started_at"] = (self.storage.start + timedelta(minutes=45)).isoformat()
        workload.pod["status"]["startTime"] = (self.storage.start + timedelta(minutes=44)).isoformat()
        workload.metrics = {"metadata": {"namespace": workload.config["namespace"],
                                         "name": workload.pod["metadata"]["name"]},
                            "timestamp": (self.storage.start + timedelta(hours=1, minutes=1)).isoformat(),
                            "window": "5s", "containers": [{"name": "worker",
                                                             "usage": {"cpu": "150m", "memory": "128Mi"}}]}
        selected = {**workload.config, "sample_count": 1}
        self.config["windows"]["window-00"]["workload"] = selected
        self.pin_inventory()
        completed = (self.storage.start + timedelta(hours=2)).replace(microsecond=500000)
        self.collection.observed["completed_at"] = completed.isoformat()
        current = [self.storage.start + timedelta(hours=1)]

        def provider(config, verb, kind, name, body=None):
            return workload.provider(workload.config, verb, kind, name, body)

        def admit(config, store, campaign_id, window, parent, *, allow_create):
            return workload_source.admit(config, store, campaign_id, window, parent,
                                         provider, workload.product, allow_create=allow_create)

        def sample(config, assignment, store, campaign_id, window, index, parent, *, read_only=False):
            return workload_source.persist_sample(config, assignment, store, campaign_id, window,
                                                  index, parent, provider, workload.product,
                                                  read_only=read_only)

        def sleep(seconds):
            current[0] = self.storage.start + timedelta(hours=4, minutes=1)
            workload.product_job.update(state="succeeded", completed_at=self.collection.observed["completed_at"])
            workload.pod["status"].update(phase="Succeeded")
            workload.pod["status"]["containerStatuses"][0].update(
                restartCount=0, state={"terminated": {"exitCode": 0,
                    "startedAt": (self.storage.start + timedelta(minutes=44)).isoformat(),
                    "finishedAt": completed.replace(microsecond=0).isoformat()}})

        altered_termination = [None]

        def termination(config, assignment):
            observed = workload_source.observe_termination(config, assignment, provider, workload.product)
            if altered_termination[0] is not None:
                observed["terminated_at"] = altered_termination[0]
            return observed

        def publish():
            root = Path(tempfile.mkdtemp(dir=self.storage.root))
            return operating_batch_source.publish(
                self.config, self.store, root, "pilot-fixture", self.storage.revision, 0,
                collection=self.collect, profile=self.profile, clock=lambda: current[0], sleeper=sleep,
                workload_admit=admit, workload_sample=sample,
                workload_termination=termination)

        deadline = self.storage.start + timedelta(
            hours=4, minutes=operating_batch_source.resume_campaign.BATCH_GRACE_MINUTES)
        for invalid in (completed.replace(microsecond=0) - timedelta(seconds=1),
                        deadline + timedelta(seconds=1), completed - timedelta(milliseconds=1)):
            with self.subTest(invalid=invalid):
                altered_termination[0] = invalid.isoformat()
                with self.assertRaisesRegex(ValueError, "Pod termination"):
                    publish()
                with self.assertRaises(checkpoint_store.MissingSnapshot):
                    self.store._read("pilot-fixture", self.storage.revision, "batch-00")
        altered_termination[0] = None
        current[0] = deadline
        with self.assertRaisesRegex(ValueError, "missed its window"):
            publish()
        current[0] = deadline - timedelta(minutes=14)
        result = publish()
        self.assertEqual(result["status"], "incomplete")
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["source_observations"]["workload"]["samples"][0]["vcpu"], 0.15)
        self.assertEqual(batch["source_observations"]["workload"]["resource_limits"],
                         {"vcpu": 0.5, "memory_mib": 512})
        self.assertEqual(batch["source_observations"]["workload"]["termination"]["terminated_at"],
                         completed.replace(microsecond=0).isoformat())
        fresh_root = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, fresh_root, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now,
                                             sleeper=lambda _: self.fail("unexpected wait"))
        restored = json.loads((fresh_root / "pilot-fixture" / "window-00.json").read_text())
        self.assertEqual(restored["source_observations"]["workload"]["termination"],
                         batch["source_observations"]["workload"]["termination"])
        self.assertEqual(report["bounds"]["status"], "unavailable")
        self.assertTrue(any("resource" in item for item in batch["missing"]))
        self.assertNotIn("vcpu", batch.get("measurements", {}))

    def test_pending_worker_waits_for_distinct_metrics_readback_then_seals_short_attempt(self):
        import workload_source

        from modules.insights.tests.devlake_poc.test_workload_source import (
            WorkloadSourceTests,
        )

        worker = WorkloadSourceTests("test_admit_assigns_worker_config_and_reads_back_actual_pod")
        worker.setUp()
        worker.job.update(self.collection.config["job"])
        worker.worker_config.update(TenantID=worker.job["tenant_id"], JobID=worker.job["job_id"])
        worker.secret["data"]["config.json"] = base64.b64encode(json.dumps(worker.worker_config).encode()).decode()
        worker.product_job.update({key: worker.job[key] for key in
                                   ("tenant_id", "product_id", "project_id", "job_id")})
        worker.test_admit_assigns_worker_config_and_reads_back_actual_pod()
        worker.assigned = None
        worker.product_job.update(state="pending", created_at=self.collection.observed["created_at"])
        worker.product_job.pop("attempt_id", None)
        worker.product_job.pop("attempt_started_at", None)
        worker.pod["status"]["startTime"] = (self.storage.start + timedelta(hours=1)).isoformat()
        started = (self.storage.start + timedelta(hours=1, seconds=1)).isoformat()
        completed = (self.storage.start + timedelta(hours=1, seconds=20)).isoformat()
        self.collection.observed.update(attempt_started_at=started, completed_at=completed)
        worker.metrics = {"metadata": {"namespace": worker.config["namespace"],
                                       "name": worker.pod["metadata"]["name"]},
                          "timestamp": (self.storage.start + timedelta(hours=1, seconds=15)).isoformat(),
                          "window": "5s", "containers": [{"name": "worker",
                                                          "usage": {"cpu": "150m", "memory": "128Mi"}}]}
        selected = {**worker.config, "sample_count": 1}
        self.config["windows"]["window-00"]["workload"] = selected
        self.pin_inventory()
        current = [self.storage.start + timedelta(hours=1)]
        intervals = []
        metrics_reads = []

        def provider(config, verb, kind, name, body=None):
            if kind == "metrics":
                metrics_reads.append(current[0])
                if len(metrics_reads) == 1:
                    return None
                if len(metrics_reads) == 2:
                    return {**worker.metrics, "timestamp": (self.storage.start + timedelta(hours=1, seconds=3)).isoformat()}
            return worker.provider(worker.config, verb, kind, name, body)

        def admit(config, store, campaign_id, window, parent, *, allow_create):
            return workload_source.admit(config, store, campaign_id, window, parent,
                                         provider, worker.product, allow_create=allow_create)

        def sample(config, assignment, store, campaign_id, window, index, parent, *, read_only=False):
            return workload_source.persist_sample(config, assignment, store, campaign_id, window,
                                                  index, parent, provider, worker.product,
                                                  read_only=read_only)

        def sleep(seconds):
            intervals.append(seconds)
            current[0] += timedelta(seconds=seconds)
            if len(intervals) == 1:
                worker.product_job.update(state="running", attempt_id="native-attempt",
                                          attempt_started_at=started)
            if len(intervals) == 4:
                worker.product_job.update(state="succeeded", completed_at=completed)
                worker.pod["status"].update(phase="Succeeded")
                worker.pod["status"]["containerStatuses"][0].update(
                    restartCount=0, state={"terminated": {"exitCode": 0,
                        "startedAt": (self.storage.start + timedelta(hours=1)).isoformat(),
                        "finishedAt": (self.storage.start + timedelta(hours=1, seconds=21)).isoformat()}})
                current[0] = self.storage.start + timedelta(hours=4, minutes=1)

        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        result = operating_batch_source.publish(
            self.config, self.store, root, "pilot-fixture", self.storage.revision, 0,
            collection=self.collect, profile=self.profile, clock=lambda: current[0], sleeper=sleep,
            workload_admit=admit, workload_sample=sample,
            workload_termination=lambda current, assignment: workload_source.observe_termination(
                current, assignment, provider, worker.product))
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(intervals, [5, 5, 5, 60])
        self.assertEqual(len(metrics_reads), 3)
        self.assertEqual(worker.calls.count(("create", "job")), 2)
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(len(batch["source_observations"]["workload"]["samples"]), 1)
        self.assertNotIn("jobs", batch.get("measurements", {}))

    def test_selected_window_does_not_retry_other_provider_or_identity_failures(self):
        selected = self.select_workload()
        self.pin_inventory()
        current = self.storage.start + timedelta(hours=1)
        for message in ("selected Kubernetes provider readback is unavailable",
                        "worker assignment differs from admitted Product job",
                        "selected worker metrics are not yet available"):
            with self.subTest(message=message):
                calls = []

                def admit(config, store, campaign_id, window, parent, *, allow_create):
                    self.assertIs(config, selected)
                    return {"job_uid": "selected-worker"}

                def sample(config, assignment, store, campaign_id, window, index, parent,
                           *, calls=calls, message=message):
                    calls.append(1)
                    raise ValueError(message)

                with self.assertRaisesRegex(ValueError, message):
                    operating_batch_source.publish(
                        self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                        "pilot-fixture", self.storage.revision, 0,
                        collection=self.collect, profile=self.profile, clock=lambda: current,
                        sleeper=lambda _: self.fail("fatal error was retried"),
                        workload_admit=admit, workload_sample=sample)
                self.assertEqual(calls, [1])
                with self.assertRaises(checkpoint_store.MissingSnapshot):
                    self.store._read("pilot-fixture", self.storage.revision, "batch-00")

    def test_worker_missing_metrics_at_window_boundary_cannot_seal_a_batch(self):
        import workload_source

        self.select_workload()
        self.pin_inventory()
        current = [self.storage.start + timedelta(hours=1)]
        calls = []

        def admit(config, store, campaign_id, window, parent, *, allow_create):
            return {"job_uid": "selected-worker"}

        def sample(config, assignment, store, campaign_id, window, index, parent, *, read_only=False):
            if read_only:
                raise ValueError("selected durable worker resource sample is missing")
            calls.append(1)
            raise workload_source.MetricsNotReady("selected worker metrics are not yet available")

        def sleep(seconds):
            self.assertEqual(seconds, 5)
            current[0] = self.storage.start + timedelta(hours=4, minutes=1)

        with self.assertRaisesRegex(ValueError, "selected durable worker resource sample is missing"):
            operating_batch_source.publish(
                self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                "pilot-fixture", self.storage.revision, 0,
                collection=self.collect, profile=self.profile, clock=lambda: current[0], sleeper=sleep,
                workload_admit=admit, workload_sample=sample)
        self.assertEqual(calls, [1])
        with self.assertRaises(checkpoint_store.MissingSnapshot):
            self.store._read("pilot-fixture", self.storage.revision, "batch-00")

    def test_workload_selection_refuses_foreign_job_or_invalid_sampling_before_pin(self):
        job = self.collection.config["job"]
        selected = self.select_workload()
        for field, value in (("job_id", "foreign"), ("url", "https://other.example.invalid/job"),
                             ("sample_count", None), ("sample_count", False),
                             ("sample_count", 0), ("sample_count", 241)):
            with self.subTest(field=field, value=value):
                selected["job"] = dict(job)
                selected["sample_count"] = 1
                if field == "sample_count":
                    selected[field] = value
                else:
                    selected["job"][field] = value
                with self.assertRaisesRegex(ValueError, "selected worker workload differs"):
                    self.pin_inventory()
                with self.assertRaises(checkpoint_store.MissingSnapshot):
                    self.store._read("pilot-fixture", self.storage.revision, "source-inventory")
        selected["job"] = dict(job)
        selected["sample_count"] = 1
        worker_role = selected.pop("worker_role_arn")
        with self.assertRaisesRegex(ValueError, "pinned Product job and collector workload"):
            self.pin_inventory()
        with self.assertRaises(checkpoint_store.MissingSnapshot):
            self.store._read("pilot-fixture", self.storage.revision, "source-inventory")
        selected["worker_role_arn"] = worker_role
        self.pin_inventory()
        selected["sample_count"] = 2
        with self.assertRaisesRegex(ValueError, "source inventory differs"):
            operating_batch_source.verify_inventory(
                self.config, self.store, "pilot-fixture", self.storage.revision)

    def test_selected_daily_billing_seals_pending_window_before_cost_arrives(self):
        self.config["billing"] = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                                  "account": "000000000000", "role": "billing-reader",
                                  "label": "private-billing", "region": "us-east-1"}
        self.pin_inventory()
        self.assertEqual(self.publish()["status"], "incomplete")
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["source_observations"]["billing"], billing_source.pending(
            self.config["billing"], "pilot-fixture", self.storage.revision,
            self.storage.start, self.storage.start + timedelta(hours=4)))
        self.assertIsNone(batch["measurements"]["cost_usd"]["billed"])
        self.assertIn("billed-cost", batch["missing"])
        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, root, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now,
                                             sleeper=lambda _: self.fail("unexpected wait"))
        self.assertEqual(report["bounds"]["status"], "unavailable")
        self.assertTrue(self.publish()["replayed"])

    def test_delayed_campaign_billing_reconciles_once_without_double_counting_or_cost_pass(self):
        self.config["billing"] = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                                  "account": "000000000000", "role": "billing-reader",
                                  "label": "private-billing", "region": "us-east-1"}
        self.pin_inventory()
        selected = self.config["billing"]
        start = datetime(2026, 11, 1, 16, tzinfo=timezone.utc)
        end = start + timedelta(hours=48)
        now = [end + timedelta(minutes=1)]
        final_digest = "f" * 64
        self.store.client.put_object(
            Bucket=self.store.config["bucket"],
            Key=self.store._key("pilot-fixture", self.storage.revision, "window-10"),
            ExpectedBucketOwner=self.store.config["bucket_owner"], Body=b"prior-window",
            IfNoneMatch="*", ServerSideEncryption="aws:kms",
            SSEKMSKeyId=self.store.config["kms_key_id"])
        estimated = [True]
        altered = [False]
        calls = []

        def read(label, service, operation, *arguments):
            self.assertEqual(label, "private-billing")
            if operation == "list-cost-allocation-tags":
                return {"CostAllocationTags": [{"TagKey": "adp-campaign", "Type": "UserDefined",
                                                 "Status": "Active", "LastUpdatedDate":
                                                 (start - timedelta(days=1)).isoformat()}]}
            calls.append(service)
            if service == "sts":
                return {"Account": "000000000000",
                        "Arn": "arn:aws:sts::000000000000:assumed-role/billing-reader/selected"}
            self.assertEqual((service, operation), ("ce", "get-cost-and-usage"))
            period = json.loads(arguments[arguments.index("--time-period") + 1])
            self.assertEqual(period, {"Start": "2026-11-01", "End": "2026-11-04"})
            return {"ResultsByTime": [{"TimePeriod": {
                "Start": (date(2026, 11, 1) + timedelta(days=index)).isoformat(),
                "End": (date(2026, 11, 2) + timedelta(days=index)).isoformat()},
                "Groups": [], "Estimated": estimated[0],
                "Total": {"UnblendedCost": {"Amount": "1.25", "Unit": "USD"}}}
                for index in range(3)]}

        def billing(config, campaign_id, revision, lower, upper, clock):
            self.assertEqual((lower, upper), (start, end))
            return billing_source.observe(config, campaign_id, revision, lower, upper, clock, read)

        def admitted(root, campaign_id, revision, read_at, allow_expired=False):
            if read_at > start + timedelta(hours=60) and not allow_expired:
                raise ValueError("accepted billing authority expired")
            return Path(root) / campaign_id, {}, {"approved": True, "limits": {
                "total_incremental_budget_usd": 100}}, start

        def private_read(path, kind):
            if kind == "checkpoint":
                return {"cost_usd": {"estimate": None, "billed": None, "basis": "pending"},
                        "query_seconds": [], "jobs": [], "storage_gib_per_cell": []}
            index = int(path.stem.split("-")[-1])
            lower = start + timedelta(hours=index * 4)
            if altered[0] and index == 4:
                lower += timedelta(hours=4)
            return {"batch_id": f"window-{index:02}", "source_revision": self.storage.revision,
                    "source_observations": {"billing": billing_source.pending(
                selected, "pilot-fixture", self.storage.revision, lower, lower + timedelta(hours=4))},
                    "measurements": {"cost_usd": {"estimate": None, "billed": None}},
                    "missing": ["billed-cost"]}

        with patch.object(self.store, "verify_final_chain", return_value=final_digest), \
                patch.object(self.store, "restore", return_value=final_digest) as restore, \
                patch.object(operating_batch_source.resume_campaign, "admitted", side_effect=admitted), \
                patch.object(operating_batch_source.resume_campaign, "_read_private", side_effect=private_read):
            def reconcile():
                root = Path(tempfile.mkdtemp(dir=self.storage.root))
                return operating_batch_source.reconcile_billing(
                    self.config, self.store, root, "pilot-fixture", self.storage.revision,
                    clock=lambda: now[0], billing=billing)

            self.assertEqual(reconcile()["status"], "pending")
            self.assertEqual(calls, ["sts"])
            altered[0] = True
            with self.assertRaisesRegex(ValueError, "pending selection"):
                reconcile()
            altered[0] = False
            self.assertEqual(calls, ["sts"])
            now[0] = datetime(2026, 11, 4, 0, 1, tzinfo=timezone.utc)
            self.assertEqual(reconcile()["status"], "pending")
            self.assertEqual(calls, ["sts", "sts", "ce"])
            estimated[0] = False
            result = reconcile()
            self.assertEqual(result["status"], "unavailable")
            self.assertFalse(result["replayed"])
            saved = json.loads(self.store._read("pilot-fixture", self.storage.revision,
                                               "billing-reconciliation"))
            self.assertEqual(saved["observation"]["tagged_actual_usd"], "3.75")
            self.assertEqual(saved["parent_sha256"], final_digest)
            self.assertEqual(reconcile()["receipt_sha256"], result["receipt_sha256"])
            self.assertEqual(calls, ["sts", "sts", "ce", "sts", "ce"])
            self.assertEqual(restore.call_count, 5)
            now[0] = start + timedelta(hours=60, minutes=1)
            self.assertEqual(reconcile()["receipt_sha256"], result["receipt_sha256"])
            self.assertEqual(calls, ["sts", "sts", "ce", "sts", "ce"])
            self.assertTrue(restore.call_args.kwargs["allow_expired"])
            next(self.storage.store.rglob("billing-reconciliation.json")).unlink()
            late = reconcile()
            self.assertEqual(late["status"], "unavailable")
            self.assertFalse(late["replayed"])
            self.assertTrue(restore.call_args.kwargs["allow_expired"])
            self.assertEqual(calls, ["sts", "sts", "ce", "sts", "ce", "sts", "ce"])

    def configure_storage(self):
        database = self.collection.config["database"]
        database.update(host="db.example.rds.amazonaws.com", database="devlake", resource_id="cluster-EXAMPLE",
                        account="123456789012", region="us-east-1", username="reader", role="observer-role")
        self.config["storage"] = dict(database)
        for sources in self.config["windows"].values():
            sources["collection"]["database"] = dict(database)

    def test_physical_cell_storage_baseline_is_durable_and_feeds_bounds(self):
        self.configure_storage()
        self.physical_bytes = 1073741824
        calls = []

        def observed(database, revision):
            calls.append(self.physical_bytes)
            timestamp = self.storage.start + timedelta(minutes=1) if len(calls) == 1 else self.now - timedelta(minutes=1)
            return collection_result_source.observe_storage(
                database, revision, read=lambda selected: self.physical_bytes, clock=lambda: timestamp)

        with patch.dict(os.environ, {"TEST_LOST_ACK": "1"}):
            pinned = self.pin_inventory(observed)
        self.assertEqual(self.pin_inventory(observed), pinned)
        self.assertEqual(calls, [1073741824])
        with self.assertRaisesRegex(ValueError, "resource measurements"):
            operating_batch_source.preflight(self.config, "pilot-fixture", self.storage.revision)
        self.physical_bytes += 1073741824
        result = self.publish(storage=observed)
        self.assertEqual(result["status"], "incomplete")
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        import base64

        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["measurements"]["storage_gib_per_cell"], [1])
        self.assertEqual(batch["source_observations"]["storage"]["physical_bytes"], 2147483648)
        self.assertIn("billed-cost", batch["missing"])
        self.assertNotIn("Bearer", json.dumps(batch))
        self.assertTrue(self.publish(storage=lambda *_: self.fail("replayed physical readback"))["replayed"])
        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, root, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertEqual(report["bounds"]["status"], "unavailable")
        saved = json.loads((root / "pilot-fixture" / "checkpoint.json").read_text())
        self.assertEqual(saved["storage_gib_per_cell"], [1])
        limits = {"approved": True, "limits": {"worker_vcpu_per_job": 2, "worker_memory_mib_per_job": 4096,
                    "incremental_storage_gib_per_cell": 1, "total_incremental_budget_usd": 100}}
        observations = {"query_seconds": [1], "jobs": [{"vcpu": 1, "memory_mib": 512}],
                        "storage_gib_per_cell": saved["storage_gib_per_cell"],
                        "cost_usd": {"estimate": 1, "billed": 1, "basis": "controlled fixture"}}
        self.assertEqual(operating_batch_source.resume_campaign.campaign.verify_campaign.operating_bounds(
            observations, limits)["status"], "pass")
        limits["limits"]["incremental_storage_gib_per_cell"] = 0.5
        self.assertEqual(operating_batch_source.resume_campaign.campaign.verify_campaign.operating_bounds(
            observations, limits)["status"], "fail")

    def test_partial_storage_breach_survives_sealed_batch_and_fresh_process_resume(self):
        self.configure_storage()
        reads = []

        def observed(database, revision):
            size = (1 if not reads else 12) * 1073741824
            timestamp = self.storage.start + timedelta(minutes=1) if not reads else self.now - timedelta(minutes=1)
            reads.append(size)
            return collection_result_source.observe_storage(
                database, revision, read=lambda selected: size, clock=lambda: timestamp)

        with patch.dict(os.environ, {"TEST_LOST_ACK": "1"}):
            self.pin_inventory(observed)
            self.assertEqual(self.publish(storage=observed)["status"], "incomplete")
        self.assertEqual(reads, [1073741824, 12 * 1073741824])
        reports = []
        checkpoints = []
        self.storage.environment["TEST_LOST_ACK"] = "1"
        for _ in range(2):
            root = Path(tempfile.mkdtemp(dir=self.storage.root))
            completed = self.storage.call("run-window", root, 0)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            directory = root / "pilot-fixture"
            reports.append(json.loads((directory / "report.json").read_text()))
            checkpoints.append((directory / "checkpoint.json").read_bytes())
            batch = json.loads((directory / "window-00.json").read_text())
            self.assertEqual(batch["measurements"]["storage_gib_per_cell"], [11])
            self.assertNotIn("jobs", batch["measurements"])
            self.assertIn("billed-cost", batch["missing"])
            self.assertEqual((reports[-1]["bounds"]["status"], reports[-1]["status"]), ("fail", "fail"))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(checkpoints[0], checkpoints[1])
        self.assertTrue(self.publish(storage=lambda *_: self.fail("replayed physical readback"))["replayed"])

    def test_physical_storage_refuses_missing_foreign_stale_and_changed_size(self):
        self.configure_storage()
        baseline = collection_result_source.observe_storage(
            self.config["storage"], self.storage.revision, read=lambda _: 1000,
            clock=lambda: self.storage.start + timedelta(minutes=1))
        self.pin_inventory(lambda *_: baseline)
        for observed, message in ((None, "physical storage baseline differs"),
                                  ({**baseline, "target_sha256": "f" * 64}, "physical storage baseline differs"),
                                  ({**baseline, "observed_at": (self.storage.start + timedelta(minutes=90)).isoformat()},
                                   "stale or outside"),
                                  ({**baseline, "physical_bytes": 999}, "baseline or current readback differs")):
            with self.subTest(observed=observed):
                with self.assertRaisesRegex(ValueError, message):
                    self.publish(storage=lambda *_: observed)
                with self.assertRaises(checkpoint_store.MissingSnapshot):
                    self.store._read("pilot-fixture", self.storage.revision, "batch-00")
        self.config["storage"]["cell"] = "foreign"
        with self.assertRaisesRegex(ValueError, "source inventory differs"):
            self.publish(storage=lambda *_: self.fail("foreign read"))

    def test_storage_baseline_after_job_creation_refuses_sealed_batch(self):
        self.configure_storage()
        baseline = collection_result_source.observe_storage(
            self.config["storage"], self.storage.revision, read=lambda _: 1000,
            clock=lambda: self.storage.start + timedelta(minutes=1))
        self.pin_inventory(lambda *_: baseline)
        self.collection.observed["created_at"] = (self.storage.start + timedelta(seconds=30)).isoformat()
        current = {**baseline, "observed_at": (self.now - timedelta(minutes=1)).isoformat(),
                   "physical_bytes": 1200}
        with self.assertRaisesRegex(ValueError, "physical storage observation is stale"):
            self.publish(storage=lambda *_: current)
        with self.assertRaises(checkpoint_store.MissingSnapshot):
            self.store._read("pilot-fixture", self.storage.revision, "batch-00")

    def test_batch_consumer_refuses_unqualified_attempt_timing(self):
        observation = self.collect(self.collection.config, self.storage.revision)
        for value in (None, (self.storage.start + timedelta(minutes=10)).isoformat(),
                      (self.storage.start + timedelta(hours=3)).isoformat()):
            with self.subTest(value=value):
                altered = json.loads(json.dumps(observation))
                altered["observations"]["attempt_started_at"] = value
                with patch.object(self, "collect", return_value=altered):
                    with self.assertRaisesRegex(ValueError, "attempt timing|attempt start"):
                        self.publish()
                with self.assertRaises(checkpoint_store.MissingSnapshot):
                    self.store._read("pilot-fixture", self.storage.revision, "batch-00")

    def test_job_completion_outside_frozen_window_refuses_batch_publication(self):
        self.collection.observed["created_at"] = (self.storage.start - timedelta(minutes=5)).isoformat()
        self.collection.observed["attempt_started_at"] = (self.storage.start - timedelta(minutes=2)).isoformat()
        self.collection.observed["completed_at"] = (self.storage.start - timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "outside its selected window"):
            self.publish()
        with self.assertRaises(checkpoint_store.MissingSnapshot):
            self.store._read("pilot-fixture", self.storage.revision, "batch-00")

    def test_sealed_batch_replay_requires_the_same_non_secret_source_selection(self):
        self.publish()
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        import base64

        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertRegex(batch["selection_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("Bearer", json.dumps(batch))
        self.config["windows"]["window-00"]["profile"]["gateway"]["authorization"] = "Bearer rotated"
        self.assertTrue(self.publish()["replayed"])
        self.config["windows"]["window-00"]["collection"]["job"]["job_id"] = "job-foreign"
        with self.assertRaisesRegex(ValueError, "source inventory differs"):
            self.publish()

    def test_source_inventory_survives_fresh_runner_and_rejects_later_window_changes(self):
        with patch.dict(os.environ, {"TEST_LOST_ACK": "1"}):
            original = self.pin_inventory()
        self.assertEqual(self.pin_inventory(), original)
        raw = self.store._read("pilot-fixture", self.storage.revision, "source-inventory")
        self.assertNotIn(b"Bearer", raw)
        self.assertNotIn(b"authorization", raw)
        fresh_store = checkpoint_store.Store(self.storage.config, client=type(self.store.client)())
        operating_batch_source.verify_inventory(self.config, fresh_store, "pilot-fixture", self.storage.revision)
        self.config["windows"]["window-11"]["profile"]["gateway"]["authorization"] = "Bearer rotated"
        operating_batch_source.verify_inventory(self.config, fresh_store, "pilot-fixture", self.storage.revision)
        self.config["windows"]["window-11"]["collection"]["job"]["job_id"] = "job-foreign"
        with self.assertRaisesRegex(ValueError, "source inventory differs"):
            operating_batch_source.verify_inventory(self.config, fresh_store, "pilot-fixture", self.storage.revision)
        with patch.object(self, "collect", side_effect=AssertionError("read before pin check")):
            with self.assertRaisesRegex(ValueError, "source inventory differs"):
                self.publish()

    def test_missing_or_altered_inventory_refuses_before_collection(self):
        self.pin_inventory()
        source = next(self.storage.store.rglob("source-inventory.json"))
        original = source.read_bytes()
        source.write_bytes(original.replace(b"selection_sha256", b"selection_sha25X"))
        with self.assertRaisesRegex(ValueError, "source inventory differs"):
            self.publish()
        source.unlink()
        with self.assertRaisesRegex(checkpoint_store.MissingSnapshot, "missing"):
            operating_batch_source.verify_inventory(self.config, self.store, "pilot-fixture", self.storage.revision)
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))

    def test_changed_scope_or_failed_independent_readback_refuses_publication(self):
        self.pin_inventory()
        self.config["windows"]["window-00"]["profile"]["gateway"]["project_id"] = "foreign"
        with self.assertRaisesRegex(ValueError, "scopes differ"):
            self.publish()
        self.config["windows"]["window-00"]["profile"]["gateway"]["project_id"] = "q"
        self.collection.observed["state"] = "failed"
        with self.assertRaisesRegex(ValueError, "Product job differs"):
            self.publish()
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))

    def test_changed_revision_or_missing_provider_read_refuses_publication(self):
        self.pin_inventory()
        self.config["windows"]["window-00"]["profile"]["source_revision"] = "b" * 40
        with self.assertRaisesRegex(ValueError, "sources are unavailable"):
            self.publish()
        self.config["windows"]["window-00"]["profile"]["source_revision"] = self.storage.revision
        missing = self.config["windows"]["window-00"]["profile"]["providers"]["github"]["url"]
        self.responses.pop(missing)
        with self.assertRaisesRegex(ValueError, "provider response unavailable"):
            self.publish()
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))

    def test_cli_reads_private_config_and_refuses_missing_config_without_batch(self):
        self.pin_inventory()
        source_config = self.storage.root / "source-config.json"
        self.storage.write_private(source_config, self.config)
        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        arguments = ["--config", str(source_config), "--store-config", str(self.storage.config),
                     "--root", str(root), "--campaign-id", "pilot-fixture",
                     "--revision", self.storage.revision, "--window", "0"]
        original = operating_batch_source.publish

        def controlled(config, store, directory, campaign_id, revision, window):
            return original(config, store, directory, campaign_id, revision, window,
                            collection=self.collect, profile=self.profile,
                            clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))

        output = io.StringIO()
        with patch.dict(sys.modules, {"boto3": types.SimpleNamespace(client=lambda service: self.store.client)}), \
                patch.object(operating_batch_source, "publish", side_effect=controlled), \
                redirect_stdout(output):
            self.assertEqual(operating_batch_source.main(arguments), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "incomplete")
        self.assertNotIn("Bearer", output.getvalue())
        self.assertTrue(any(self.storage.store.rglob("batch-00.json")))

        source_config.unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(operating_batch_source.main(arguments), 1)
        self.assertNotIn("Bearer", errors.getvalue())

    def test_billing_reconciliation_cli_and_protected_phase_are_separate_from_windows(self):
        self.config["billing"] = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                                  "account": "000000000000", "role": "billing-reader",
                                  "label": "private-billing", "region": "us-east-1"}
        source_config = self.storage.root / "billing-source.json"
        self.storage.write_private(source_config, self.config)
        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        arguments = ["--config", str(source_config), "--store-config", str(self.storage.config),
                     "--root", str(root), "--campaign-id", "pilot-fixture",
                     "--revision", self.storage.revision, "--reconcile-billing"]
        output = io.StringIO()
        with patch.dict(sys.modules, {"boto3": types.SimpleNamespace(client=lambda service: self.store.client)}), \
                patch.object(operating_batch_source, "reconcile_billing", return_value={
                    "scope": "independent-cumulative-billing", "status": "pending", "replayed": False}) as reconcile, \
                redirect_stdout(output):
            self.assertEqual(operating_batch_source.main(arguments), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "pending")
        self.assertEqual(reconcile.call_args.args[2:5], (root, "pilot-fixture", self.storage.revision))
        workflow = (Path(__file__).resolve().parents[4] / ".github/workflows/devlake-poc-qualify.yml").read_text()
        billing_job = workflow[workflow.index("  billing-reconciliation:"):workflow.index("  qualify:")]
        self.assertIn("inputs.phase == 'billing-reconciliation'", billing_job)
        self.assertIn("--reconcile-billing", billing_job)
        self.assertIn("ADP_DEVLAKE_BATCH_SOURCE_CONFIG: ${{ secrets.ADP_DEVLAKE_BATCH_SOURCE_CONFIG }}", billing_job)
        self.assertNotIn("needs: [window-11]", billing_job)
        finalizer = (Path(__file__).resolve().parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        scheduled = finalizer[finalizer.index("  billing-reconciliation:"):finalizer.index("  closure-receipt:")]
        self.assertIn("github.event_name == 'schedule'", scheduled)
        self.assertIn("ref: ${{ vars.ADP_DEVLAKE_CAMPAIGN_REVISION }}", scheduled)
        self.assertIn("ADP_DEVLAKE_BATCH_SOURCE_CONFIG: ${{ secrets.ADP_DEVLAKE_BATCH_SOURCE_CONFIG }}", scheduled)
        self.assertIn("--reconcile-billing-due", scheduled)
        self.assertIn("--reconcile-billing >", scheduled)
        self.assertIn('verified.get("receipt_sha256") != issued["receipt_sha256"]', scheduled)
        self.assertNotIn("needs: probe", scheduled)
        selection = textwrap.dedent(scheduled.split("        run: |\n", 1)[1].split("      - if:", 1)[0])
        for index, (store_config, source_config, expected) in enumerate((
            ("", "", "present=false"), ("private-store", "", None),
            ("private-store", "private-source", "present=true"))):
            output = self.storage.root / f"billing-selection-{index}.txt"
            output.write_text("")
            result = subprocess.run(["bash", "-e", "-c", selection], capture_output=True, text=True,
                                    env={**os.environ, "ADP_DEVLAKE_STORE_CONFIG": store_config,
                                         "ADP_DEVLAKE_BATCH_SOURCE_CONFIG": source_config,
                                         "GITHUB_OUTPUT": str(output)}, check=False)
            with self.subTest(store_config=bool(store_config), source_config=bool(source_config)):
                self.assertEqual(result.returncode, 0 if expected else 1)
                self.assertEqual(output.read_text().strip(), expected or "")

    def test_protected_workflow_runs_source_before_consuming_batch(self):
        workflow = (Path(__file__).resolve().parents[4] / ".github/workflows/_devlake-poc-window.yml").read_text()
        self.assertIn("ADP_DEVLAKE_BATCH_SOURCE_CONFIG: ${{ secrets.ADP_DEVLAKE_BATCH_SOURCE_CONFIG }}", workflow)
        self.assertLess(workflow.index("operating_batch_source.py"), workflow.index("checkpoint_store.py run-window"))

    def test_protected_startup_refuses_partial_producers_before_fixture_effects(self):
        workflow = (Path(__file__).resolve().parents[4] / ".github/workflows/devlake-poc-qualify.yml").read_text()
        recovery = workflow[workflow.index("  fixture-recovery:"):workflow.index("  window-00:")]
        self.assertLess(recovery.index("operating_batch_source.py"), recovery.index("native_recovery.py"))
        self.assertLess(recovery.index("operating_batch_source.py"), recovery.index("fixture_recovery.py"))
        self.assertLess(recovery.index("--preflight --config"), recovery.index("--pin-inventory --config"))
        self.assertLess(recovery.index("--pin-inventory --config"), recovery.index("fixture_recovery.py \\"))
        self.assertLess(recovery.index("operating_batch_source.py"), recovery.index("checkpoint_store.py publish-initial"))
        source_config = self.storage.root / "preflight-source.json"
        self.storage.write_private(source_config, self.config)
        arguments = ["--preflight", "--config", str(source_config),
                     "--campaign-id", "pilot-fixture", "--revision", self.storage.revision]
        errors = io.StringIO()
        output = io.StringIO()
        with patch.object(checkpoint_store, "Store", side_effect=AssertionError("storage contacted")), \
                patch.object(operating_batch_source, "publish", side_effect=AssertionError("window entered")), \
                redirect_stderr(errors), redirect_stdout(output):
            self.assertEqual(operating_batch_source.main(arguments), 1)
        self.assertIn("source or sealed checkpoint unavailable", errors.getvalue())
        self.assertNotIn("Bearer", errors.getvalue() + output.getvalue())
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "incomplete")
        self.assertIn("window-11:served", report["missing_sources"])
        self.assertIsNone(report["missing_pilot"])

    def test_preflight_does_not_accept_invented_producers_or_changed_pins(self):
        complete = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                    "windows": {f"window-{index:02}": self.config["windows"]["window-00"].copy()
                                for index in range(12)}}
        with self.assertRaisesRegex(ValueError, "served reads"):
            operating_batch_source.preflight(complete, "pilot-fixture", self.storage.revision)
        complete["windows"]["window-11"] = {**complete["windows"]["window-11"],
                                            "served": {"status": "pass"}}
        with self.assertRaisesRegex(ValueError, "inventory"):
            operating_batch_source.preflight(complete, "pilot-fixture", self.storage.revision)
        complete["windows"]["window-11"] = {**self.config["windows"]["window-00"],
                                            "collection": {**self.collection.config,
                                                           "source_revision": "b" * 40}}
        with self.assertRaisesRegex(ValueError, "inventory"):
            operating_batch_source.preflight(complete, "pilot-fixture", self.storage.revision)

    def preflight_inputs(self):
        import criterion_inventory
        import cost_estimate_source

        workload = self.select_workload()
        workload["resource_history"] = {
            "url": "https://metrics.example.test/api/v1/query", "allowed_hosts": ["metrics.example.test"],
            "authorization": "Bearer private-metrics", "cluster": "fixture-cluster"}
        served, _ = self.served_config()
        config = json.loads(json.dumps(self.config))
        ca = self.storage.root / "preflight-ca.pem"
        ca.write_text("fixture-ca")
        database = {"host": "db.example.rds.amazonaws.com", "database": "devlake", "cell": "cell",
                    "resource_id": "cluster-EXAMPLE", "username": "reader", "writer_username": "writer",
                    "ca_path": str(ca), "region": "us-east-1", "account": "123456789012",
                    "role": "observer-role", "worker_role": "worker-role", "label": "selected-reader"}
        for sources in config["windows"].values():
            sources["workload"] = json.loads(json.dumps(workload))
            sources["served"] = json.loads(json.dumps(served))
            sources["collection"]["database"] = json.loads(json.dumps(database))
        config["storage"] = database
        config["billing"] = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                             "account": "123456789012", "role": "billing-observer", "label": "selected-billing",
                             "region": "us-east-1"}
        config[cost_estimate_source.KEY] = {}
        for field in ("definition", "config"):
            path = self.storage.root / ("readiness-" + field + ".json")
            self.storage.write_private(path, {"fixture": "file-availability-only"})
            config[cost_estimate_source.KEY][field] = str(path)
        raw = (SOURCE.parents[3] / criterion_inventory.MAPPING_PATH).read_bytes()
        report = criterion_inventory.inventory(json.loads(raw), self.storage.revision, hashlib.sha256(raw).hexdigest())
        return config, report

    def complete_inventory_fixture(self, report):
        result = json.loads(json.dumps(report))
        for row in result["criteria"]:
            for field in ("live_producer", "independent_live_oracle", "pilot_consumer", "closure_consumer"):
                row[field] = "controlled-inventory-fixture/" + field
            row["missing_pilot_links"] = []
            row["missing_closure_links"] = []
        result.update(status="complete", missing_pilot=[], missing_closure=[])
        return result

    def test_preflight_reports_actual_missing_criteria_instead_of_unconditionally_refusing(self):
        config, report = self.preflight_inputs()
        with self.assertRaises(operating_batch_source.PreflightIncomplete) as caught:
            operating_batch_source.preflight(config, "pilot-fixture", self.storage.revision, inventory=lambda: report)
        observed = caught.exception.report
        self.assertEqual(observed["missing_sources"], [])
        self.assertEqual(observed["missing_pilot"], sorted(report["missing_pilot"]))
        self.assertEqual(observed["missing_closure"], sorted(report["missing_closure"]))
        self.assertEqual((len(observed["missing_pilot"]), len(observed["missing_closure"])), (24, 24))
        self.assertEqual((sum(not criterion.startswith("S14-") for criterion in observed["missing_pilot"]),
                          sum(not criterion.startswith("S14-") for criterion in observed["missing_closure"])),
                         (23, 23))
        self.assertEqual(
            {row["criterion_id"] for row in report["criteria"]} - set(observed["missing_closure"]),
            {"S01-AC-01", "S01-AC-03", "S07-AC-01", "S07-AC-02", "S07-AC-03", "S07-AC-04",
             "S08-AC-01", "S08-AC-02", "S08-AC-03",
             "S09-AC-01", "S09-AC-02", "S09-AC-03",
             "S12-AC-01", "S12-AC-02", "S12-AC-03", "S14-AC-01", "S14-AC-03", "S14-AC-04", "S14-AC-05"} |
            {f"{story}-AC-{number:02}" for story in ("S06", "S13") for number in range(1, 4)},
        )
        self.assertEqual(observed["status"], "incomplete")
        self.assertNotIn("private-", json.dumps(observed))

    def test_preflight_accepts_complete_controlled_inventory_without_collecting_or_mutating(self):
        config, report = self.preflight_inputs()
        report = self.complete_inventory_fixture(report)
        with patch.object(checkpoint_store, "Store", side_effect=AssertionError("storage contacted")), \
                patch.object(collection_result_source, "collect", side_effect=AssertionError("collection entered")), \
                patch.object(provider_profile_source, "collect", side_effect=AssertionError("providers contacted")), \
                patch.object(operating_batch_source, "publish", side_effect=AssertionError("window entered")):
            observed = operating_batch_source.preflight(config, "pilot-fixture", self.storage.revision,
                                                        inventory=lambda: report)
        self.assertEqual(observed["status"], "ready")
        self.assertEqual(observed["scope"], "campaign-source-readiness")
        self.assertEqual(observed["mapping_sha256"], report["mapping_sha256"])
        self.assertEqual(observed["missing_sources"], [])
        self.assertEqual(observed["missing_pilot"], [])
        self.assertEqual(observed["missing_closure"], [])
        self.assertNotIn("outcome", observed)

    def test_preflight_cli_returns_without_falling_through_to_window_execution(self):
        config, report = self.preflight_inputs()
        report = self.complete_inventory_fixture(report)
        path = self.storage.root / "complete-preflight-source.json"
        self.storage.write_private(path, config)
        arguments = ["--preflight", "--config", str(path), "--campaign-id", "pilot-fixture",
                     "--revision", self.storage.revision]
        import criterion_inventory
        output = io.StringIO()
        with patch.object(criterion_inventory, "pinned_inventory", return_value=report), \
                patch.object(checkpoint_store, "Store", side_effect=AssertionError("storage contacted")), \
                patch.object(operating_batch_source, "publish", side_effect=AssertionError("window entered")), \
                redirect_stdout(output):
            self.assertEqual(operating_batch_source.main(arguments), 0)
        self.assertEqual(json.loads(output.getvalue())["status"], "ready")

    def test_preflight_cli_refuses_mixed_actions_before_inventory_or_effects(self):
        path = self.storage.root / "mixed-preflight-source.json"
        self.storage.write_private(path, self.config)
        base = ["--preflight", "--config", str(path), "--campaign-id", "pilot-fixture", "--revision", self.storage.revision]
        for action in (["--pin-inventory"], ["--reconcile-billing"], ["--reconcile-billing-due"],
                       ["--window", "0"], ["--root", str(self.storage.root)], ["--store-config", str(self.storage.config)]):
            with self.subTest(action=action), \
                    patch.object(operating_batch_source, "preflight", side_effect=AssertionError("readiness entered")), \
                    patch.object(checkpoint_store, "Store", side_effect=AssertionError("storage contacted")), \
                    redirect_stderr(io.StringIO()):
                self.assertEqual(operating_batch_source.main(base + action), 1)

    def test_preflight_does_not_promote_incomplete_or_forged_inventory_to_ready(self):
        config, partial = self.preflight_inputs()
        complete = self.complete_inventory_fixture(partial)
        for mutation in ("revision", "missing-row", "duplicate-row", "missing-oracle", "hidden-gap", "wrong-scenario"):
            report = json.loads(json.dumps(complete))
            if mutation == "revision":
                report["source_revision"] = "b" * 40
            elif mutation == "missing-row":
                report["criteria"].pop()
            elif mutation == "duplicate-row":
                report["criteria"][-1] = report["criteria"][0]
            elif mutation == "missing-oracle":
                report["criteria"][0]["independent_live_oracle"] = None
            elif mutation == "hidden-gap":
                report = {**partial, "status": "complete", "missing_pilot": [], "missing_closure": []}
            else:
                report["criteria"][0]["scenario_id"] = "SCN-99"
            with self.subTest(mutation=mutation), self.assertRaisesRegex(ValueError, "inventory"):
                operating_batch_source.preflight(config, "pilot-fixture", self.storage.revision, inventory=lambda: report)

    def test_preflight_requires_every_source_even_with_a_complete_inventory(self):
        original, report = self.preflight_inputs()
        report = self.complete_inventory_fixture(report)
        for field in ("storage", "billing", "cost_estimate", "served", "workload", "resource_history"):
            config = json.loads(json.dumps(original))
            if field in ("served", "workload"):
                del config["windows"]["window-11"][field]
            elif field == "resource_history":
                del config["windows"]["window-11"]["workload"][field]
            else:
                del config[field]
            with self.subTest(field=field), self.assertRaises(operating_batch_source.PreflightIncomplete) as caught:
                operating_batch_source.preflight(config, "pilot-fixture", self.storage.revision, inventory=lambda: report)
            self.assertTrue(any(field in missing for missing in caught.exception.report["missing_sources"]))

    def test_preflight_refuses_foreign_scopes_and_invalid_transport_configuration(self):
        original, report = self.preflight_inputs()
        report = self.complete_inventory_fixture(report)
        for mutation in ("project", "storage", "database-role", "served-url", "provider-url", "history-url", "definition"):
            config = json.loads(json.dumps(original))
            sources = config["windows"]["window-11"]
            if mutation == "project":
                sources["profile"]["gateway"]["tenant_id"] = "foreign"
            elif mutation == "storage":
                config["storage"]["cell"] = "foreign"
            elif mutation == "database-role":
                sources["collection"]["database"]["role"] = sources["collection"]["database"]["worker_role"]
            elif mutation == "served-url":
                sources["served"]["gateway"]["url"] = "http://gateway.example.test/results"
            elif mutation == "provider-url":
                sources["profile"]["providers"]["github"]["url"] = "https://foreign.example.test/provider"
            elif mutation == "history-url":
                sources["workload"]["resource_history"]["url"] = "http://metrics.example.test/api/v1/query"
            else:
                config["cost_estimate"]["definition"] = str(self.storage.root / "missing-private-definition.json")
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                operating_batch_source.preflight(config, "pilot-fixture", self.storage.revision, inventory=lambda: report)

    def test_preflight_never_echoes_invalid_identity_or_private_config_errors(self):
        path = self.storage.root / "redacted-preflight-source.json"
        for revision, campaign_id in (("private-sensitive-value", "pilot-fixture"),
                                      (self.storage.revision, "invalid/private-sensitive-value")):
            config = json.loads(json.dumps(self.config))
            config.update(source_revision=revision, campaign_id=campaign_id)
            self.storage.write_private(path, config)
            output, errors = io.StringIO(), io.StringIO()
            with redirect_stdout(output), redirect_stderr(errors):
                result = operating_batch_source.main(["--preflight", "--config", str(path),
                    "--campaign-id", campaign_id, "--revision", revision])
            self.assertEqual(result, 1)
            self.assertEqual(output.getvalue(), "")
            self.assertNotIn("private-sensitive-value", errors.getvalue())

    def test_preflight_missing_inventory_is_reported_by_cli_without_exposing_sources(self):
        import criterion_inventory

        config, inventory = self.preflight_inputs()
        path = self.storage.root / "missing-inventory-source.json"
        self.storage.write_private(path, config)
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(criterion_inventory, "pinned_inventory", return_value=inventory), \
                redirect_stdout(output), redirect_stderr(errors):
            result = operating_batch_source.main(["--preflight", "--config", str(path),
                "--campaign-id", "pilot-fixture", "--revision", self.storage.revision])
        self.assertEqual(result, 1)
        report = json.loads(output.getvalue())
        self.assertEqual(report["missing_pilot"], sorted(inventory["missing_pilot"]))
        self.assertEqual(report["missing_closure"], sorted(inventory["missing_closure"]))
        self.assertNotIn("private-", output.getvalue() + errors.getvalue())
        self.assertNotIn("example.test", output.getvalue() + errors.getvalue())

    def served_config(self):
        update = self.storage.updates[0]
        reference = {"tenant_id": "t", "project_id": "q", "source_connection_id": "source-github",
                     "record_type": "work", "record_id": "issue-1", "record_revision": update["revision"]}
        gateway = {"tenant_id": "t", "project_id": "q", "product_id": "p",
                   "authorization": "Bearer private-actor", "allowed_hosts": ["gateway.example.test"],
                   "dataset_version": "snapshot-v1", "as_of": self.now.isoformat()}
        gateway["url"] = ("https://gateway.example.test/engineering-insights/v1/projects/q/results?" +
                          urlencode({"view": "business_context", "product_id": "p",
                                     "as_of": gateway["as_of"], "limit": "100"}))
        self.storage.frozen["updates"][0]["result_ref"] = reference.copy()
        config = {"source_revision": self.storage.revision, "gateway": gateway,
                  "bindings": {update["update_id"]: reference}}
        response = {"schema_version": "results/1.0", "view": "business_context", "coverage": "complete",
                    "project_id": "q", "product_id": "p", "dataset_version": "snapshot-v1",
                    "as_of": gateway["as_of"], "next_cursor": None,
                    "contexts": [{"subject_ref": reference.copy(), "product_refs": [
                        {"tenant_id": "t", "project_id": "q", "record_type": "product", "record_id": "p"}]}]}
        return config, response

    def two_served_results(self):
        config, response = self.served_config()
        update = self.storage.frozen["updates"][1]
        reference = {**next(iter(config["bindings"].values())), "record_id": "issue-2",
                     "record_revision": update["revision"]}
        update["result_ref"] = reference.copy()
        config["bindings"][update["update_id"]] = reference
        response["contexts"].append({"subject_ref": reference.copy(),
                                     "product_refs": response["contexts"][0]["product_refs"]})
        return config, response

    def repin_initial(self):
        from campaign import _digest

        self.storage.write_private(self.storage.pilot / "frozen.json", self.storage.frozen)
        self.storage.launch["frozen_sha256"] = _digest(self.storage.frozen)
        self.storage.write_private(self.storage.pilot / "launch.json", self.storage.launch)
        next(self.storage.store.rglob("initial.json")).unlink()
        completed = self.storage.call("publish-initial", self.storage.root)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_authorized_served_result_flows_through_batch_checkpoint_and_consumer(self):
        config, response = self.served_config()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        calls = []

        def read(url, authorization, hosts):
            calls.append(url)
            self.assertEqual(authorization, "Bearer private-actor")
            self.assertEqual(hosts, ["gateway.example.test"])
            return response, "f" * 64

        def served(source, frozen, revision):
            elapsed = iter((10.0, 10.2, 11.0, 11.3))
            return served_result_source.collect(source, frozen, revision, read=read,
                                                clock=lambda: self.now, timer=lambda: next(elapsed))

        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        result = operating_batch_source.publish(self.config, self.store, root, "pilot-fixture",
                                                self.storage.revision, 0, collection=self.collect,
                                                profile=self.profile, served=served,
                                                clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(calls), 2)
        restored = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, restored, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertEqual(report["freshness"]["matched"], 1)
        self.assertNotEqual(report["status"], "pass")
        self.assertEqual(report["bounds"]["status"], "unavailable")
        checkpoint = json.loads((restored / "pilot-fixture" / "checkpoint.json").read_text())
        self.assertAlmostEqual(checkpoint["query_seconds"][0], 0.2)
        self.assertAlmostEqual(checkpoint["query_seconds"][1], 0.3)
        self.assertEqual(checkpoint["jobs"], [])
        self.assertIsNone(checkpoint["cost_usd"])
        self.assertTrue(operating_batch_source.publish(
            self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
            self.storage.revision, 0, collection=self.collect, profile=self.profile,
            served=lambda *_: self.fail("replayed source"),
            clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))["replayed"])

    def test_two_frozen_updates_share_one_durable_served_poll_timing(self):
        config, response = self.two_served_results()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        calls = []

        def served(source, frozen, revision):
            elapsed = iter((10.0, 10.2, 11.0, 11.3))
            return served_result_source.collect(
                source, frozen, revision,
                read=lambda address, authorization, hosts: (calls.append(address) or response, "f" * 64),
                clock=lambda: self.now, timer=lambda: next(elapsed))

        root = Path(tempfile.mkdtemp(dir=self.storage.root))
        result = operating_batch_source.publish(
            self.config, self.store, root, "pilot-fixture", self.storage.revision, 0,
            collection=self.collect, profile=self.profile, served=served,
            clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(calls), 2)
        restored = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, restored, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now, sleeper=lambda _: self.fail("late wait"))
        self.assertEqual(report["freshness"]["matched"], 2)
        checkpoint = json.loads((restored / "pilot-fixture" / "checkpoint.json").read_text())
        self.assertEqual(len(checkpoint["reads"]), 2)
        self.assertEqual(len(checkpoint["query_seconds"]), 2)
        self.assertAlmostEqual(checkpoint["query_seconds"][0], 0.2)
        self.assertAlmostEqual(checkpoint["query_seconds"][1], 0.3)
        self.assertEqual(report["bounds"]["status"], "unavailable")

    def test_conflicting_durable_timings_for_same_served_poll_refuse_batch(self):
        config, response = self.two_served_results()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        parent = self.store.verify_chain("pilot-fixture", self.storage.revision, -1)
        _, _, persist = operating_batch_source._served_receipts(
            self.store, "pilot-fixture", self.storage.revision, 0, parent,
            self.storage.frozen, config, lambda: self.now)
        elapsed = iter((10.0, 10.2, 11.0, 11.3))
        observed = served_result_source.collect(
            config, self.storage.frozen, self.storage.revision,
            read=lambda *_: (response, "f" * 64), clock=lambda: self.now, timer=lambda: next(elapsed))
        self.assertEqual(len(observed["reads"]), 2)
        for index, read in enumerate(observed["reads"]):
            persist(read["update_id"], read, [0.2 + index, 0.3 + index])
        with self.assertRaisesRegex(ValueError, "served poll durations differ"):
            operating_batch_source.publish(
                self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                "pilot-fixture", self.storage.revision, 0,
                collection=self.collect, profile=self.profile, served=lambda *_: observed,
                clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))

    def test_served_source_refuses_foreign_incomplete_and_changed_snapshots(self):
        config, response = self.served_config()

        def collect(read):
            return served_result_source.collect(config, self.storage.frozen, self.storage.revision,
                                                read=read, clock=lambda: self.now)

        response["contexts"][0]["subject_ref"]["record_revision"] = "foreign"
        self.assertEqual(collect(lambda *_: (response, "f" * 64))["reads"], [])
        response["contexts"][0]["subject_ref"]["record_revision"] = "r1"
        response["next_cursor"] = "another-page"
        with self.assertRaisesRegex(ValueError, "incomplete"):
            collect(lambda *_: (response, "f" * 64))
        response["next_cursor"] = None
        counter = iter(("f" * 64, "e" * 64))
        with self.assertRaisesRegex(ValueError, "changed"):
            collect(lambda *_: (response, next(counter)))
        elapsed = iter((0.0, float("nan"), 1.0, 2.0))
        with self.assertRaisesRegex(ValueError, "duration"):
            served_result_source.collect(config, self.storage.frozen, self.storage.revision,
                                         read=lambda *_: (response, "f" * 64), clock=lambda: self.now,
                                         timer=lambda: next(elapsed))
        config["bindings"][self.storage.updates[0]["update_id"]]["record_revision"] = "forged"
        with self.assertRaisesRegex(ValueError, "frozen"):
            collect(lambda *_: self.fail("read before validation"))

    def test_early_served_read_survives_interruption_and_fresh_runner(self):
        config, response = self.served_config()
        self.storage.frozen["updates"][0]["source_at"] = (
            self.storage.start + timedelta(minutes=4)).isoformat()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        first_visible = self.storage.start + timedelta(minutes=5)
        self.now = self.storage.start + timedelta(minutes=3)
        queries = []

        def read(url, authorization, hosts):
            queries.append(self.now)
            if self.now < first_visible:
                return {**response, "contexts": []}, "e" * 64
            return response, "f" * 64

        def served(source, frozen, revision):
            elapsed = iter((0.0, 0.1, 0.2, 0.3))
            return served_result_source.collect(source, frozen, revision, read=read,
                                                clock=lambda: self.now, timer=lambda: next(elapsed))

        def sleep_until_interrupt(seconds):
            self.assertLessEqual(seconds, 60)
            self.now += timedelta(seconds=seconds)
            if self.now > first_visible:
                raise InterruptedError("runner stopped after first durable read")

        with self.assertRaisesRegex(InterruptedError, "runner stopped"):
            operating_batch_source.publish(self.config, self.store,
                                           Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
                                           self.storage.revision, 0, collection=self.collect,
                                           profile=self.profile, served=served,
                                           clock=lambda: self.now, sleeper=sleep_until_interrupt)
        self.assertIn(first_visible, queries)
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))
        stage = "served-00-" + hashlib.sha256(self.storage.updates[0]["update_id"].encode()).hexdigest()
        receipt = json.loads(self.store._read("pilot-fixture", self.storage.revision, stage))
        self.assertEqual(receipt["read"]["read_at"], first_visible.isoformat())

        def sleep_to_boundary(seconds):
            self.assertLessEqual(seconds, 60)
            self.now += timedelta(seconds=seconds)

        fresh_store = checkpoint_store.Store(self.storage.config, client=type(self.store.client)())
        result = operating_batch_source.publish(self.config, fresh_store,
                                                Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
                                                self.storage.revision, 0, collection=self.collect,
                                                profile=self.profile, served=served,
                                                clock=lambda: self.now, sleeper=sleep_to_boundary)
        self.assertEqual(result["status"], "incomplete")
        sealed = json.loads(self.store._read("pilot-fixture", self.storage.revision, "batch-00"))
        import base64

        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["reads"][0]["read_at"], first_visible.isoformat())
        self.assertEqual(len(batch["measurements"]["query_seconds"]), 2)
        restored = Path(tempfile.mkdtemp(dir=self.storage.root))
        report = checkpoint_store.run_window(self.store, restored, "pilot-fixture", self.storage.revision,
                                             0, clock=lambda: self.now, sleeper=lambda _: self.fail("late wait"))
        self.assertEqual(report["freshness"]["lag_minutes"][self.storage.updates[0]["update_id"]], 1)

    def test_public_api_path_reads_pinned_results_through_native_transport(self):
        config, result = self.served_config()
        gateway = config["gateway"]
        gateway["url"] = gateway["url"].replace("/engineering-insights/", "/api/engineering-insights/")
        response = MagicMock()
        response.status = 200
        response.read.return_value = json.dumps(result).encode()
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = response
        with patch.object(native_source, "build_opener", return_value=opener):
            observed = served_result_source.collect(config, self.storage.frozen,
                                                    self.storage.revision, clock=lambda: self.now)
        self.assertEqual(len(observed["reads"]), 1)
        self.assertEqual(opener.open.call_count, 2)
        for call in opener.open.call_args_list:
            request = call.args[0]
            self.assertEqual(request.full_url, gateway["url"])
            self.assertEqual(request.get_header("Authorization"), "Bearer private-actor")
        original = gateway["url"]
        for path in ("/api/extra/engineering-insights/", "/api/engineering-insights/v2/"):
            with self.subTest(path=path):
                gateway["url"] = original.replace("/api/engineering-insights/", path)
                with self.assertRaisesRegex(ValueError, "URL required"):
                    served_result_source.collect(config, self.storage.frozen,
                                                 self.storage.revision,
                                                 read=lambda *_: self.fail("invalid path read"))

    def test_only_authenticated_projection_pending_is_retryable(self):
        from urllib.error import HTTPError

        config, response = self.served_config()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.now = self.storage.start + timedelta(hours=3, minutes=59)
        pending = {"error": {"code": "projection_pending", "message": "Result unavailable"}}

        def reject(code, body):
            def open_request(*_args, **_kwargs):
                raise HTTPError(config["gateway"]["url"], code, "unavailable", {},
                                io.BytesIO(json.dumps(body).encode()))
            with patch.object(native_source, "build_opener", return_value=types.SimpleNamespace(open=open_request)):
                return native_source.gateway_read(config["gateway"]["url"],
                                                  config["gateway"]["authorization"],
                                                  config["gateway"]["allowed_hosts"])

        with self.assertRaises(native_source.ProjectionPending):
            reject(409, pending)
        config["gateway"]["url"] = config["gateway"]["url"].replace(
            "/engineering-insights/", "/api/engineering-insights/")
        self.pin_inventory()
        with self.assertRaises(native_source.ProjectionPending):
            reject(409, pending)
        for code, body in ((403, pending), (409, {"error": {"code": "unauthorized"}})):
            with self.subTest(code=code, body=body), self.assertRaisesRegex(ValueError, "unavailable"):
                reject(code, body)

        calls = []

        def served(source, frozen, revision):
            calls.append(self.now)
            if len(calls) == 1:
                raise native_source.ProjectionPending("still publishing")
            return served_result_source.collect(source, frozen, revision,
                                                read=lambda *_: (response, "f" * 64), clock=lambda: self.now)

        def sleep_to_boundary(seconds):
            self.assertLessEqual(seconds, 60)
            self.now += timedelta(seconds=seconds)

        result = operating_batch_source.publish(
            self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
            self.storage.revision, 0, collection=self.collect, profile=self.profile, served=served,
            clock=lambda: self.now, sleeper=sleep_to_boundary)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(calls), 2)

    def test_pending_at_boundary_does_not_publish_batch(self):
        config, _ = self.served_config()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        def pending(*_):
            raise native_source.ProjectionPending("pending")
        with self.assertRaisesRegex(ValueError, "remained pending"):
            operating_batch_source.publish(
                self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
                self.storage.revision, 0, collection=self.collect, profile=self.profile,
                served=pending, clock=lambda: self.now,
                sleeper=lambda _: self.fail("unexpected wait"))
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))

    def test_altered_durable_served_receipt_refuses_restart(self):
        config, response = self.served_config()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        served = lambda source, frozen, revision: served_result_source.collect(
            source, frozen, revision, read=lambda *_: (response, "f" * 64), clock=lambda: self.now)

        def interrupted_collection(*_):
            raise InterruptedError("after receipt")

        with self.assertRaisesRegex(InterruptedError, "after receipt"):
            operating_batch_source.publish(self.config, self.store,
                                           Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
                                           self.storage.revision, 0,
                                           collection=interrupted_collection,
                                           profile=self.profile, served=served,
                                           clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected wait"))
        self.assertFalse(any(self.storage.store.rglob("batch-00.json")))
        receipt = next(self.storage.store.rglob("served-00-*.json"))
        original = json.loads(receipt.read_text())
        for field, changed in (("parent_sha256", "0" * 64),
                               ("selection_sha256", "0" * 64),
                               ("read_at", (self.now + timedelta(minutes=5)).isoformat())):
            with self.subTest(field=field):
                document = json.loads(json.dumps(original))
                target = document["read"] if field == "read_at" else document
                target[field] = changed
                receipt.write_text(json.dumps(document, sort_keys=True, separators=(",", ":")))
                with self.assertRaisesRegex(ValueError, "served read receipt"):
                    operating_batch_source.publish(self.config, self.store,
                                                   Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
                                                   self.storage.revision, 0, collection=self.collect,
                                                   profile=self.profile, served=served,
                                                   clock=lambda: self.now,
                                                   sleeper=lambda _: self.fail("unexpected wait"))
        receipt.write_text(json.dumps(original, sort_keys=True, separators=(",", ":")))

    def test_lost_served_receipt_acknowledgement_reuses_persisted_first_read(self):
        config, response = self.served_config()
        self.repin_initial()
        self.config["windows"]["window-00"]["served"] = config
        self.pin_inventory()
        served = lambda source, frozen, revision: served_result_source.collect(
            source, frozen, revision, read=lambda *_: (response, "f" * 64), clock=lambda: self.now)
        with patch.dict(os.environ, {"TEST_LOST_ACK": "1"}):
            result = operating_batch_source.publish(self.config, self.store,
                                                    Path(tempfile.mkdtemp(dir=self.storage.root)), "pilot-fixture",
                                                    self.storage.revision, 0, collection=self.collect,
                                                    profile=self.profile, served=served,
                                                    clock=lambda: self.now,
                                                    sleeper=lambda _: self.fail("unexpected wait"))
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(list(self.storage.store.rglob("served-00-*.json"))), 1)
        self.assertEqual(len(list(self.storage.store.rglob("batch-00.json"))), 1)


    def test_delayed_billing_restores_real_chain_and_reconciles_lost_ack(self):
        self.check_delayed_billing_restore(storage_gib=1, expected_status="unavailable")

    def test_delayed_billing_preserves_known_resource_failure_and_replays_it(self):
        self.check_delayed_billing_restore(storage_gib=11, expected_status="fail")

    def check_delayed_billing_restore(self, storage_gib, expected_status):
        selected = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                    "account": "000000000000", "role": "billing-reader",
                    "label": "private-billing", "region": "us-east-1"}
        self.config["billing"] = selected
        start = self.storage.start
        end = start + timedelta(hours=48)
        period = billing_source.billing_period(start, end)
        ready = datetime.fromisoformat(period["End"]).replace(tzinfo=timezone.utc) + timedelta(minutes=1)
        self.storage.launch["expires_at"] = (start + timedelta(hours=80)).isoformat()
        self.storage.write_private(self.storage.pilot / "launch.json", self.storage.launch)
        private_config = json.loads(self.storage.config.read_text())
        private_config["prefix"] = "checkpoint-billing-restore"
        self.storage.write_private(self.storage.config, private_config)
        self.store = checkpoint_store.Store(self.storage.config, client=type(self.store.client)())
        published = self.storage.call("publish-initial", self.storage.root)
        self.assertEqual(published.returncode, 0, published.stderr)
        self.pin_inventory()
        self.assertEqual(operating_batch_source.reconcile_billing_due(
            self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
            "pilot-fixture", self.storage.revision,
            clock=lambda: start + timedelta(hours=4, minutes=1))["status"], "not-ready")

        for window in range(12):
            batch = json.loads(json.dumps(self.storage.batches[window]))
            batch["source_revision"] = self.storage.revision
            if window == 0:
                batch["measurements"]["storage_gib_per_cell"] = [storage_gib]
            lower = start + timedelta(hours=4 * window)
            batch["source_observations"] = {"billing": billing_source.pending(
                selected, "pilot-fixture", self.storage.revision, lower, lower + timedelta(hours=4))}
            batch.setdefault("measurements", {})["cost_usd"] = {
                "estimate": None, "billed": None, "basis": "pending"}
            batch["missing"] = ["billed-cost"]
            self.storage.write_private(self.storage.pilot / f"window-{window:02}.json", batch)
            parent = self.store.verify_chain("pilot-fixture", self.storage.revision, window - 1)
            self.store.publish(self.storage.root, "pilot-fixture", self.storage.revision,
                               "batch", window, parent_digest=parent)
            checkpoint_store.run_window(
                self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                "pilot-fixture", self.storage.revision, window,
                clock=lambda index=window: start + timedelta(hours=(index + 1) * 4, minutes=15))
            if window == 4:
                midway = start + timedelta(hours=20, minutes=20)
                midway_root = Path(tempfile.mkdtemp(dir=self.storage.root))
                self.assertEqual(operating_batch_source.reconcile_billing_due(
                    self.config, self.store, midway_root, "pilot-fixture", self.storage.revision,
                    clock=lambda: midway)["status"], "not-ready")
                restored = json.loads((midway_root / "pilot-fixture" / "checkpoint.json").read_text())
                self.assertEqual(set(restored["batches"]),
                                 {f"window-{index:02}" for index in range(5)})
                inventory = next(self.storage.store.rglob("source-inventory.json"))
                intermediate = next(self.storage.store.rglob("batch-02.json"))
                for source_path, original_marker, changed_marker, expected_error in (
                        (inventory, b'"selection_sha256":"', b'"selection_sha256":"0',
                         "selected source inventory differs"),
                        (intermediate, b'"stage":"batch-02"', b'"stage":"batch-01"',
                         "checkpoint chain")):
                    original_bytes = source_path.read_bytes()
                    changed_bytes = original_bytes.replace(original_marker, changed_marker)
                    self.assertNotEqual(changed_bytes, original_bytes)
                    restore = self.store.restore

                    def change_after_restore(*arguments, **options):
                        digest = restore(*arguments, **options)
                        source_path.write_bytes(changed_bytes)
                        return digest

                    try:
                        with patch.object(self.store, "restore", side_effect=change_after_restore):
                            with self.assertRaisesRegex(ValueError, expected_error):
                                operating_batch_source.reconcile_billing_due(
                                    self.config, self.store,
                                    Path(tempfile.mkdtemp(dir=self.storage.root)),
                                    "pilot-fixture", self.storage.revision, clock=lambda: midway)
                    finally:
                        source_path.write_bytes(original_bytes)
                original_intermediate = intermediate.read_bytes()
                intermediate.write_bytes(original_intermediate.replace(b'"stage":"batch-02"',
                                                               b'"stage":"batch-01"'))
                try:
                    with self.assertRaisesRegex(ValueError, "checkpoint chain"):
                        operating_batch_source.reconcile_billing_due(
                            self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                            "pilot-fixture", self.storage.revision, clock=lambda: midway)
                finally:
                    intermediate.write_bytes(original_intermediate)
                sealed = next(self.storage.store.rglob("window-02.json"))
                missing_sealed = sealed.read_bytes()
                sealed.unlink()
                try:
                    with self.assertRaisesRegex(ValueError, "checkpoint chain has a gap"):
                        operating_batch_source.reconcile_billing_due(
                            self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                            "pilot-fixture", self.storage.revision, clock=lambda: midway)
                finally:
                    sealed.write_bytes(missing_sealed)
        final_digest = self.store.verify_final_chain("pilot-fixture", self.storage.revision)
        calls = []
        estimated = [True]

        def read(label, service, operation, *arguments):
            self.assertEqual(label, "private-billing")
            if operation == "list-cost-allocation-tags":
                return {"CostAllocationTags": [{"TagKey": "adp-campaign", "Type": "UserDefined",
                                                 "Status": "Active", "LastUpdatedDate":
                                                 (start - timedelta(days=1)).isoformat()}]}
            calls.append(service)
            if service == "sts":
                return {"Account": selected["account"], "Arn":
                        "arn:aws:sts::000000000000:assumed-role/billing-reader/selected"}
            self.assertEqual((service, operation), ("ce", "get-cost-and-usage"))
            self.assertEqual(json.loads(arguments[arguments.index("--time-period") + 1]), period)
            first = date.fromisoformat(period["Start"])
            days = (date.fromisoformat(period["End"]) - first).days
            return {"ResultsByTime": [{"TimePeriod": {
                "Start": (first + timedelta(days=index)).isoformat(),
                "End": (first + timedelta(days=index + 1)).isoformat()},
                "Groups": [], "Estimated": estimated[0],
                "Total": {"UnblendedCost": {"Amount": "1.25", "Unit": "USD"}}}
                for index in range(days)]}

        def billing(config, campaign_id, revision, lower, upper, clock):
            return billing_source.observe(config, campaign_id, revision, lower, upper, clock, read)

        source_config = self.storage.root / "billing-source.json"
        self.storage.write_private(source_config, self.config)
        due = operating_batch_source.reconcile_billing_due

        def via_entrypoint():
            output = io.StringIO()
            arguments = ["--config", str(source_config), "--store-config", str(self.storage.config),
                         "--root", str(Path(tempfile.mkdtemp(dir=self.storage.root))),
                         "--campaign-id", "pilot-fixture", "--revision", self.storage.revision,
                         "--reconcile-billing-due"]
            with patch.dict(sys.modules, {"boto3": types.SimpleNamespace(client=lambda service: type(self.store.client)())}), \
                    patch.object(operating_batch_source, "reconcile_billing_due",
                                 side_effect=lambda *args: due(*args, clock=lambda: ready, billing=billing)), \
                    redirect_stdout(output):
                self.assertEqual(operating_batch_source.main(arguments), 0)
            return json.loads(output.getvalue())

        def reconcile(store):
            return operating_batch_source.reconcile_billing_due(
                self.config, store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                "pilot-fixture", self.storage.revision, clock=lambda: ready, billing=billing)

        ancestor = next(self.storage.store.rglob("batch-04.json"))
        original_ancestor = ancestor.read_bytes()
        ancestor.unlink()
        with self.assertRaisesRegex(checkpoint_store.MissingSnapshot, "missing"):
            reconcile(self.store)
        ancestor.write_bytes(original_ancestor)
        changed_ancestor = original_ancestor.replace(b'"stage":"batch-04"', b'"stage":"batch-03"')
        self.assertNotEqual(changed_ancestor, original_ancestor)
        ancestor.write_bytes(changed_ancestor)
        with self.assertRaisesRegex(ValueError, "chain identity"):
            reconcile(self.store)
        ancestor.write_bytes(original_ancestor)
        self.assertEqual(calls, [])
        self.assertEqual(via_entrypoint()["status"], "pending")
        self.assertFalse(any(self.storage.store.rglob("billing-reconciliation.json")))
        estimated[0] = False
        inventory = next(self.storage.store.rglob("source-inventory.json"))
        original_inventory = inventory.read_bytes()
        before_calls = list(calls)
        estimated[0] = True

        def pending_with_changed_inventory(*arguments):
            try:
                billing(*arguments)
            except billing_source.BillingPending:
                inventory.write_bytes(original_inventory.replace(b'"selection_sha256":"',
                                                              b'"selection_sha256":"0'))
                raise

        try:
            with self.assertRaisesRegex(ValueError, "selected source inventory differs"):
                operating_batch_source.reconcile_billing(
                    self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                    "pilot-fixture", self.storage.revision, clock=lambda: ready,
                    billing=pending_with_changed_inventory)
            self.assertFalse(any(self.storage.store.rglob("billing-reconciliation.json")))
        finally:
            inventory.write_bytes(original_inventory)
            calls[:] = before_calls

        final_window = next(self.storage.store.rglob("window-11.json"))
        original_final_window = final_window.read_bytes()
        self.assertIn(b'"stage":"window-11"', original_final_window)

        def pending_with_changed_final(*arguments):
            try:
                billing(*arguments)
            except billing_source.BillingPending:
                final_window.write_bytes(original_final_window.replace(b'"stage":"window-11"',
                                                                     b'"stage":"window-10"'))
                raise

        try:
            with self.assertRaisesRegex(ValueError, "checkpoint chain"):
                operating_batch_source.reconcile_billing(
                    self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                    "pilot-fixture", self.storage.revision, clock=lambda: ready,
                    billing=pending_with_changed_final)
            self.assertFalse(any(self.storage.store.rglob("billing-reconciliation.json")))
        finally:
            final_window.write_bytes(original_final_window)
            calls[:] = before_calls

        billing_now = [ready]

        def pending_past_expiry(*arguments):
            try:
                billing(*arguments)
            except billing_source.BillingPending:
                billing_now[0] = start + timedelta(hours=80, minutes=1)
                raise

        try:
            pending = operating_batch_source.reconcile_billing(
                self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                "pilot-fixture", self.storage.revision, clock=lambda: billing_now[0],
                billing=pending_past_expiry)
            self.assertEqual(pending["status"], "pending")
            self.assertFalse(any(self.storage.store.rglob("billing-reconciliation.json")))
        finally:
            calls[:] = before_calls
            estimated[0] = False

        def changing_inventory(*arguments):
            observation = billing(*arguments)
            inventory.write_bytes(original_inventory.replace(b'"selection_sha256":"',
                                                          b'"selection_sha256":"0'))
            return observation

        try:
            with self.assertRaisesRegex(ValueError, "selected source inventory differs"):
                operating_batch_source.reconcile_billing(
                    self.config, self.store, Path(tempfile.mkdtemp(dir=self.storage.root)),
                    "pilot-fixture", self.storage.revision, clock=lambda: ready,
                    billing=changing_inventory)
            self.assertFalse(any(self.storage.store.rglob("billing-reconciliation.json")))
        finally:
            inventory.write_bytes(original_inventory)
            calls[:] = before_calls
        receipt_key = self.store._key("pilot-fixture", self.storage.revision, "billing-reconciliation")
        original_put = self.store.client.put_object

        def conflicting_put(**kwargs):
            if kwargs["Key"] == receipt_key:
                original_put(**{**kwargs, "Body": b"{}"})
            return original_put(**kwargs)

        with patch.object(self.store.client, "put_object", side_effect=conflicting_put):
            with self.assertRaisesRegex(ValueError, "conflicting or unavailable billing receipt"):
                reconcile(self.store)
        conflict = next(self.storage.store.rglob("billing-reconciliation.json"))
        self.assertEqual(conflict.read_bytes(), b"{}")
        conflict.unlink()
        with patch.dict(os.environ, {"TEST_LOST_ACK": "1"}):
            result = via_entrypoint()
        self.assertEqual(result["status"], expected_status)
        self.assertFalse(result["replayed"])
        receipt = json.loads(self.store._read("pilot-fixture", self.storage.revision,
                                              "billing-reconciliation"))
        self.assertEqual(receipt["parent_sha256"], final_digest)
        self.assertIsNone(receipt["observation"]["campaign_billed_usd"])
        self.assertIsNone(receipt["observation"]["estimate_usd"])
        fresh = checkpoint_store.Store(self.storage.config, client=type(self.store.client)())
        replay = reconcile(fresh)
        self.assertEqual(replay["receipt_sha256"], result["receipt_sha256"])
        self.assertEqual(replay["status"], expected_status)
        self.assertTrue(replay["replayed"])
        verifier = operating_batch_source.resume_campaign.campaign.verify_campaign
        evaluate = verifier.operating_bounds
        with patch.object(verifier, "operating_bounds", side_effect=lambda observations, limits: {
                **evaluate(observations, limits), "status": "pass"}):
            with self.assertRaisesRegex(ValueError, "tagged daily billing cannot qualify"):
                reconcile(fresh)
        original_get = fresh.client.get_object

        def changing_readback(**kwargs):
            response = original_get(**kwargs)
            if kwargs["Key"] == receipt_key:
                inventory.write_bytes(original_inventory.replace(b'"selection_sha256":"',
                                                              b'"selection_sha256":"0'))
            return response

        try:
            with patch.object(fresh.client, "get_object", side_effect=changing_readback):
                with self.assertRaisesRegex(ValueError, "selected source inventory differs"):
                    reconcile(fresh)
        finally:
            inventory.write_bytes(original_inventory)
        self.assertEqual(calls, ["sts", "ce"] * 3)

        saved = next(self.storage.store.rglob("billing-reconciliation.json"))
        original_receipt = saved.read_bytes()
        final_window.unlink()
        try:
            with self.assertRaisesRegex(ValueError, "billing receipt requires final checkpoint"):
                operating_batch_source.reconcile_billing_due(
                    self.config, fresh, Path(tempfile.mkdtemp(dir=self.storage.root)),
                    "pilot-fixture", self.storage.revision, clock=lambda: ready, billing=billing)
        finally:
            final_window.write_bytes(original_final_window)
        self.assertEqual(calls, ["sts", "ce"] * 3)
        saved.write_bytes(original_receipt.replace(b'"parent_sha256":"', b'"parent_sha256":"0'))
        with self.assertRaisesRegex(ValueError, "receipt differs"):
            reconcile(fresh)
        saved.write_bytes(original_receipt)
        ancestor.unlink()
        with self.assertRaisesRegex(checkpoint_store.MissingSnapshot, "missing"):
            reconcile(fresh)
        ancestor.write_bytes(original_ancestor)
        self.assertTrue(reconcile(fresh)["replayed"])
        ready = start + timedelta(hours=80, minutes=1)
        audit = reconcile(fresh)
        self.assertEqual(audit["status"], expected_status)
        self.assertTrue(audit["replayed"])
        self.assertEqual(audit["receipt_sha256"], result["receipt_sha256"])
        self.assertEqual(calls, ["sts", "ce"] * 3)
        self.assertEqual(via_entrypoint()["receipt_sha256"], result["receipt_sha256"])
        self.assertEqual(calls, ["sts", "ce"] * 3)
        saved.write_bytes(original_receipt.replace(b'"parent_sha256":"', b'"parent_sha256":"0'))
        with self.assertRaisesRegex(ValueError, "receipt differs"):
            reconcile(fresh)
        saved.write_bytes(original_receipt)
        saved.unlink()
        late = via_entrypoint()
        self.assertEqual(late["status"], expected_status)
        self.assertFalse(late["replayed"])
        self.assertEqual(calls, ["sts", "ce"] * 4)
        restored = Path(tempfile.mkdtemp(dir=self.storage.root))
        fresh.restore(restored, "pilot-fixture", self.storage.revision, "window", 11,
                      fresh.verify_chain("pilot-fixture", self.storage.revision, 10),
                      allow_expired=True, clock=lambda: ready)
        with self.assertRaisesRegex(ValueError, "launch pins"):
            operating_batch_source.resume_campaign.run_window(
                restored, "pilot-fixture", self.storage.revision, 11, clock=lambda: ready,
                sleeper=lambda _: self.fail("expired campaign must not resume"))

if __name__ == "__main__":
    unittest.main()
