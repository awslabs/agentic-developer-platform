"""Controlled provider contracts for admitted collection workloads."""

import base64
import copy
import hashlib
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake"
sys.path.insert(0, str(SOURCE))

import workload_source
import checkpoint_store


class IntentStore:
    config = {"bucket": "private", "bucket_owner": "000000000000", "kms_key_id": "kms-key"}

    def __init__(self):
        self.objects = {}
        self.client = self
        self.lost_ack = False
        self.parent = "e" * 64

    def _key(self, campaign_id, revision, stage):
        return campaign_id, revision, stage

    def _read(self, campaign_id, revision, stage):
        try:
            return self.objects[self._key(campaign_id, revision, stage)]
        except KeyError:
            raise checkpoint_store.MissingSnapshot("missing") from None

    def verify_chain(self, campaign_id, revision, window):
        return self.parent

    def put_object(self, **kwargs):
        if kwargs["Key"] in self.objects:
            raise ValueError("already exists")
        self.objects[kwargs["Key"]] = kwargs["Body"]
        if self.lost_ack:
            raise ValueError("ack lost")


class WorkloadSourceTests(unittest.TestCase):
    def setUp(self):
        self.job = {"tenant_id": "tenant", "product_id": "product", "project_id": "project",
                    "job_id": "job-example", "url": "https://gateway.example.test/v1/products/product/projects/project/collection-jobs/job-example",
                    "authorization": "Bearer private", "allowed_hosts": ["gateway.example.test"]}
        self.config = {"job": self.job, "source_revision": "a" * 40, "namespace": "devlake-cell",
                       "enabled": True, "connectors_enabled": True,
                       "service_account": "devlake-cell-worker", "config_secret": "assigned-job",
                       "image": "example.test/collector@sha256:" + "b" * 64, "run_index": 1,
                       "cell_id": "cell", "existing_db_endpoint": "db.example.rds.amazonaws.com",
                       "existing_db_resource_id": "db-identifier", "writer_db_username": "writer",
                       "reader_db_username": "reader", "database_name": "devlake_cell",
                       "database_ref": "cell-database", "role_ref": "cell-role",
                       "worker_gateway_url": "https://gateway.example.test",
                       "worker_allowed_hosts": ["gateway.example.test"],
                       "ca_configmap_name": "rds-ca", "schema_manifest_sha256": "c" * 64,
                       "worker_role_arn": "arn:aws:iam::000000000000:role/fixture-worker", "aws_region": "us-east-1",
                       "kubeconfig": "/private/kubeconfig"}
        self.product_job = {**{key: self.job[key] for key in
                               ("tenant_id", "product_id", "project_id", "job_id")}, "state": "pending",
                            "cell_id": "cell", "created_at": "2026-11-02T16:29:00Z"}
        self.worker_config = {"TenantID": "tenant", "JobID": "job-example", "ClaimKey": "private-claim-key-1",
                              "GatewayURL": self.config["worker_gateway_url"], "Region": self.config["aws_region"],
                              "SchemaPath": "/usr/share/devlake/schema-manifest.json",
                              "BuildManifestPath": "/usr/share/devlake/source-manifest.json",
                              "Cells": [{"DatabaseRef": self.config["database_ref"],
                                         "RoleRef": self.config["role_ref"],
                                         "ResourceID": self.config["existing_db_resource_id"],
                                         "Host": self.config["existing_db_endpoint"],
                                         "Database": self.config["database_name"],
                                         "Writer": self.config["writer_db_username"],
                                         "Reader": self.config["reader_db_username"],
                                         "Region": self.config["aws_region"],
                                         "CAPath": "/etc/devlake-ca/ca.pem"}]}
        self.secret = {"metadata": {"name": "assigned-job", "namespace": "devlake-cell",
                                    "uid": "1" * 8 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 4 + "-" + "1" * 12,
                                    "resourceVersion": "42"},
                       "data": {"config.json": base64.b64encode(json.dumps(self.worker_config).encode()).decode()}}
        self.assigned = None
        self.calls = []
        self.store = IntentStore()

    def product(self, url, authorization, hosts):
        self.assertEqual((url, authorization, hosts),
                         (self.job["url"], self.job["authorization"], self.job["allowed_hosts"]))
        return copy.deepcopy(self.product_job), "f" * 64

    def provider(self, config, verb, kind, name, body=None):
        self.assertEqual(config, self.config)
        self.calls.append((verb, kind))
        if kind == "secret":
            return copy.deepcopy(self.secret)
        if kind == "job":
            if verb == "create":
                if self.assigned is not None:
                    raise ValueError("already exists")
                self.assigned = copy.deepcopy(body)
                self.assigned["metadata"]["uid"] = "2" * 8 + "-" + "2" * 4 + "-" + "2" * 4 + "-" + "2" * 4 + "-" + "2" * 12
                return copy.deepcopy(self.assigned)
            return copy.deepcopy(self.assigned)
        if kind == "pods":
            return {"items": [copy.deepcopy(self.pod)]}
        if kind == "metrics":
            return copy.deepcopy(self.metrics)
        raise AssertionError((verb, kind, name))

    def admit(self):
        return workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                     self.provider, self.product)

    def test_admit_assigns_worker_config_and_reads_back_actual_pod(self):
        assigned = self.admit()
        self.assertEqual(assigned["job_uid"], self.assigned["metadata"]["uid"])
        self.assertEqual(self.assigned["spec"]["template"]["spec"]["containers"][0]["args"],
                         ["--config", "/run/adp/config.json"])
        template = self.assigned["spec"]["template"]
        self.assertEqual(len(template["metadata"]["labels"]["adp-product-job"]), 63)
        self.assertEqual(template["metadata"]["annotations"]["adp-product-job-sha256"],
                         assigned["product_job_sha256"])
        container = template["spec"]["containers"][0]
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertEqual(template["spec"]["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")
        self.assertEqual({entry["name"]: entry["value"] for entry in container["env"]}["DEVLAKE_COLLECTION_ENABLED"], "true")
        self.assertEqual(template["spec"]["volumes"][1]["configMap"]["name"], "rds-ca")
        self.assertNotIn("private-claim", json.dumps(assigned))
        self.assertNotIn(self.job["job_id"], json.dumps(assigned))
        self.pod = {"metadata": {"namespace": "devlake-cell", "name": "pod-one",
                                 "labels": {"adp-product-job": assigned["product_job_sha256"][:63]},
                                 "annotations": {"adp-product-job-sha256": assigned["product_job_sha256"]},
                                 "uid": "3" * 8 + "-" + "3" * 4 + "-" + "3" * 4 + "-" + "3" * 4 + "-" + "3" * 12,
                                 "ownerReferences": [{"apiVersion": "batch/v1", "kind": "Job",
                                                      "name": assigned["job_name"], "uid": assigned["job_uid"],
                                                      "controller": True, "blockOwnerDeletion": True}]},
                    "spec": copy.deepcopy(self.assigned["spec"]["template"]["spec"]),
                    "status": {"startTime": "2026-11-02T16:30:00Z",
                               "containerStatuses": [{"name": "worker", "containerID": "containerd://private-id",
                                                      "imageID": "example.test/collector@sha256:" + "b" * 64}]}}
        self.pod["spec"]["containers"][0]["env"].extend([
            {"name": "AWS_ROLE_ARN", "value": self.config["worker_role_arn"]},
            {"name": "AWS_WEB_IDENTITY_TOKEN_FILE", "value": "/var/run/secrets/eks.amazonaws.com/serviceaccount/token"},
            {"name": "AWS_REGION", "value": self.config["aws_region"]},
            {"name": "AWS_STS_REGIONAL_ENDPOINTS", "value": "regional"}])
        self.pod["spec"]["containers"][0]["volumeMounts"].append(
            {"name": "aws-iam-token", "mountPath": "/var/run/secrets/eks.amazonaws.com/serviceaccount",
             "readOnly": True})
        self.pod["spec"]["volumes"].append({"name": "aws-iam-token", "projected": {"sources": [
            {"serviceAccountToken": {"audience": "sts.amazonaws.com", "path": "token"}}]}})
        self.product_job.update(state="running", attempt_id="native-attempt",
                                attempt_started_at="2026-11-02T16:30:01Z")
        readback = workload_source.observe_pod(self.config, assigned, self.provider, self.product)
        self.assertEqual(readback["job_uid"], assigned["job_uid"])
        self.assertEqual(readback["image"], self.config["image"])
        self.assertNotIn("private-id", json.dumps(readback))
        self.pod["metadata"]["labels"].update({"batch.kubernetes.io/job-name": assigned["job_name"],
                                               "batch.kubernetes.io/controller-uid": assigned["job_uid"]})
        for volume in self.pod["spec"]["volumes"]:
            if "secret" in volume or "configMap" in volume:
                volume[next(key for key in ("secret", "configMap") if key in volume)]["defaultMode"] = 420
        self.assertEqual(workload_source.observe_pod(self.config, assigned, self.provider, self.product), readback)
        self.assertEqual(readback["resource_limits"], {"vcpu": 0.5, "memory_mib": 512})
        self.pod["spec"]["containers"][0]["env"][-4]["value"] = "arn:aws:iam::000000000000:role/foreign"
        with self.assertRaisesRegex(ValueError, "Pod container"):
            workload_source.observe_pod(self.config, assigned, self.provider, self.product)
        self.pod["spec"]["containers"][0]["env"][-4]["value"] = self.config["worker_role_arn"]
        for change in (lambda: self.pod["metadata"]["ownerReferences"][0].update(uid="4" * 36),
                       lambda: self.pod["status"]["containerStatuses"][0].update(imageID="sha256:" + "c" * 64),
                       lambda: self.pod["spec"]["containers"][0]["resources"]["limits"].update(cpu="1"),
                       lambda: self.pod["spec"].update(ephemeralContainers=[{"name": "unselected"}]),
                       lambda: self.pod["spec"].update(initContainers=[{"name": "unselected"}])):
            original = copy.deepcopy(self.pod)
            change()
            with self.assertRaisesRegex(ValueError, "Pod container"):
                workload_source.observe_pod(self.config, assigned, self.provider, self.product)
            self.pod = original
        original_job = copy.deepcopy(self.assigned)
        self.assigned["spec"]["template"]["spec"]["initContainers"] = [{"name": "unselected"}]
        with self.assertRaisesRegex(ValueError, "admitted worker Job"):
            workload_source.observe_pod(self.config, assigned, self.provider, self.product)
        self.assigned = original_job

    def test_sample_requires_matching_pod_metrics_inside_product_attempt(self):
        self.test_admit_assigns_worker_config_and_reads_back_actual_pod()
        assigned = {"scope": "admitted-collector-workload", "source_revision": self.config["source_revision"],
                    "namespace": self.config["namespace"], "job_name": self.assigned["metadata"]["name"],
                    "job_uid": self.assigned["metadata"]["uid"], "secret_uid": self.secret["metadata"]["uid"],
                    "secret_revision": "42", "product_created_at": "2026-11-02T16:29:00+00:00",
                    "product_job_sha256": self.pod["metadata"]["annotations"]["adp-product-job-sha256"],
                    "image": self.config["image"]}
        self.metrics = {"metadata": {"namespace": "devlake-cell", "name": "pod-one"},
                        "timestamp": "2026-11-02T16:30:11Z", "window": "5s",
                        "containers": [{"name": "worker", "usage": {"cpu": "150m", "memory": "512Mi"}}]}
        measured = workload_source.sample(self.config, assigned, self.provider, self.product)
        self.assertEqual((measured["vcpu"], measured["memory_mib"]), (0.15, 512))
        self.assertEqual(measured["resource_limits"], {"vcpu": 0.5, "memory_mib": 512})
        self.assertNotIn("private-id", json.dumps(measured))
        ready_metrics = self.metrics
        self.metrics = None
        with self.assertRaises(workload_source.MetricsNotReady):
            workload_source.sample(self.config, assigned, self.provider, self.product)
        self.metrics = ready_metrics
        self.metrics["timestamp"] = "2026-11-02T16:30:03Z"
        with self.assertRaises(workload_source.MetricsNotReady):
            workload_source.sample(self.config, assigned, self.provider, self.product)
        self.product_job.update(state="succeeded", completed_at="2026-11-02T16:30:20Z")
        with self.assertRaisesRegex(ValueError, "worker resource sample is missing or invalid"):
            workload_source.sample(self.config, assigned, self.provider, self.product)
        self.product_job["state"] = "running"
        self.product_job.pop("completed_at")
        self.metrics["timestamp"] = "2026-11-02T16:30:11Z"
        for change in (lambda: self.metrics.update(timestamp="2026-11-02T16:30:03Z"),
                       lambda: self.metrics["containers"][0]["usage"].update(cpu="NaN"),
                       lambda: self.metrics["metadata"].update(name="foreign")):
            original = copy.deepcopy(self.metrics)
            change()
            with self.assertRaisesRegex(ValueError, "worker resource sample"):
                workload_source.sample(self.config, assigned, self.provider, self.product)
            self.metrics = original
        self.product_job.update(state="succeeded", completed_at="2026-11-02T16:30:10Z")
        with self.assertRaisesRegex(ValueError, "worker resource sample"):
            workload_source.sample(self.config, assigned, self.provider, self.product)
        self.product_job.update(state="running")
        self.product_job.pop("completed_at")
        original = self.pod["metadata"]["uid"]
        calls = []

        def replaced(config, verb, kind, name, body=None):
            value = self.provider(config, verb, kind, name, body)
            if kind == "pods":
                calls.append(1)
                if len(calls) == 2:
                    value["items"][0]["metadata"]["uid"] = "4" * 8 + "-" + "4" * 4 + "-" + "4" * 4 + "-" + "4" * 4 + "-" + "4" * 12
            return value

        with self.assertRaisesRegex(ValueError, "worker or Product attempt changed"):
            workload_source.sample(self.config, assigned, replaced, self.product)
        self.assertEqual(self.pod["metadata"]["uid"], original)
        self.secret["metadata"]["resourceVersion"] = "43"
        with self.assertRaisesRegex(ValueError, "worker assignment differs"):
            workload_source.observe_pod(self.config, assigned, self.provider, self.product)

    def test_terminal_pod_readback_requires_selected_successful_container(self):
        self.test_admit_assigns_worker_config_and_reads_back_actual_pod()
        admitted = self.admit()
        with self.assertRaisesRegex(ValueError, "Product attempt has not completed"):
            workload_source.observe_termination(self.config, admitted, self.provider, self.product)
        self.product_job.update(state="succeeded", completed_at="2026-11-02T16:30:20Z")
        self.pod["status"].update(phase="Succeeded")
        self.pod["status"]["containerStatuses"][0].update(
            restartCount=0, state={"terminated": {"exitCode": 0,
                "startedAt": "2026-11-02T16:30:00Z", "finishedAt": "2026-11-02T16:30:21Z"}})
        observed = workload_source.observe_termination(self.config, admitted, self.provider, self.product)
        self.assertEqual(observed["resource_limits"], {"vcpu": 0.5, "memory_mib": 512})
        self.assertEqual(observed["attempt_id_sha256"], hashlib.sha256(b"native-attempt").hexdigest())
        self.assertEqual(observed["container_id_sha256"],
                         hashlib.sha256(b"containerd://private-id").hexdigest())
        self.assertNotIn("private-id", json.dumps(observed))
        self.product_job["completed_at"] = "2026-11-02T16:30:20.500000Z"
        self.pod["status"]["containerStatuses"][0]["state"]["terminated"]["finishedAt"] = "2026-11-02T16:30:20Z"
        observed = workload_source.observe_termination(self.config, admitted, self.provider, self.product)
        self.assertEqual(observed["terminated_at"], "2026-11-02T16:30:20+00:00")
        for change in (lambda: self.pod["status"].update(phase="Failed"),
                       lambda: self.pod["status"]["containerStatuses"][0].update(restartCount=1),
                       lambda: self.pod["status"]["containerStatuses"][0]["state"]["terminated"].update(exitCode=1),
                       lambda: self.pod["status"]["containerStatuses"][0]["state"]["terminated"].update(
                           finishedAt="2026-11-02T16:30:19Z"),
                       lambda: self.pod["status"]["containerStatuses"][0]["state"]["terminated"].update(
                           finishedAt="2026-11-02T16:30:20.499999Z")):
            original = copy.deepcopy(self.pod)
            change()
            with self.assertRaisesRegex(ValueError, "Pod termination"):
                workload_source.observe_termination(self.config, admitted, self.provider, self.product)
            self.pod = original

    def test_unsampled_short_attempt_does_not_publish_worker_resource_proof(self):
        self.test_admit_assigns_worker_config_and_reads_back_actual_pod()
        admitted = workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                         self.provider, self.product, allow_create=False)
        self.product_job.update(state="succeeded", completed_at="2026-11-02T16:30:03Z")
        self.metrics = None
        with self.assertRaises(workload_source.MetricsNotReady):
            workload_source.persist_sample(self.config, admitted, self.store, "pilot", 0, 0,
                                           self.store.parent, self.provider, self.product)
        self.metrics = {"metadata": {"namespace": self.config["namespace"], "name": "pod-one"},
                        "timestamp": "2026-11-02T16:30:02Z", "window": "5s",
                        "containers": [{"name": "worker", "usage": {"cpu": "150m", "memory": "128Mi"}}]}
        with self.assertRaisesRegex(ValueError, "worker resource sample"):
            workload_source.persist_sample(self.config, admitted, self.store, "pilot", 0, 0,
                                           self.store.parent, self.provider, self.product)
        self.assertNotIn(self.store._key("pilot", self.config["source_revision"],
                                          "workload-sample-00-000"), self.store.objects)

    def test_durable_sample_replays_without_provider_and_rejects_changed_bytes(self):
        self.test_sample_requires_matching_pod_metrics_inside_product_attempt()
        self.product_job.update(state="running")
        self.product_job.pop("completed_at", None)
        self.secret["metadata"]["resourceVersion"] = "42"
        assigned = {"scope": "admitted-collector-workload", "source_revision": self.config["source_revision"],
                    "namespace": self.config["namespace"], "job_name": self.assigned["metadata"]["name"],
                    "job_uid": self.assigned["metadata"]["uid"], "secret_uid": self.secret["metadata"]["uid"],
                    "secret_revision": "42", "product_created_at": "2026-11-02T16:29:00+00:00",
                    "product_job_sha256": self.pod["metadata"]["annotations"]["adp-product-job-sha256"],
                    "image": self.config["image"]}

        class Store:
            config = {"bucket": "private", "bucket_owner": "123456789012", "kms_key_id": "kms-key"}
            def __init__(self):
                self.objects = {}
                self.client = self
            def _key(self, campaign, revision, stage):
                return (campaign, revision, stage)
            def _read(self, campaign, revision, stage):
                import checkpoint_store
                try:
                    return self.objects[self._key(campaign, revision, stage)]
                except KeyError:
                    raise checkpoint_store.MissingSnapshot("not found") from None
            def verify_chain(self, campaign, revision, window):
                return "e" * 64
            def put_object(self, **kwargs):
                if kwargs["Key"] in self.objects:
                    raise ValueError("already exists")
                self.objects[kwargs["Key"]] = kwargs["Body"]
                raise ValueError("ack lost")

        store = Store()
        measured = workload_source.persist_sample(self.config, assigned, store, "pilot", 0, 0,
                                                  "e" * 64, self.provider, self.product)
        self.assertEqual(measured["memory_mib"], 512)
        self.assertEqual(workload_source.persist_sample(self.config, assigned, store, "pilot", 0, 0,
                         "e" * 64, lambda *_: self.fail("replayed provider"),
                         self.product), measured)
        key = store._key("pilot", self.config["source_revision"], "workload-sample-00-000")
        original = store.objects[key]
        for limits in (None, {"vcpu": 2, "memory_mib": 512}, {"vcpu": 0.5, "memory_mib": float("nan")}):
            tampered = json.loads(original)
            tampered["sample"]["resource_limits"] = limits
            store.objects[key] = json.dumps(tampered, sort_keys=True, separators=(",", ":")).encode()
            with self.assertRaisesRegex(ValueError, "durable worker resource sample"):
                workload_source.persist_sample(self.config, assigned, store, "pilot", 0, 0, "e" * 64,
                                               self.provider, self.product)
        tampered = json.loads(original)
        tampered["sample"]["vcpu"] = -1
        store.objects[key] = json.dumps(tampered, sort_keys=True, separators=(",", ":")).encode()
        with self.assertRaisesRegex(ValueError, "durable worker resource sample"):
            workload_source.persist_sample(self.config, assigned, store, "pilot", 0, 0, "e" * 64,
                                           self.provider, self.product)

    def test_sample_replays_after_product_completes_with_changed_response_digest(self):
        self.test_sample_requires_matching_pod_metrics_inside_product_attempt()
        self.secret["metadata"]["resourceVersion"] = "42"

        def current_product(url, authorization, hosts):
            observed, _ = self.product(url, authorization, hosts)
            return observed, hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()

        admitted = workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                         self.provider, current_product)
        measured = workload_source.persist_sample(self.config, admitted, self.store, "pilot", 0, 0,
                                                  self.store.parent, self.provider, current_product)
        self.product_job.update(state="succeeded", completed_at="2026-11-02T16:30:20Z")
        fresh = IntentStore()
        fresh.objects = self.store.objects
        resumed = workload_source.admit(self.config, fresh, "pilot", 0, fresh.parent,
                                        self.provider, current_product)
        self.assertNotEqual(admitted["product_read_sha256"], resumed["product_read_sha256"])
        self.assertEqual(workload_source.persist_sample(self.config, resumed, fresh, "pilot", 0, 0,
                         fresh.parent, lambda *_: self.fail("replayed provider"), current_product), measured)
        self.product_job["attempt_id"] = "foreign-attempt"
        with self.assertRaisesRegex(ValueError, "Product attempt differs"):
            workload_source.persist_sample(self.config, resumed, fresh, "pilot", 0, 0,
                                           fresh.parent, self.provider, current_product)
        self.product_job["attempt_id"] = "native-attempt"
        fresh.parent = "f" * 64
        with self.assertRaisesRegex(ValueError, "predecessor changed"):
            workload_source.persist_sample(self.config, resumed, fresh, "pilot", 0, 0,
                                           "e" * 64, self.provider, current_product)

    def test_foreign_secret_or_changed_admission_refuses_before_effects(self):
        self.worker_config["JobID"] = "foreign"
        self.secret["data"]["config.json"] = base64.b64encode(json.dumps(self.worker_config).encode()).decode()
        with self.assertRaisesRegex(ValueError, "worker configuration"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)
        self.worker_config["JobID"] = "job-example"
        self.secret["data"]["config.json"] = base64.b64encode(json.dumps(self.worker_config).encode()).decode()
        self.product_job["state"] = "succeeded"
        with self.assertRaisesRegex(ValueError, "admitted worker Job"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)

    def test_server_defaulted_job_and_pod_keep_selected_identity(self):
        assigned = self.admit()
        metadata = self.assigned["spec"]["template"]["metadata"]
        metadata["labels"].update({"batch.kubernetes.io/controller-uid": assigned["job_uid"],
                                   "batch.kubernetes.io/job-name": assigned["job_name"],
                                   "controller-uid": assigned["job_uid"], "job-name": assigned["job_name"]})
        for volume in self.assigned["spec"]["template"]["spec"]["volumes"]:
            volume[next(key for key in ("secret", "configMap") if key in volume)]["defaultMode"] = 420
        self.assertEqual(self.admit()["job_uid"], assigned["job_uid"])
        metadata["annotations"]["adp-product-job-sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "worker Job differs"):
            self.admit()

    def test_missing_runtime_selection_refuses_before_job_creation(self):
        self.config.pop("ca_configmap_name")
        with self.assertRaisesRegex(ValueError, "selection required"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)
        self.config["ca_configmap_name"] = "rds-ca"
        self.config["enabled"] = False
        with self.assertRaisesRegex(ValueError, "selection required"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)

    def test_worker_config_requires_selected_full_cell_before_effects(self):
        for corrupt in (lambda config: config.pop("GatewayURL"),
                        lambda config: config["Cells"][0].update(Host="foreign.rds.amazonaws.com"),
                        lambda config: config.update(Cells=[]),
                        lambda config: config.update(SchemaPath="/unselected/schema.json")):
            selected = copy.deepcopy(self.worker_config)
            corrupt(selected)
            self.secret["data"]["config.json"] = base64.b64encode(json.dumps(selected).encode()).decode()
            with self.assertRaisesRegex(ValueError, "worker configuration"):
                self.admit()
            self.assertNotIn(("create", "job"), self.calls)
        self.config["worker_gateway_url"] = "https://unselected.example.test"
        with self.assertRaisesRegex(ValueError, "Gateway endpoint"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)

    def test_lost_create_ack_only_reconciles_matching_job(self):
        def lost_ack(config, verb, kind, name, body=None):
            result = self.provider(config, verb, kind, name, body)
            if verb == "create":
                raise ValueError("response lost")
            return result

        admitted = workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                         lost_ack, self.product)
        self.assertEqual(admitted["job_uid"], self.assigned["metadata"]["uid"])
        self.product_job["state"] = "running"
        self.assertEqual(self.admit()["job_uid"], admitted["job_uid"])
        self.assertEqual(self.calls.count(("create", "job")), 1)
        self.assigned["spec"]["template"]["spec"]["containers"][0]["image"] = "foreign"
        with self.assertRaisesRegex(ValueError, "worker Job differs"):
            workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                  lost_ack, self.product)

    def test_intent_precedes_job_and_survives_fresh_runner_and_lost_ack(self):
        self.store.lost_ack = True

        def guarded_provider(config, verb, kind, name, body=None):
            if verb == "create":
                self.assertEqual(len(self.store.objects), 2)
                intent = json.loads(next(raw for key, raw in self.store.objects.items()
                                         if key[2].startswith("workload-intent-")))
                self.assertEqual(intent["job_name"], name)
                self.assertNotIn(self.job["authorization"], json.dumps(intent))
                reservation = json.loads(next(raw for key, raw in self.store.objects.items()
                                              if key[2].startswith("workload-creation-")))
                self.assertEqual(reservation["identity"]["job_name"], name)
                self.assertIsNotNone(reservation["owner"])
            return self.provider(config, verb, kind, name, body)

        assigned = workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                         guarded_provider, self.product)
        fresh = IntentStore()
        fresh.objects = self.store.objects
        self.assertEqual(workload_source.admit(self.config, fresh, "pilot", 0, fresh.parent,
                                               guarded_provider, self.product), assigned)
        self.assertEqual(self.calls.count(("create", "job")), 1)

    def test_absent_changed_or_unreadable_intent_refuses_before_job(self):
        self.store.parent = "f" * 64
        with self.assertRaisesRegex(ValueError, "predecessor"):
            workload_source.admit(self.config, self.store, "pilot", 0, "e" * 64,
                                  self.provider, self.product)
        self.assertNotIn(("create", "job"), self.calls)
        self.store.parent = "e" * 64
        self.admit()
        self.assigned = None
        self.calls.clear()
        self.config["schema_manifest_sha256"] = "d" * 64
        with self.assertRaisesRegex(ValueError, "admission intent differs"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)
        self.config["schema_manifest_sha256"] = "c" * 64
        self.store.objects[next(iter(self.store.objects))] = b'{"foreign":true}'
        with self.assertRaisesRegex(ValueError, "admission intent differs"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)

    def test_ambiguous_job_read_never_creates_again(self):
        def unavailable(config, verb, kind, name, body=None):
            if kind == "job" and verb == "get":
                raise ValueError("Kubernetes unavailable")
            return self.provider(config, verb, kind, name, body)

        with self.assertRaisesRegex(ValueError, "Kubernetes unavailable"):
            workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                  unavailable, self.product)
        self.assertNotIn(("create", "job"), self.calls)

    def test_unacknowledged_intent_without_readback_never_creates_job(self):
        def unavailable_write(**kwargs):
            raise ValueError("unavailable")

        self.store.put_object = unavailable_write
        with self.assertRaisesRegex(ValueError, "missing"):
            self.admit()
        self.assertNotIn(("create", "job"), self.calls)

    def test_consumer_cannot_create_absent_intent_job_or_sample(self):
        with self.assertRaisesRegex(ValueError, "admission intent is missing"):
            workload_source.admit(self.config, self.store, "pilot", 0, self.store.parent,
                                  self.provider, self.product, allow_create=False)
        self.assertEqual(self.store.objects, {})
        self.assertNotIn(("create", "job"), self.calls)
        assigned = self.admit()
        with self.assertRaisesRegex(ValueError, "resource sample is missing"):
            workload_source.persist_sample(self.config, assigned, self.store, "pilot", 0, 0,
                                           self.store.parent, lambda *_: self.fail("consumer contacted provider"),
                                           self.product, read_only=True)
        self.assertEqual(len(self.store.objects), 4)

    def test_private_provider_transport_uses_selected_kubeconfig_without_logging_response(self):
        document = {"items": []}
        with patch.object(workload_source.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(document).encode()
            self.assertEqual(workload_source.kubernetes(self.config, "get", "pods", "devlake-job"), document)
        arguments = run.call_args.args[0]
        self.assertEqual(arguments[:4], ["kubectl", "--kubeconfig", "/private/kubeconfig", "--namespace"])
        self.assertNotIn(self.job["authorization"], json.dumps(arguments))
        self.assertEqual(run.call_args.kwargs["stderr"], workload_source.subprocess.DEVNULL)
        with patch.object(workload_source.subprocess, "run") as run:
            run.return_value.stdout = b""
            self.assertIsNone(workload_source.kubernetes(self.config, "get", "job", "devlake-job"))
            self.assertIn("--ignore-not-found=true", run.call_args.args[0])
        with patch.object(workload_source.subprocess, "run") as run:
            run.return_value.stdout = b""
            self.assertIsNone(workload_source.kubernetes(self.config, "get", "metrics", "pod-one"))
            self.assertIn("pods.metrics.k8s.io", run.call_args.args[0])
            self.assertIn("--ignore-not-found=true", run.call_args.args[0])
            run.side_effect = workload_source.subprocess.CalledProcessError(1, "kubectl")
            with self.assertRaisesRegex(ValueError, "provider readback is unavailable"):
                workload_source.kubernetes(self.config, "get", "metrics", "pod-one")


if __name__ == "__main__":
    unittest.main()
