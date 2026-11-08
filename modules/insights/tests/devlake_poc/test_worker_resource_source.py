"""Native accepted statistics and complete raw cAdvisor history contracts."""

import base64
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest import mock

from modules.insights.tests.devlake_poc import test_cost_estimate_source as estimate_fixtures
from modules.insights.tests.devlake_poc import test_operating_batch_source as operating_fixtures
from modules.insights.tests.devlake_poc import test_workload_source as worker_fixtures

import cost_estimate_source
import operating_batch_source
import worker_resource_source as source
import workload_source


class Response(io.BytesIO):
    status = 200


class WorkerResourceTests(unittest.TestCase):
    def setUp(self):
        self.acceptance = estimate_fixtures.CostEstimateTests("runTest")
        self.acceptance.setUp()
        self.addCleanup(self.acceptance.doCleanups)
        self.worker = worker_fixtures.WorkloadSourceTests("runTest")
        self.worker.setUp()
        self.addCleanup(self.worker.doCleanups)
        self.workload = self.worker.config
        self.workload["source_revision"] = self.acceptance.revision
        self.workload["sample_count"] = 1
        assignment = self.worker.admit()
        self.prepare_pod(assignment)
        self.history = {"url": "https://metrics.example.test/api/v1/query", "allowed_hosts": ["metrics.example.test"],
                        "authorization": "Bearer private-history-token", "cluster": "controlled-cluster"}
        self.workload[source.KEY] = self.history
        self.accepted = {"schema_version": "worker-resource-policy/1", "source_sha256": source.selection(self.history),
                         "cpu_statistic": "maximum-adjacent-sample-rate", "memory_statistic": "lifetime-high-water-bytes",
                         "maximum_sample_gap_seconds": 1}
        self.accept_policy()
        self.config, self.store = self.acceptance.config, self.acceptance.store
        self.campaign_id, self.revision = self.acceptance.campaign_id, self.acceptance.revision
        self.config["windows"]["window-00"].update(workload=self.workload)
        self.config["windows"]["window-00"]["collection"]["job"] = self.worker.job
        self.acceptance.pin()
        self.start = workload_source._instant("2026-11-02T16:30:00Z")
        self.now = self.start + timedelta(seconds=30)
        self.runtime_id = "a" * 64
        self.worker.pod["status"]["containerStatuses"][0].update(
            containerID="containerd://" + self.runtime_id, restartCount=0,
            state={"terminated": {"exitCode": 0, "startedAt": self.start.isoformat(),
                                   "finishedAt": (self.start + timedelta(seconds=4)).isoformat()}})
        self.worker.pod["status"]["phase"] = "Succeeded"
        self.worker.product_job.update(state="succeeded", completed_at=(self.start + timedelta(seconds=4)).isoformat())
        self.termination = workload_source.observe_termination(self.workload, assignment, self.worker.provider, self.worker.product)
        self.documents = self.metrics()
        self.requests = []
        transport = mock.patch.object(source.native_source, "build_opener", return_value=self)
        transport.start()
        self.addCleanup(transport.stop)

    def prepare_pod(self, assignment):
        worker = self.worker
        worker.pod = {
            "metadata": {"namespace": self.workload["namespace"], "name": "pod-one",
                         "uid": "33333333-3333-3333-3333-333333333333",
                         "labels": {"adp-product-job": assignment["product_job_sha256"][:63]},
                         "annotations": {"adp-product-job-sha256": assignment["product_job_sha256"]},
                         "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job",
                                              "name": assignment["job_name"], "uid": assignment["job_uid"],
                                              "controller": True, "blockOwnerDeletion": True}]},
            "spec": copy.deepcopy(worker.assigned["spec"]["template"]["spec"]),
            "status": {"startTime": "2026-11-02T16:30:00Z", "containerStatuses": [
                {"name": "worker", "imageID": self.workload["image"]}]}}
        container = worker.pod["spec"]["containers"][0]
        container["env"].extend([
            {"name": "AWS_ROLE_ARN", "value": self.workload["worker_role_arn"]},
            {"name": "AWS_WEB_IDENTITY_TOKEN_FILE", "value": "/var/run/secrets/eks.amazonaws.com/serviceaccount/token"},
            {"name": "AWS_REGION", "value": self.workload["aws_region"]},
            {"name": "AWS_STS_REGIONAL_ENDPOINTS", "value": "regional"}])
        container["volumeMounts"].append({"name": "aws-iam-token", "readOnly": True,
                                          "mountPath": "/var/run/secrets/eks.amazonaws.com/serviceaccount"})
        worker.pod["spec"]["volumes"].append({"name": "aws-iam-token", "projected": {"sources": [
            {"serviceAccountToken": {"audience": "sts.amazonaws.com", "path": "token"}}]}})
        worker.product_job.update(state="running", attempt_id="native-attempt", attempt_started_at="2026-11-02T16:30:01Z")

    def accept_policy(self):
        fixture = self.acceptance
        record = fixture.native.records[cost_estimate_source.FIELD]
        record["details"][source.POLICY] = self.accepted
        Path(fixture.native.config["readiness_records"][cost_estimate_source.FIELD]).write_text(json.dumps(record))
        fixture.native.definition["readiness"][cost_estimate_source.FIELD]["record_sha256"] = source.measurement_plan.digest(record)
        digest = cost_estimate_source.evaluation_contract.validate(fixture.native.definition)
        fixture.native.manifest["evaluation_contract"]["document_sha256"] = digest
        fixture.native.plans[0]["plan_document"]["devlake_evaluation_contract"]["document_sha256"] = digest
        fixture.definition_path.write_text(json.dumps(fixture.native.definition))
        fixture.seal()

    def metrics(self):
        beginning = self.start.timestamp()
        results = {}
        for metric in source.METRICS:
            labels = {"__name__": metric, "namespace": self.workload["namespace"], "pod": self.termination["pod_name"],
                      "container": "worker", "cluster": self.history["cluster"],
                      "id": "/kubepods/pod" + self.termination["pod_uid"] + "/" + self.runtime_id}
            if metric == source.METRICS[0]:
                labels["cpu"] = "total"
                values = ["0.1", "0.3", "0.8", "0.9", "0.9"]
            elif metric == source.METRICS[1]:
                values = [str(value * 1048576) for value in (10, 30, 20 + 10, 50, 50)]
            elif metric == source.METRICS[2]:
                values = [str(beginning)] * 5
            else:
                values = [str(beginning + index) for index in range(1, 6)]
            results[metric] = {"status": "success", "data": {"resultType": "matrix", "result": [
                {"metric": labels, "values": [[beginning + index, value] for index, value in enumerate(values, 1)]}]}}
        return results

    def open(self, request, timeout):
        self.assertEqual(timeout, 30)
        self.assertEqual(request.get_header("Authorization"), self.history["authorization"])
        parsed = urlsplit(request.full_url)
        self.assertEqual((parsed.scheme, parsed.hostname, parsed.path), ("https", "metrics.example.test", "/api/v1/query"))
        arguments = parse_qs(parsed.query)
        self.assertEqual(arguments["timeout"], ["20s"])
        self.assertEqual(arguments["time"], [str(self.now.timestamp())])
        query = arguments["query"][0]
        metric = query.split("{", 1)[0]
        self.assertIn('cluster="controlled-cluster"', query)
        self.assertTrue(query.endswith("[" + str(source.math.ceil((self.now - self.start).total_seconds()) + 1) + "s]"))
        self.requests.append(request.full_url)
        return Response(json.dumps(self.documents[metric]).encode())

    def persist(self, read_only=False):
        return source.persist(self.config, self.workload, self.store, self.campaign_id, self.revision, 0,
                              self.store.parent, self.termination, clock=lambda: self.now, read_only=read_only)

    def evaluate(self, documents=None):
        return source.evaluate(documents or self.documents, self.workload, self.termination, self.accepted, lambda: self.now)

    def test_native_history_covers_lifetime_and_measures_accepted_statistic(self):
        result = self.persist()
        self.assertEqual(len(self.requests), 4)
        self.assertAlmostEqual(result["maximum_sampled_vcpu"], 0.5)
        self.assertEqual(result["vcpu_peak_lower_bound"], 0.5)
        self.assertEqual(result["observed_memory_high_water_mib"], 50)
        self.assertEqual(result["sample_count"], 5)
        self.assertEqual(result["cpu_seconds"], 0.9)
        self.assertEqual(result["cpu_statistic"], "maximum-adjacent-sample-rate")
        self.assertNotIn("pass", result.values())
        self.assertNotIn("private-history-token", json.dumps(result))
        self.assertNotIn("private-history-token", str(self.store.objects))

    def test_final_native_accounting_is_required_not_just_a_late_scrape(self):
        values = self.documents[source.METRICS[3]]["data"]["result"][0]["values"]
        values[-1][1] = str(self.start.timestamp() + 4)
        with self.assertRaisesRegex(ValueError, "through independent termination"):
            self.evaluate()

    def test_zero_counter_at_exact_container_start_is_a_valid_boundary(self):
        beginning = self.start.timestamp()
        for metric, document in self.documents.items():
            initial = str(beginning) if metric in source.METRICS[2:] else "0"
            document["data"]["result"][0]["values"].insert(0, [beginning, initial])
        result = self.persist()
        self.assertAlmostEqual(result["maximum_sampled_vcpu"], 0.5)
        self.assertEqual(result["sample_count"], 6)

    def test_fractional_timestamps_do_not_turn_cpu_at_the_ceiling_into_a_breach(self):
        beginning = Decimal(str(self.start.timestamp()))
        for metric, document in self.documents.items():
            points = []
            for index in range(1, 26):
                moment = beginning + Decimal(index) / 5
                value = (Decimal(index) * Decimal("0.4") if metric == source.METRICS[0] else
                         50 * 1048576 if metric == source.METRICS[1] else
                         beginning if metric == source.METRICS[2] else moment)
                points.append([float(moment), str(value)])
            document["data"]["result"][0]["values"] = points
        result = self.persist()
        self.assertGreater(result["maximum_sampled_vcpu"], 2)
        self.assertEqual(result["vcpu_peak_lower_bound"], 2)

    def test_cpu_lower_bound_never_rounds_above_the_exact_native_rate(self):
        for index, point in enumerate(self.documents[source.METRICS[0]]["data"]["result"][0]["values"], 1):
            point[1] = str(Decimal(index) / 10)
        result = self.persist()
        self.assertLessEqual(Fraction.from_float(result["vcpu_peak_lower_bound"]), Fraction(1, 10))
        self.assertGreater(result["vcpu_peak_lower_bound"], 0.099999999999)

    def test_cpu_lower_bound_refuses_unbounded_decimal_samples(self):
        for value in ("1e-1000", "0." + "0" * 128, "1e999999999999999999999"):
            with self.subTest(value=value):
                changed = copy.deepcopy(self.documents)
                changed[source.METRICS[0]]["data"]["result"][0]["values"][0][1] = value
                with self.assertRaises(ValueError):
                    self.evaluate(changed)

    def test_changed_termination_bound_or_completion_outside_lifetime_is_refused(self):
        for field, value in (("terminated_before", self.start.isoformat()),
                             ("attempt_completed_at", (self.start + timedelta(seconds=5)).isoformat())):
            original = self.termination[field]
            self.termination[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "lifetime"):
                self.persist()
            self.termination[field] = original

    def test_missing_intervals_resets_and_partial_metrics_are_rejected(self):
        for metric, mutate in (
                (source.METRICS[0], lambda document: document["data"]["result"][0]["values"].pop(1)),
                (source.METRICS[0], lambda document: document["data"]["result"][0]["values"][2].__setitem__(1, "0.1")),
                (source.METRICS[1], lambda document: document["data"]["result"][0]["values"][2].__setitem__(1, "1")),
                (source.METRICS[2], lambda document: document["data"]["result"].clear()),
                (source.METRICS[0], lambda document: document.update(warnings=["partial query"])),
                (source.METRICS[0], lambda document: document["data"]["result"][0]["values"][0].__setitem__(1, "NaN"))):
            changed = copy.deepcopy(self.documents)
            mutate(changed[metric])
            with self.subTest(metric=metric), self.assertRaises(ValueError):
                self.evaluate(changed)
        changed = copy.deepcopy(self.documents)
        for document in changed.values():
            document["data"]["result"][0]["values"].pop(1)
        with self.assertRaisesRegex(ValueError, "scrape gap"):
            self.evaluate(changed)

    def test_wrong_pod_cluster_cgroup_or_cpu_series_is_not_attributable(self):
        for key, value in (("namespace", "foreign"), ("pod", "foreign"), ("cluster", "foreign"),
                           ("cpu", "0"), ("id", "/kubepods/pod" + self.termination["pod_uid"] + "/" + "b" * 64)):
            changed = copy.deepcopy(self.documents)
            changed[source.METRICS[0]]["data"]["result"][0]["metric"][key] = value
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "differs"):
                self.evaluate(changed)

    def test_stale_or_future_native_samples_and_restarted_container_are_refused(self):
        for metric, value in ((source.METRICS[3], str(self.start.timestamp())),
                              (source.METRICS[3], str(self.now.timestamp() + 1)),
                              (source.METRICS[2], str(self.start.timestamp() - 1))):
            changed = copy.deepcopy(self.documents)
            changed[metric]["data"]["result"][0]["values"][0][1] = value
            with self.subTest(metric=metric, value=value), self.assertRaises(ValueError):
                self.evaluate(changed)

    def test_later_stale_cache_does_not_erase_already_complete_history(self):
        for document in self.documents.values():
            values = document["data"]["result"][0]["values"]
            values.append([self.start.timestamp() + 6, values[-1][1]])
        self.assertEqual(self.evaluate()["sample_count"], 5)

    def test_restart_and_lost_ack_reuse_the_same_history_without_network(self):
        self.store.lost_ack = True
        expected = self.persist()
        fresh = worker_fixtures.IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.store.objects), self.store.parent
        self.store = fresh
        self.history["authorization"] = "Bearer refreshed-private-token"
        self.acceptance.definition_path.unlink()
        self.acceptance.native_path.unlink()
        with mock.patch.object(source.native_source, "build_opener", side_effect=AssertionError("unexpected fetch")):
            self.assertEqual(self.persist(read_only=True), expected)

    def test_unaccepted_or_changed_statistics_refuse_before_sealing_inventory(self):
        key = (self.campaign_id, self.revision, "source-inventory")
        del self.store.objects[key]
        self.accepted["maximum_sample_gap_seconds"] = 2
        self.accept_policy()
        with self.assertRaisesRegex(ValueError, "exact native acceptance"):
            self.acceptance.pin()
        self.assertNotIn(key, self.store.objects)

    def test_changed_accepted_policy_cannot_reuse_existing_history(self):
        self.persist()
        self.accepted["maximum_sample_gap_seconds"] = 0.5
        self.accept_policy()
        del self.store.objects[(self.campaign_id, self.revision, "source-inventory")]
        self.acceptance.pin()
        with self.assertRaisesRegex(ValueError, "policy"):
            self.persist(read_only=True)

    def test_foreign_or_corrupt_sealed_history_cannot_be_replayed(self):
        self.persist()
        key = (self.campaign_id, self.revision, "worker-history-00")
        original = self.store.objects[key]
        for field in ("campaign_id", "source_revision", "window", "parent_sha256", "selection_sha256", "termination_sha256"):
            document = json.loads(original)
            document["identity"][field] = "foreign"
            self.store.objects[key] = source.workload_cleanup._bytes(document)
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "differs"):
                self.persist(read_only=True)
        for raw in (b"not-json", b"[]", original + b" "):
            self.store.objects[key] = raw
            with self.subTest(raw=raw[:8]), self.assertRaisesRegex(ValueError, "corrupt"):
                self.persist(read_only=True)

    def test_systemd_cgroup_is_attributable_but_uid_prefix_match_is_not(self):
        pod = self.termination["pod_uid"].replace("-", "_")
        cgroup = "/kubepods.slice/kubepods-burstable-pod" + pod + ".slice/cri-containerd-" + self.runtime_id + ".scope"
        for document in self.documents.values():
            document["data"]["result"][0]["metric"]["id"] = cgroup
        self.assertEqual(self.evaluate()["status"], "partial")
        for document in self.documents.values():
            document["data"]["result"][0]["metric"]["id"] = cgroup.replace(pod, pod + "0")
        with self.assertRaisesRegex(ValueError, "cgroup differs"):
            self.evaluate()

    def test_unselected_insecure_or_credential_bearing_urls_are_refused(self):
        for address in ("http://metrics.example.test/api/v1/query", "https://other.example.test/api/v1/query",
                        "https://private@metrics.example.test/api/v1/query", "https://metrics.example.test/api/v1/query?token=private",
                        "https://metrics.example.test:8443/api/v1/query", "https://metrics.example.test/api/v1/query_range"):
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, "selected HTTPS"):
                source.selection({**self.history, "url": address})

    def test_omitted_or_changed_history_and_changed_batch_amounts_are_refused(self):
        result = self.persist()
        batch = {"source_observations": {source.KEY: result, "workload": {"termination": self.termination}},
                 "measurements": {}}
        def validate():
            source.validate_batch(self.config, self.workload, batch, self.store, self.campaign_id, self.revision,
                                  0, self.store.parent, lambda: self.now)
        with self.assertRaisesRegex(ValueError, "batch resource"):
            validate()
        expected_jobs = [{"vcpu": None, "vcpu_lower_bound": 0.5, "memory_mib": 50}]
        batch["measurements"]["jobs"] = expected_jobs
        validate()
        batch["measurements"]["jobs"] = [{"vcpu": 0.5, "memory_mib": 50}]
        with self.assertRaisesRegex(ValueError, "batch resource"):
            validate()
        batch["measurements"]["jobs"] = expected_jobs
        key = (self.campaign_id, self.revision, "worker-history-00")
        stored = self.store.objects.pop(key)
        with self.assertRaisesRegex(ValueError, "history is missing"):
            validate()
        altered = json.loads(stored)
        altered["documents"][source.METRICS[0]]["data"]["result"][0]["values"][0][1] = "0.15"
        self.store.objects[key] = source.workload_cleanup._bytes(altered)
        with self.assertRaisesRegex(ValueError, "batch resource"):
            validate()

    def test_working_history_does_not_bypass_other_missing_startup_producers(self):
        self.persist()
        with self.assertRaisesRegex(ValueError, "not connected"):
            operating_batch_source.preflight(self.config, self.campaign_id, self.revision)

    def test_memory_peak_matches_sealed_history_without_a_claimed_cpu_peak(self):
        result = self.persist()
        batch = {"source_observations": {source.KEY: result, "workload": {"termination": self.termination}},
                 "measurements": {"jobs": [{"vcpu": None, "vcpu_lower_bound": 0.5, "memory_mib": 50}]}}

        def validate():
            source.validate_batch(self.config, self.workload, batch, self.store, self.campaign_id, self.revision,
                                  0, self.store.parent, lambda: self.now)

        validate()
        for jobs in ([{"vcpu": None, "vcpu_lower_bound": 0.5, "memory_mib": 49}],
                     [{"vcpu": 0.5, "vcpu_lower_bound": 0.5, "memory_mib": 50}],
                     [{"vcpu": None, "vcpu_lower_bound": 0.4, "memory_mib": 50}],
                     [{"vcpu": None, "memory_mib": 50}], [{"vcpu": 0, "memory_mib": 50}],
                     [{"vcpu": None, "vcpu_lower_bound": 0.5, "memory_mib": 50}] * 2, []):
            batch["measurements"]["jobs"] = jobs
            with self.subTest(jobs=jobs), self.assertRaisesRegex(ValueError, "batch resource"):
                validate()

    def test_legacy_history_replays_without_rewriting_or_inventing_a_lower_bound(self):
        self.persist()
        key = (self.campaign_id, self.revision, "worker-history-00")
        receipt = json.loads(self.store.objects[key])
        del receipt["schema_version"]
        raw = source.workload_cleanup._bytes(receipt)
        self.store.objects[key] = raw
        result = self.persist(read_only=True)
        self.assertNotIn("vcpu_peak_lower_bound", result)
        batch = {"source_observations": {source.KEY: result, "workload": {"termination": self.termination}},
                 "measurements": {}}
        for measurements in ({}, {"jobs": [{"vcpu": None, "memory_mib": 50}]}):
            batch["measurements"] = measurements
            source.validate_batch(self.config, self.workload, batch, self.store, self.campaign_id, self.revision,
                                  0, self.store.parent, lambda: self.now)
        self.assertEqual(self.store.objects[key], raw)
        self.assertEqual(len(self.requests), 4)
        batch["measurements"]["jobs"][0]["vcpu_lower_bound"] = 0.5
        with self.assertRaisesRegex(ValueError, "batch resource"):
            source.validate_batch(self.config, self.workload, batch, self.store, self.campaign_id, self.revision,
                                  0, self.store.parent, lambda: self.now)
        receipt["schema_version"] = "worker-resource-history/3"
        self.store.objects[key] = source.workload_cleanup._bytes(receipt)
        with self.assertRaisesRegex(ValueError, "sealed worker resource history"):
            self.persist(read_only=True)

    def test_operating_batch_and_fresh_cli_keep_history_without_qualifying_job_peaks(self):
        self.check_memory_peak_pipeline(memory_mib=50, expected_bounds="unavailable")

    def test_memory_peak_breach_survives_protected_pipeline_and_checkpoint_restore(self):
        self.check_memory_peak_pipeline(memory_mib=4097, expected_bounds="fail")

    def test_cpu_history_breach_survives_protected_pipeline_and_checkpoint_restore(self):
        self.check_memory_peak_pipeline(memory_mib=50, expected_bounds="fail", sampled_vcpu=3)

    def test_cpu_history_at_the_ceiling_cannot_earn_a_peak_pass(self):
        self.check_memory_peak_pipeline(memory_mib=50, expected_bounds="unavailable", sampled_vcpu=2)

    def check_memory_peak_pipeline(self, memory_mib, expected_bounds, sampled_vcpu=0.5):
        operating = operating_fixtures.OperatingBatchSourceTests("runTest")
        operating.setUp()
        self.addCleanup(operating.doCleanups)
        fixture = self.acceptance
        fixture.campaign_id = self.campaign_id = "pilot-fixture"
        fixture.native.manifest["campaign_id"] = self.campaign_id
        fixture.config = self.config = operating.config
        fixture.launch = operating.storage.launch
        fixture.limits = json.loads((operating.storage.pilot / "approved-limits.json").read_text())
        fixture.document.update(campaign_id=self.campaign_id, starts_at=fixture.launch["planned_start_at"],
                                through_at=fixture.launch["expires_at"])
        fixture.native.workflow["created_at"] = fixture.launch["planned_start_at"]
        fixture.native.moment = self.now = operating.now
        fixture.accept()
        self.accept_policy()
        initial_path = next(operating.storage.store.rglob("initial.json"))
        initial = json.loads(initial_path.read_bytes())
        initial["files"]["manifest.json"] = base64.b64encode(json.dumps(fixture.native.manifest).encode()).decode()
        initial_path.write_bytes(json.dumps(initial, sort_keys=True, separators=(",", ":")).encode())
        fixture.store = self.store = operating.store
        self.start = (operating.storage.start + timedelta(hours=2)).replace(microsecond=0)
        self.termination.update(container_started_at=self.start.isoformat(),
                                attempt_started_at=(self.start + timedelta(seconds=1)).isoformat(),
                                attempt_completed_at=(self.start + timedelta(seconds=4)).isoformat(),
                                terminated_at=(self.start + timedelta(seconds=4)).isoformat(),
                                terminated_before=(self.start + timedelta(seconds=5)).isoformat())
        operating.collection.observed.update(attempt_started_at=self.termination["attempt_started_at"],
                                             completed_at=self.termination["attempt_completed_at"])
        self.workload["job"] = self.config["windows"]["window-00"]["collection"]["job"]
        self.config["windows"]["window-00"]["workload"] = self.workload
        self.documents = self.metrics()
        for point in self.documents[source.METRICS[0]]["data"]["result"][0]["values"]:
            point[1] = str(Decimal(point[1]) * Decimal(str(sampled_vcpu)) / Decimal("0.5"))
        for point in self.documents[source.METRICS[1]]["data"]["result"][0]["values"][-2:]:
            point[1] = str(memory_mib * 1048576)
        fixture.pin()
        sample = {key: self.termination[key] for key in (
            "source_revision", "job_uid", "image", "attempt_id_sha256", "pod_uid", "container_id_sha256", "resource_limits")}
        sample.update(scope="independent-kubernetes-pod-metrics-sample",
                      sampled_at=(self.start + timedelta(seconds=2)).isoformat(), vcpu=0.1, memory_mib=10)
        assignment = {key: self.termination[key] for key in ("job_uid", "image")}
        root = Path(tempfile.mkdtemp(dir=operating.storage.root))
        result = operating_batch_source.publish(
            self.config, self.store, root, self.campaign_id, self.revision, 0,
            collection=operating.collect, profile=operating.profile, clock=lambda: self.now,
            sleeper=lambda _: self.fail("unexpected wait"), workload_admit=lambda *args, **kwargs: assignment,
            workload_sample=lambda *args, **kwargs: sample, workload_termination=lambda *args: self.termination)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(len(self.requests), 4)
        snapshot = json.loads(self.store._read(self.campaign_id, self.revision, "batch-00"))
        batch = json.loads(base64.b64decode(snapshot["files"]["window-00.json"]))
        expected_job = {"vcpu": None, "vcpu_lower_bound": sampled_vcpu, "memory_mib": memory_mib}
        if source.worker_cpu_source.KEY in self.workload:
            expected_job["cpu_capacity"] = batch["source_observations"][source.KEY]["cpu_capacity"]
            self.assertEqual(expected_job["cpu_capacity"]["maximum_vcpu"], 2)
        self.assertEqual(batch["measurements"]["jobs"], [expected_job])
        self.assertIn("query-and-resource-measurements", batch["missing"])
        self.assertEqual(batch["source_observations"][source.KEY]["status"], "partial")
        self.assertAlmostEqual(batch["source_observations"][source.KEY]["maximum_sampled_vcpu"], sampled_vcpu)
        path = Path(fixture.native.directory.name) / "sources.json"
        path.write_text(json.dumps(self.config))
        path.chmod(0o600)
        fixture.definition_path.unlink()
        fixture.native_path.unlink()
        fresh_root = Path(tempfile.mkdtemp(dir=operating.storage.root))
        command = [sys.executable, str(Path(operating_batch_source.__file__)), "--config", str(path),
                   "--store-config", str(operating.storage.config), "--root", str(fresh_root),
                   "--campaign-id", self.campaign_id, "--revision", self.revision, "--window", "0"]
        replay = subprocess.run(command, env=operating.storage.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertTrue(json.loads(replay.stdout)["replayed"])
        checkpoint_root = Path(tempfile.mkdtemp(dir=operating.storage.root))
        completed = operating.storage.call("run-window", checkpoint_root, 0)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        checkpoint = json.loads((checkpoint_root / self.campaign_id / "checkpoint.json").read_text())
        report = json.loads((checkpoint_root / self.campaign_id / "report.json").read_text())
        self.assertEqual(checkpoint["jobs"], batch["measurements"]["jobs"])
        self.assertEqual(report["bounds"]["status"], expected_bounds)
        self.assertNotEqual(report["status"], "pass")
        history_path = next(operating.storage.store.rglob("worker-history-00.json"))
        history_path.unlink()
        replay = subprocess.run(command, env=operating.storage.environment, capture_output=True, text=True, timeout=30)
        self.assertNotEqual(replay.returncode, 0)
