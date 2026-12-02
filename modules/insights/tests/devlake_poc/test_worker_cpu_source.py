"""Independent EC2 hardware bounds, durable readback and CPU qualification."""

import copy
import json
import unittest
from datetime import timedelta
from unittest import mock

from modules.insights.tests.devlake_poc import test_worker_resource_source as history_fixtures

import worker_cpu_source as source
import worker_resource_source
import workload_source
import verify_campaign


class WorkerCpuCapacityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = history_fixtures.WorkerResourceTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.workload = self.fixture.workload
        self.selected = {"account": self.workload["worker_role_arn"].split(":")[4],
                         "role": "capacity-observer", "label": "test-capacity", "region": self.workload["aws_region"]}
        self.workload[source.KEY] = self.selected
        self.node_name = "worker-node"
        self.instance_id = "i-" + "1" * 17
        self.documents = self.native_documents()
        self.calls = []
        self.native_api = workload_source.kubernetes
        for patcher in (mock.patch.object(workload_source, "kubernetes", side_effect=self.api),
                        mock.patch.object(source.finalize, "aws", side_effect=self.aws)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def native_documents(self):
        termination = self.fixture.termination
        return {
            "authority": {"Account": self.selected["account"], "Arn":
                          f"arn:aws:sts::{self.selected['account']}:assumed-role/{self.selected['role']}/test"},
            "pod": {"metadata": {"uid": termination["pod_uid"], "name": termination["pod_name"],
                                   "namespace": self.workload["namespace"]}, "spec": {"nodeName": self.node_name}},
            "node": {"metadata": {"name": self.node_name, "uid": "33333333-3333-3333-3333-333333333333",
                                    "creationTimestamp": "2026-01-01T00:00:00Z"},
                     "spec": {"providerID": f"aws:///{self.selected['region']}a/{self.instance_id}"},
                     "status": {"capacity": {"cpu": "2"}}},
            "instance": {"Reservations": [{"OwnerId": self.selected["account"], "Instances": [{
                "InstanceId": self.instance_id, "InstanceType": "t3.small", "State": {"Name": "running"},
                "LaunchTime": "2026-01-01T00:00:00Z", "Placement": {"AvailabilityZone": self.selected["region"] + "a"},
                "CpuOptions": {"CoreCount": 1, "ThreadsPerCore": 2}}]}]},
            "type": {"InstanceTypes": [{"InstanceType": "t3.small", "VCpuInfo": {"DefaultVCpus": 2}}]},
        }

    def api(self, config, verb, kind, name):
        self.assertEqual((config, verb), (self.workload, "get"))
        self.assertEqual(name, self.node_name if kind == "node" else self.fixture.termination["pod_name"])
        self.assertIn(kind, ("pod", "node"))
        self.calls.append(kind)
        return copy.deepcopy(self.documents[kind])

    def aws(self, label, service, operation, *arguments):
        self.assertEqual(label, self.selected["label"])
        expected = {
            "get-caller-identity": ("sts", (), "authority"),
            "describe-instances": ("ec2", ("--region", self.selected["region"], "--instance-ids", self.instance_id), "instance"),
            "describe-instance-types": ("ec2", ("--region", self.selected["region"], "--instance-types", "t3.small"), "type"),
        }
        target, options, key = expected[operation]
        self.assertEqual((service, arguments), (target, options))
        self.calls.append(operation)
        return copy.deepcopy(self.documents[key])

    def collect(self):
        return source.collect(self.workload, self.fixture.termination, clock=lambda: self.fixture.now)

    def test_native_capacity_is_distinct_from_sampled_cpu_and_peak(self):
        measured = self.fixture.persist()
        proof = measured[source.KEY]
        self.assertEqual((proof["scope"], proof["maximum_vcpu"]), (source.SCOPE, 2))
        self.assertEqual(measured["vcpu_peak_lower_bound"], 0.5)
        self.assertEqual(self.calls.count("describe-instances"), 2)
        self.assertNotIn(self.selected["account"], json.dumps(measured))
        self.assertNotIn(self.instance_id, json.dumps(measured))
        self.assertIsNone(worker_resource_source.job_measurements(measured)[0]["vcpu"])

    def test_failed_authority_stops_before_kubernetes_and_ec2_reads(self):
        self.documents["authority"]["Arn"] = self.documents["authority"]["Arn"].replace("capacity-observer", "wrong-role")
        with self.assertRaisesRegex(ValueError, "account or role"):
            self.collect()
        self.assertEqual(self.calls, ["get-caller-identity"])

    def test_foreign_missing_restarted_or_impossible_capacity_is_refused(self):
        changes = [
            (("pod", "metadata", "uid"), "foreign"),
            (("node", "metadata", "creationTimestamp"), (self.fixture.now + timedelta(seconds=1)).isoformat()),
            (("node", "spec", "providerID"), "aws:///other-1a/" + self.instance_id),
            (("node", "status", "capacity", "cpu"), "3"),
            (("instance", "Reservations", 0, "OwnerId"), "999999999999"),
            (("instance", "Reservations", 0, "Instances", 0, "InstanceId"), "i-" + "2" * 17),
            (("instance", "Reservations", 0, "Instances", 0, "State", "Name"), "stopped"),
            (("instance", "Reservations", 0, "Instances", 0, "LaunchTime"), self.fixture.now.isoformat()),
            (("instance", "Reservations", 0, "Instances", 0, "CpuOptions", "CoreCount"), True),
            (("type", "InstanceTypes", 0, "InstanceType"), "t3.large"),
            (("type", "InstanceTypes", 0, "VCpuInfo", "DefaultVCpus"), 1),
            (("type", "NextToken"), "truncated"),
        ]
        for path, value in changes:
            changed = copy.deepcopy(self.documents)
            target = changed
            for field in path[:-1]:
                target = target[field]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                source.evaluate(changed, self.workload, self.fixture.termination, self.fixture.now.isoformat())
        for field in self.documents:
            changed = copy.deepcopy(self.documents)
            del changed[field]
            with self.subTest(missing=field), self.assertRaises(ValueError):
                source.evaluate(changed, self.workload, self.fixture.termination, self.fixture.now.isoformat())

    def test_node_replacement_is_refused_but_heartbeat_is_not(self):
        def changed(config, verb, kind, name):
            result = self.api(config, verb, kind, name)
            if kind == "node" and self.calls.count("node") == 2:
                result["metadata"]["uid"] = "44444444-4444-4444-4444-444444444444"
            return result
        with mock.patch.object(workload_source, "kubernetes", side_effect=changed):
            with self.assertRaisesRegex(ValueError, "changed during"):
                self.collect()
        self.calls.clear()
        def heartbeat(config, verb, kind, name):
            result = self.api(config, verb, kind, name)
            if kind == "node":
                result["metadata"]["resourceVersion"] = str(len(self.calls))
            return result
        with mock.patch.object(workload_source, "kubernetes", side_effect=heartbeat):
            self.assertIn("documents", self.collect())

    def test_lost_ack_and_restart_reuse_capacity_without_live_access(self):
        self.fixture.store.lost_ack = True
        measured = self.fixture.persist()
        fresh = history_fixtures.worker_fixtures.IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.fixture.store.objects), self.fixture.store.parent
        self.fixture.store = fresh
        with mock.patch.object(source, "collect", side_effect=AssertionError("unexpected live observation")):
            self.assertEqual(self.fixture.persist(read_only=True), measured)
        self.workload[source.KEY] = {**self.selected, "label": "different-selection"}
        with self.assertRaisesRegex(ValueError, "predecessor or policy"):
            self.fixture.persist(read_only=True)

    def test_missing_capacity_and_tampered_sealed_readback_are_refused(self):
        fixture = self.fixture
        measured = fixture.persist()
        batch = {"source_observations": {worker_resource_source.KEY: measured, "workload": {"termination": fixture.termination}},
                 "measurements": {"jobs": worker_resource_source.job_measurements(measured)}}
        def validate():
            worker_resource_source.validate_batch(fixture.config, self.workload, batch, fixture.store, fixture.campaign_id,
                                                 fixture.revision, 0, fixture.store.parent, lambda: fixture.now)
        validate()
        key = (fixture.campaign_id, fixture.revision, "worker-history-00")
        original = fixture.store.objects[key]
        for alteration in ("missing", "changed"):
            receipt = json.loads(original)
            if alteration == "missing":
                del receipt[source.KEY]
            else:
                receipt[source.KEY]["documents"]["type"]["InstanceTypes"][0]["VCpuInfo"]["DefaultVCpus"] = 4
            fixture.store.objects[key] = worker_resource_source.workload_cleanup._bytes(receipt)
            with self.subTest(alteration=alteration), self.assertRaises(ValueError):
                validate()

    def test_capacity_proves_cpu_ceiling_but_not_billing_or_a_breach(self):
        measured = self.fixture.persist()
        observations = {"query_seconds": [0.1], "jobs": worker_resource_source.job_measurements(measured),
                        "storage_gib_per_cell": [1], "cost_usd": {"estimate": 2, "billed": 2, "basis": "controlled"}}
        limits = {"approved": True, "limits": {"worker_vcpu_per_job": 2, "worker_memory_mib_per_job": 4096,
                  "incremental_storage_gib_per_cell": 10, "total_incremental_budget_usd": 100}}
        self.assertEqual(verify_campaign.operating_bounds(observations, limits)["status"], "pass")
        observations["cost_usd"]["billed"] = None
        self.assertEqual(verify_campaign.operating_bounds(observations, limits)["status"], "unavailable")
        observations["cost_usd"]["billed"] = 2
        observations["jobs"][0]["cpu_capacity"]["maximum_vcpu"] = 4
        self.assertEqual(verify_campaign.operating_bounds(observations, limits)["status"], "unavailable")
        observations["jobs"][0]["vcpu_lower_bound"] = 3
        self.assertEqual(verify_campaign.operating_bounds(observations, limits)["status"], "fail")
        observations["jobs"][0]["cpu_capacity"]["maximum_vcpu"] = 2
        with self.assertRaisesRegex(ValueError, "exceeds"):
            verify_campaign.operating_bounds(observations, limits)

    def test_capacity_pipeline_restores_from_empty_directory_without_inventing_billing(self):
        self.node_name = "ip-10-0-1-20.ec2.internal"
        self.documents = self.native_documents()
        self.fixture.check_memory_peak_pipeline(memory_mib=50, expected_bounds="unavailable")

    def test_collector_accepts_dns_subdomain_node_names(self):
        for name in ("ip-10-0-1-20.ec2.internal", "9-worker.cluster.test",
                     ".".join(["a" * 63] * 3 + ["b" * 61])):
            with self.subTest(name=name):
                self.node_name = name
                self.documents = self.native_documents()
                receipt = self.collect()
                measured = source.evaluate(receipt["documents"], self.workload, self.fixture.termination,
                                           receipt["observed_at"])
                self.assertEqual(measured["maximum_vcpu"], 2)
                self.assertEqual(receipt["documents"]["pod"]["spec"]["nodeName"], name)

    def test_native_transport_accepts_dns_subdomains_only_for_nodes(self):
        names = ("ip-10-0-1-20.ec2.internal", ".".join(["a" * 63] * 3 + ["b" * 61]))
        with mock.patch.object(workload_source.subprocess, "run", return_value=mock.Mock(stdout=b"{}")) as run:
            for name in names:
                self.assertEqual(self.native_api(self.workload, "get", "node", name), {})
                self.assertEqual(run.call_args.args[0][-5:], ["get", "node", name, "-o", "json"])
                for kind in ("pod", "pods", "job", "secret", "metrics"):
                    with self.subTest(kind=kind), self.assertRaises(ValueError):
                        self.native_api(self.workload, "get", kind, name)
                with self.assertRaises(ValueError):
                    self.native_api({**self.workload, "namespace": name}, "get", "node", name)
            self.assertEqual(run.call_count, len(names))

    def test_invalid_node_names_refuse_before_native_transport(self):
        names = ("", "--all", "node/other", "../node", "node..test", ".node", "node.",
                 "-node.test", "node-.test", "Node.test", "node_test", "node.test\n", "node test",
                 ".".join(["a" * 63] * 3 + ["b" * 62]), None)
        with mock.patch.object(workload_source.subprocess, "run", side_effect=AssertionError("unexpected transport")) as run:
            for name in names:
                pod = copy.deepcopy(self.documents["pod"])
                pod["spec"]["nodeName"] = name
                with self.subTest(name=name):
                    with self.assertRaises(ValueError):
                        source.pod_node(pod, self.workload, self.fixture.termination)
                    with self.assertRaises(ValueError):
                        self.native_api(self.workload, "get", "node", name)
            run.assert_not_called()

    def test_native_node_transport_is_read_only_and_name_bounded(self):
        with mock.patch.object(workload_source.subprocess, "run", return_value=mock.Mock(stdout=b"{}")) as run:
            self.assertEqual(self.native_api(self.workload, "get", "node", self.node_name), {})
            self.assertEqual(run.call_args.args[0][-5:], ["get", "node", self.node_name, "-o", "json"])
            for verb, name in (("create", self.node_name), ("get", "--all")):
                with self.assertRaises(ValueError):
                    self.native_api(self.workload, verb, "node", name)
            self.assertEqual(run.call_count, 1)

    def test_inconsistent_native_usage_refuses_before_sealing(self):
        for point in self.fixture.documents[worker_resource_source.METRICS[0]]["data"]["result"][0]["values"]:
            point[1] = str(float(point[1]) * 6)
        with self.assertRaisesRegex(ValueError, "exceeds.*hardware"):
            self.fixture.persist()
        self.assertNotIn((self.fixture.campaign_id, self.fixture.revision, "worker-history-00"),
                         self.fixture.store.objects)

    def test_capacity_selection_cannot_change_account_region_or_drop_history(self):
        for field, value in (("account", "999999999999"), ("region", "wrong-region"),
                             ("role", "wrong/role"), ("label", "")):
            changed = {**self.workload, source.KEY: {**self.selected, field: value}}
            with self.subTest(field=field), self.assertRaises(ValueError):
                source.selection(changed)
        changed = dict(self.workload)
        del changed[worker_resource_source.KEY]
        with self.assertRaisesRegex(ValueError, "requires.*history"):
            history_fixtures.operating_batch_source._workload_selection({
                "workload": changed, "collection": {"job": changed["job"]}})
