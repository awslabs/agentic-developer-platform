"""Owned auxiliary cleanup through native transports, with private restart receipts."""

import copy
import datetime
import hashlib
import importlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc import test_campaign_cleanup as campaign_tests
from modules.insights.tests.devlake_poc import (
    test_optional_workload_cleanup as workload_tests,
)
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore

cleanup = importlib.import_module("optional_resource_cleanup")
operating_batch_source = importlib.import_module("operating_batch_source")


class ResourceFixture:
    def setup_resources(self, intent=None):
        fixture = workload_tests.OptionalWorkloadTests("runTest")
        fixture.setUp()
        self.intent, self.scope, self.selection = fixture.intent, fixture.scope, fixture.selection
        if intent is not None:
            self.intent = intent
            self.scope = (*self.scope[:2], intent["account"], intent["region"], *self.scope[4:])
        self.state, self.store, self.now = fixture.state, fixture.store, fixture.now
        self.objects = {}
        self.extra_objects = []
        self.deletions = []
        self.denied = False
        self.lost_ack = False
        self.policy_lost_ack = False
        self.endpoint_cleanup_pending = False
        for index, (kind, name) in enumerate(self.intent["owned"].items()):
            if kind not in cleanup.KINDS:
                continue
            uid = f"00000000-0000-0000-0000-{index + 1:012}"
            metadata = {"name": name.split("/")[-1], "uid": uid, "resourceVersion": "10"}
            if kind != "kubernetes_namespace":
                metadata["namespace"] = self.intent["owned"]["kubernetes_namespace"]
            self.objects[kind] = {"metadata": metadata}
            if kind == "kubernetes_service":
                self.objects[kind]["spec"] = {"type": "ClusterIP", "selector": {"app": "connector-api"}}
            self.state["resources"].append({"mode": "managed", "type": cleanup.KINDS[kind][0],
                                            "instances": [{"attributes": {"metadata": [copy.deepcopy(metadata)]}}]})
        self.role = {"RoleName": self.intent["owned"]["iam_role"], "RoleId": "AROA" + "A" * 17,
                     "Arn": f"arn:aws:iam::{self.scope[2]}:role/{self.intent['owned']['iam_role']}"}
        self.policy_name = self.intent["owned"]["iam_role_policy"].split("/")[1]
        self.policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["execute-api:Invoke"],
                                                               "Resource": "arn:aws:execute-api:us-east-1:000000000000:example/*"}]}
        self.state["resources"].append({"mode": "managed", "type": "aws_iam_role_policy", "instances": [{"attributes": {
            "name": self.policy_name, "role": self.role["RoleName"], "policy": json.dumps(self.policy)}}]})
        self.state["resources"].append({"mode": "managed", "type": "aws_iam_role", "instances": [{"attributes": {
            "name": self.role["RoleName"], "unique_id": self.role["RoleId"], "arn": self.role["Arn"]}}]})
        self.pin()

    def pin(self):
        self.selection["state_sha256"] = hashlib.sha256(json.dumps(self.state).encode()).hexdigest()

    def read_state(self, scope, intent):
        return json.dumps(self.state).encode()

    def add_endpoints(self):
        endpoint = {"apiVersion": "v1", "kind": "Endpoints", "metadata": {
            "namespace": self.intent["owned"]["kubernetes_namespace"], "name": "connector-api",
            "uid": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee", "resourceVersion": "25",
            "labels": {"endpoints.kubernetes.io/managed-by": "endpoint-controller"}}, "subsets": []}
        self.extra_objects.append({"resource": "endpoints", "object": endpoint})
        return endpoint

    def provider(self, config, verb, kind, name="", body=None):
        if verb == "get":
            if kind == "inventory":
                return [{"resource": cleanup.KINDS[key][1], "object": copy.deepcopy(value)}
                        for key, value in self.objects.items() if key != "kubernetes_namespace" and value is not None
                        ] + copy.deepcopy(self.extra_objects)
            return copy.deepcopy(self.objects.get(kind))
        self.assertEqual(verb, "delete")
        observed = self.objects[kind]
        self.assertEqual(name, observed["metadata"]["name"])
        self.assertEqual(body["preconditions"], {"uid": observed["metadata"]["uid"], "resourceVersion": "10"})
        self.assertEqual(body["propagationPolicy"], "Foreground")
        self.deletions.append(kind)
        if self.denied:
            raise ValueError("denied")
        self.objects[kind] = None
        if kind == "kubernetes_service" and not self.endpoint_cleanup_pending:
            self.extra_objects = [entry for entry in self.extra_objects
                                  if not (entry["resource"] == "endpoints" and
                                          entry["object"]["metadata"]["name"] == name)]
        if self.lost_ack:
            raise ValueError("lost acknowledgement")
        return {}

    def aws(self, label, service, operation, *arguments):
        self.assertEqual((label, service), (self.scope[6], "iam"))
        if operation == "list-roles":
            return {"Roles": [copy.deepcopy(self.role)] if self.role else []}
        if operation in ("list-attached-role-policies", "list-instance-profiles-for-role", "list-role-policies"):
            key = {"list-attached-role-policies": "AttachedPolicies",
                   "list-instance-profiles-for-role": "InstanceProfiles", "list-role-policies": "PolicyNames"}[operation]
            return {key: [self.policy_name] if key == "PolicyNames" and self.policy_name else []}
        if operation == "get-role-policy":
            return {"RoleName": self.intent["owned"]["iam_role"], "PolicyName": self.policy_name,
                    "PolicyDocument": copy.deepcopy(self.policy)}
        if operation == "delete-role-policy":
            self.assertEqual(arguments, ("--role-name", self.intent["owned"]["iam_role"], "--policy-name", self.policy_name))
            self.deletions.append("iam_role_policy")
            self.policy_name = None
            if self.policy_lost_ack:
                raise ValueError("lost policy delete acknowledgement")
            return {}
        self.assertEqual(operation, "delete-role")
        self.assertEqual(arguments, ("--role-name", self.intent["owned"]["iam_role"]))
        self.deletions.append("iam_role")
        self.role = None
        if self.lost_ack:
            raise ValueError("lost acknowledgement")
        return {}

    def retire(self, read_state=None, api=None, aws=None):
        return cleanup.retire(self.scope, self.intent, self.selection, self.store, "pilot", "a" * 40,
                              api or self.provider, read_state or self.read_state, aws or self.aws, lambda: self.now)


class OptionalResourceTests(ResourceFixture, unittest.TestCase):
    def setUp(self):
        self.setup_resources()

    def test_failed_removal_and_recovery_survive_fresh_process(self):
        self.denied = True
        with self.assertRaisesRegex(ValueError, "remains present"):
            self.retire()
        observations = [json.loads(raw) for key, raw in self.store.objects.items()
                        if key[2].endswith("-observation")]
        self.assertEqual(len(observations), 1)
        self.assertEqual((observations[0]["response"], observations[0]["state"]), ("error", "present"))
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.store.objects)
        self.store = fresh
        self.denied = False
        self.now += datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)
        receipt = self.retire(read_state=mock.Mock(side_effect=AssertionError("do not re-adopt state")))
        history = receipt["removal_history"]
        self.assertEqual((history["failed_attempts"], history["recovered_resources"], history["unknown_attempts"]), (1, 1, 0))
        self.assertEqual(history["attempts"], history["observed_attempts"])

    def test_interrupted_history_resumes_in_a_new_interpreter(self):
        self.denied = True
        with self.assertRaises(ValueError):
            self.retire()
        snapshot = {"objects": [[list(key), raw.decode()] for key, raw in self.store.objects.items()],
                    "now": (self.now + datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)).isoformat()}
        script = """import datetime, json, sys
from unittest import mock
from modules.insights.tests.devlake_poc.test_optional_resource_cleanup import OptionalResourceTests
snapshot = json.load(sys.stdin)
fixture = OptionalResourceTests('runTest')
fixture.setUp()
fixture.now = datetime.datetime.fromisoformat(snapshot['now'])
fixture.store.objects = {tuple(key): raw.encode() for key, raw in snapshot['objects']}
receipt = fixture.retire(read_state=mock.Mock(side_effect=AssertionError('must restore sealed ownership')))
assert fixture.readback(receipt) == [receipt]
print(json.dumps(receipt))
"""
        result = subprocess.run([sys.executable, "-c", script], input=json.dumps(snapshot), text=True,
                                capture_output=True, check=True, timeout=30, cwd=Path(__file__).resolve().parents[4])
        history = json.loads(result.stdout)["removal_history"]
        self.assertEqual((history["failed_attempts"], history["recovered_resources"], history["unknown_attempts"]), (1, 1, 0))

    def readback(self, receipt):
        config = {"campaign_id": "pilot", "source_revision": "a" * 40,
                  "windows": {f"window-{window:02}": {"collection": {"source_revision": "a" * 40},
                                                       "profile": {"source_revision": "a" * 40}} for window in range(12)},
                  "optional_workloads": {"connectors": self.selection}}
        operating_batch_source.publish_inventory(config, self.store, "pilot", "a" * 40)
        record = {"campaign": {"campaign_id": "pilot", "source_revision": "a" * 40},
                  "optional_resources": {"connectors": self.intent}, "optional_cleanup": [receipt],
                  "artifacts": {"api": {"repository_uri": self.intent["image"].split("@")[0],
                                        "digest": self.intent["image"].split("@")[1]}}}
        return cleanup.observe_receipts(config, self.store, self.scope, record,
                                        self.provider, self.aws, lambda: self.now)

    def test_lost_acknowledgements_are_absence_not_failed_removal(self):
        self.lost_ack = self.store.lost_ack = True
        receipt = self.retire()
        history = receipt["removal_history"]
        self.assertGreater(history["attempts"], 0)
        self.assertEqual((history["failed_attempts"], history["recovered_resources"], history["unknown_attempts"]), (0, 0, 0))
        self.assertEqual(self.readback(receipt), [receipt])

    def test_acknowledged_pending_removal_is_not_a_recovered_failure(self):
        def pending(config, verb, kind, name="", body=None):
            return {} if verb == "delete" else self.provider(config, verb, kind, name, body)

        with self.assertRaisesRegex(ValueError, "remains present"):
            self.retire(api=pending)
        self.now += datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)
        receipt = self.retire()
        self.assertEqual(receipt["removal_history"]["failed_attempts"], 0)
        self.assertEqual(receipt["removal_history"]["recovered_resources"], 0)
        self.assertEqual(self.readback(receipt), [receipt])

    def test_unknown_readback_is_not_reclassified_as_a_failed_removal(self):
        deleted = False

        def unavailable(config, verb, kind, name="", body=None):
            nonlocal deleted
            if verb == "delete":
                deleted = True
                raise ValueError("provider unavailable")
            if deleted:
                raise ValueError("readback unavailable")
            return self.provider(config, verb, kind, name, body)

        with self.assertRaisesRegex(ValueError, "readback unavailable"):
            self.retire(api=unavailable)
        self.now += datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)
        receipt = self.retire()
        history = receipt["removal_history"]
        self.assertEqual((history["failed_attempts"], history["recovered_resources"], history["unknown_attempts"]), (0, 0, 1))
        self.assertEqual(self.readback(receipt), [receipt])

    def test_corrupt_or_foreign_observations_refuse_before_more_effects(self):
        self.denied = True
        with self.assertRaises(ValueError):
            self.retire()
        key = next(key for key in self.store.objects if key[2].endswith("-observation"))
        raw = self.store.objects[key]
        self.denied = False
        self.now += datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)
        before = list(self.deletions)
        for change in ({"attempt_sha256": "0" * 64}, {"state": "invented"}, {"response": "invented"},
                       {"at": "1900-01-01T00:00:00Z"}, {"at": "2999-01-01T00:00:00Z"}):
            with self.subTest(change=change):
                self.store.objects[key] = cleanup.workload_cleanup._bytes({**json.loads(raw), **change})
                with self.assertRaisesRegex(ValueError, "optional removal observation"):
                    self.retire()
                self.assertEqual(self.deletions, before)
        self.store.objects[key] = b"corrupt"
        with self.assertRaisesRegex(ValueError, "checkpoint is corrupt"):
            self.retire()
        self.assertEqual(self.deletions, before)

    def test_sealed_receipt_rejects_missing_or_changed_history_on_replay_and_readback(self):
        receipt = self.retire()
        key = next(key for key in self.store.objects if key[2].endswith("-observation"))
        raw = self.store.objects.pop(key)
        before = list(self.deletions)
        with self.assertRaisesRegex(ValueError, "history differs"):
            self.retire()
        with self.assertRaisesRegex(ValueError, "receipts differ"):
            self.readback(receipt)
        self.store.objects[key] = cleanup.workload_cleanup._bytes({**json.loads(raw), "response": "error"})
        with self.assertRaisesRegex(ValueError, "history differs"):
            self.retire()
        with self.assertRaisesRegex(ValueError, "receipts differ"):
            self.readback(receipt)
        self.assertEqual(self.deletions, before)

    def test_legacy_receipts_do_not_invent_history_on_restart(self):
        receipt = self.retire()
        receipt.pop("removal_history")
        for key in list(self.store.objects):
            if key[2].endswith("-receipt"):
                self.store.objects[key] = cleanup.workload_cleanup._bytes(receipt)
            elif key[2].endswith("-observation"):
                del self.store.objects[key]
        self.assertEqual(self.retire(), receipt)
        self.assertEqual(self.readback(receipt), [receipt])
        self.assertNotIn("removal_history", receipt)

    def test_complete_owned_removal_and_fresh_process_lost_ack_replay(self):
        self.lost_ack = True
        self.store.lost_ack = True
        receipt = self.retire()
        self.assertEqual(receipt["outcome"], "absent")
        self.assertEqual(receipt["scope"], "optional-owned-resource-absence")
        self.assertEqual(set(self.deletions), set(self.intent["owned"]) - {"kubernetes_deployment"})
        self.assertIsNone(self.role)
        self.assertTrue(all(value is None for value in self.objects.values()))
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.store.objects)
        self.store = fresh
        before = list(self.deletions)
        self.assertEqual(self.retire(read_state=mock.Mock(side_effect=AssertionError("do not re-adopt state"))), receipt)
        self.assertEqual(self.deletions, before)

    def test_controller_endpoints_without_owner_reference_allow_service_cleanup(self):
        for omitted_subsets in (False, True):
            with self.subTest(omitted_subsets=omitted_subsets):
                self.setup_resources()
                endpoint = self.add_endpoints()
                if omitted_subsets:
                    endpoint.pop("subsets")
                self.assertNotIn("ownerReferences", endpoint["metadata"])
                self.lost_ack = True
                receipt = self.retire()
                self.assertEqual(receipt["outcome"], "absent")
                self.assertEqual(self.extra_objects, [])
                self.assertLess(self.deletions.index("kubernetes_service"), self.deletions.index("kubernetes_namespace"))
                self.assertNotIn("endpoints", self.deletions)

    def test_endpoint_slices_still_require_service_ownership(self):
        endpoint = self.add_endpoints()
        endpoint.update(apiVersion="discovery.k8s.io/v1", kind="EndpointSlice", endpoints=[])
        endpoint.pop("subsets")
        self.extra_objects[0]["resource"] = "endpointslices.discovery.k8s.io"
        with self.assertRaisesRegex(ValueError, "unowned resources"):
            self.retire()
        self.assertEqual(self.deletions, [])

    def test_unrelated_manual_or_nonempty_endpoints_refuse_before_mutation(self):
        for mutation in (
                lambda endpoint: endpoint["metadata"].update(name="unrelated"),
                lambda endpoint: endpoint["metadata"].update(namespace="unrelated"),
                lambda endpoint: endpoint["metadata"].update(labels={}),
                lambda endpoint: endpoint["metadata"]["labels"].update({"endpoints.kubernetes.io/managed-by": "manual"}),
                lambda endpoint: endpoint.update(subsets=[{"addresses": [{"ip": "192.0.2.1"}]}]),
                lambda endpoint: endpoint.update(apiVersion="custom.example/v1"),
                lambda endpoint: endpoint["metadata"].update(ownerReferences=[{"kind": "Service", "uid": "foreign"}])):
            with self.subTest(mutation=mutation):
                self.setup_resources()
                mutation(self.add_endpoints())
                with self.assertRaisesRegex(ValueError, "optional namespace (contains unowned resources|inventory identity differs)"):
                    self.retire()
                self.assertEqual(self.deletions, [])

    def test_endpoints_require_a_matching_live_selector_service(self):
        for service in (None, {"type": "ClusterIP", "selector": {}},
                        {"type": "ExternalName", "externalName": "example.test"}):
            with self.subTest(service=service):
                self.setup_resources()
                self.add_endpoints()
                if service is None:
                    self.objects["kubernetes_service"] = None
                else:
                    self.objects["kubernetes_service"]["spec"] = service
                with self.assertRaisesRegex(ValueError, "unowned resources"):
                    self.retire()
                self.assertEqual(self.deletions, [])

    def test_lingering_endpoints_block_namespace_deletion_until_independent_absence(self):
        self.add_endpoints()
        self.endpoint_cleanup_pending = True
        with self.assertRaisesRegex(ValueError, "shared or retained resources"):
            self.retire()
        self.assertIsNone(self.objects["kubernetes_service"])
        self.assertNotIn("kubernetes_namespace", self.deletions)
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.store.objects))
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.store.objects)
        self.store = fresh
        self.extra_objects = []
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(self.deletions.count("kubernetes_service"), 1)

    def test_missing_or_duplicate_owned_state_refuses_before_effects(self):
        original = copy.deepcopy(self.state)
        for change in (lambda: self.state["resources"].pop(),
                       lambda: self.state["resources"].append(copy.deepcopy(self.state["resources"][-1]))):
            self.state = copy.deepcopy(original)
            self.store = IntentStore()
            change()
            self.pin()
            with self.assertRaisesRegex(ValueError, "complete pinned Terraform"):
                self.retire()
            self.assertEqual(self.deletions, [])

    def test_changed_state_pin_refuses_before_effects(self):
        self.state["serial"] += 1
        with self.assertRaisesRegex(ValueError, "state pin differs"):
            self.retire()
        self.assertEqual(self.deletions, [])

    def test_changed_resource_or_role_uid_refuses_before_effects(self):
        for target in ("kubernetes_service", "iam_role"):
            self.setup_resources()
            if target == "iam_role":
                self.role["RoleId"] = "AROA" + "B" * 17
            else:
                self.objects[target]["metadata"]["uid"] = "99999999-9999-9999-9999-999999999999"
            with self.assertRaisesRegex(ValueError, "Terraform ownership"):
                self.retire()
            self.assertEqual(self.deletions, [])

    def test_shared_workload_preserves_network_policies_and_identity(self):
        self.extra_objects = [{"resource": "pods", "object": {"metadata": {
            "namespace": self.intent["owned"]["kubernetes_namespace"], "name": "shared-worker"}}}]
        with self.assertRaisesRegex(ValueError, "unowned resources"):
            self.retire()
        self.assertEqual(self.deletions, [])
        self.assertIsNotNone(self.objects["kubernetes_network_policy_deny"])

    def test_retained_data_namespace_is_not_deleted_or_given_absence_receipt(self):
        self.intent["retained"] = {"ca_configmap": "database-ca", "database": "kept"}
        self.extra_objects = [{"resource": "configmaps", "object": {"metadata": {
            "namespace": self.intent["owned"]["kubernetes_namespace"], "name": "database-ca"}}}]
        with self.assertRaisesRegex(ValueError, "qualified expiry and cost disposition"):
            self.retire()
        self.assertNotIn("kubernetes_namespace", self.deletions)
        self.assertIsNotNone(self.objects["kubernetes_namespace"])
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.store.objects))

    def test_unowned_iam_dependencies_refuse_before_any_mutation(self):
        def foreign(label, service, operation, *arguments):
            if operation == "list-attached-role-policies":
                return {"AttachedPolicies": [{"PolicyArn": "shared-policy"}]}
            return self.aws(label, service, operation, *arguments)

        with self.assertRaisesRegex(ValueError, "unowned dependencies"):
            self.retire(aws=foreign)
        self.assertEqual(self.deletions, [])

    def test_changed_inline_policy_is_not_deleted(self):
        self.policy["Statement"][0]["Resource"] = "*"
        with self.assertRaisesRegex(ValueError, "policy differs"):
            self.retire()
        self.assertEqual(self.deletions, [])

    def test_inline_policy_lost_ack_resumes_without_repeating_delete(self):
        self.policy_lost_ack = True
        with self.assertRaisesRegex(ValueError, "IAM role remains present"):
            self.retire()
        self.assertIsNone(self.policy_name)
        self.assertIsNotNone(self.role)
        fresh = IntentStore()
        fresh.objects = copy.deepcopy(self.store.objects)
        self.store = fresh
        with self.assertRaisesRegex(ValueError, "in flight"):
            self.retire()
        self.now += datetime.timedelta(seconds=60)
        self.assertEqual(self.retire()["outcome"], "absent")
        self.assertEqual(self.deletions.count("iam_role_policy"), 1)
        self.assertEqual(self.deletions.count("iam_role"), 1)

    def test_legacy_intent_is_readable_but_does_not_authorize_unregistered_policy_deletion(self):
        self.assertEqual(self.intent["owned"]["iam_role_policy"].split("/")[1], "profile-discovery-pages")
        self.intent["owned"].pop("iam_role_policy")
        cleanup.intent_ledger.validate({"connectors": self.intent}, self.scope[2], self.scope[3], {
            "api": {"repository_uri": self.intent["image"].split("@")[0], "digest": self.intent["image"].split("@")[1]}})
        with self.assertRaisesRegex(ValueError, "unowned dependencies"):
            self.retire()
        self.assertEqual(self.deletions, [])

    def test_unknown_role_inventory_is_not_absence(self):
        for listing in ({"Roles": [], "IsTruncated": True}, {"Roles": [None]}, {"Roles": [], "NextToken": "more"}):
            with self.subTest(listing=listing), self.assertRaisesRegex(ValueError, "inventory is incomplete"):
                self.retire(aws=mock.Mock(return_value=listing))
        self.assertEqual(self.deletions, [])

    def test_denied_delete_has_bounded_attempts_and_no_absence_receipt(self):
        self.denied = True
        for attempt in range(3):
            with self.assertRaisesRegex(ValueError, "remains present"):
                self.retire()
            with self.assertRaisesRegex(ValueError, "in flight"):
                self.retire()
            self.now += datetime.timedelta(seconds=60)
        with self.assertRaisesRegex(ValueError, "retry limit"):
            self.retire()
        self.assertEqual(len(self.deletions), 3)
        self.assertFalse(any(key[2].endswith("-receipt") for key in self.store.objects))

    def test_private_storage_outage_prevents_effects(self):
        self.store.put_object = mock.Mock(side_effect=ValueError("unavailable"))
        with self.assertRaisesRegex(ValueError, "write was not confirmed"):
            self.retire()
        self.assertEqual(self.deletions, [])

    def test_replacement_after_receipt_is_not_redeleted(self):
        self.retire()
        count = len(self.deletions)
        self.role = {"RoleName": self.intent["owned"]["iam_role"], "RoleId": "AROA" + "B" * 17,
                     "Arn": f"arn:aws:iam::{self.scope[2]}:role/{self.intent['owned']['iam_role']}"}
        with self.assertRaisesRegex(ValueError, "Terraform ownership"):
            self.retire()
        self.assertEqual(len(self.deletions), count)

    def test_native_transport_discovers_all_namespaced_resource_kinds(self):
        replies = [b"pods\nconfigmaps\n", b'{"metadata":{},"items":[]}', b'{"metadata":{},"items":[]}']
        with mock.patch.object(cleanup.subprocess, "run", side_effect=[mock.Mock(stdout=raw) for raw in replies]) as run:
            result = cleanup.kubernetes({**self.selection, "namespace": "owned"}, "get", "inventory")
        self.assertEqual(result, [])
        self.assertEqual(len(run.call_args_list), 3)
        self.assertIn("--namespaced=true", run.call_args_list[0].args[0])
        for call in run.call_args_list[1:]:
            self.assertIn("--chunk-size=0", call.args[0])
            self.assertIn("owned", call.args[0])

    def test_native_transport_rejects_incomplete_namespace_inventory(self):
        replies = [b"pods\n", b'{"metadata":{"continue":"next"},"items":[]}']
        with mock.patch.object(cleanup.subprocess, "run", side_effect=[mock.Mock(stdout=raw) for raw in replies]), \
                self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            cleanup.kubernetes({**self.selection, "namespace": "owned"}, "get", "inventory")

    def test_native_delete_transports_use_uid_preconditions_and_exact_paths(self):
        body = {"preconditions": {"uid": "selected", "resourceVersion": "10"}}
        for kind, prefix in (("kubernetes_namespace", "/api/v1/namespaces/name"),
                             ("kubernetes_network_policy", "/apis/networking.k8s.io/v1/namespaces/owned/networkpolicies/name")):
            with mock.patch.object(cleanup.subprocess, "run", return_value=mock.Mock(stdout=b"{}")) as run:
                cleanup.kubernetes({**self.selection, "namespace": "owned"}, "delete", kind, "name", body)
            self.assertEqual(run.call_args.args[0][-4:], ["--raw", prefix, "-f", "-"])
            self.assertEqual(json.loads(run.call_args.kwargs["input"]), body)

    def test_independent_readback_matches_protected_and_private_receipts_without_writes(self):
        receipt = self.retire()
        config = {"campaign_id": "pilot", "source_revision": "a" * 40,
                  "windows": {f"window-{window:02}": {"collection": {"source_revision": "a" * 40},
                                                       "profile": {"source_revision": "a" * 40}} for window in range(12)},
                  "optional_workloads": {"connectors": self.selection}}
        operating_batch_source.publish_inventory(config, self.store, "pilot", "a" * 40)
        record = {"campaign": {"campaign_id": "pilot", "source_revision": "a" * 40},
                  "optional_resources": {"connectors": self.intent}, "optional_cleanup": [receipt],
                  "artifacts": {"api": {"repository_uri": self.intent["image"].split("@")[0],
                                        "digest": self.intent["image"].split("@")[1]}}}
        before = copy.deepcopy(self.store.objects)
        self.assertEqual(cleanup.observe_receipts(config, self.store, self.scope, record,
                                                  self.provider, self.aws, lambda: self.now), [receipt])
        self.assertEqual(before, self.store.objects)
        record["optional_cleanup"] = [{**receipt, "state_sha256": "0" * 64}]
        with self.assertRaisesRegex(ValueError, "receipts differ"):
            cleanup.observe_receipts(config, self.store, self.scope, record, self.provider, self.aws, lambda: self.now)
        record["optional_cleanup"] = [receipt]
        changed = copy.deepcopy(config)
        changed["optional_workloads"]["connectors"]["kubeconfig"] = "/private/foreign"
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            cleanup.observe_receipts(changed, self.store, self.scope, record, self.provider, self.aws, lambda: self.now)
        self.assertEqual(before, self.store.objects)

    def test_missing_or_forged_receipt_cannot_authorize_artifact_retirement(self):
        receipt = self.retire()
        intents = {"connectors": self.intent}
        binding = {"campaign_id": "pilot", "source_revision": "a" * 40}
        cleanup.validate_receipts([receipt], intents, binding, self.now)
        for mutation in (lambda item: item.update(source_revision="b" * 40),
                         lambda item: item.update(outcome="retained"),
                         lambda item: item["resources"].pop("iam_role"),
                         lambda item: item["resources"]["iam_role"].update(uid="foreign")):
            altered = copy.deepcopy(receipt)
            mutation(altered)
            with self.assertRaises(ValueError):
                cleanup.validate_receipts([altered], intents, binding, self.now)
        with self.assertRaises(ValueError):
            cleanup.validate_receipts([], intents, binding, self.now)


class OptionalResourceCampaignTests(campaign_tests.CampaignFixture):
    def test_protected_cli_removes_owned_resources_then_artifacts_with_independent_readback(self):
        self.run_campaign()

    def test_delayed_schedule_can_be_acknowledged_after_resource_receipt_readback(self):
        self.run_campaign(delayed=True)

    def test_protected_cli_resumes_failed_resource_removal_before_artifact_retirement(self):
        observed = self.run_campaign(failed_removal=True)
        history = next(iter(observed["optional_removal_recovery"]["histories"].values()))
        self.assertEqual((history["failed_attempts"], history["recovered_resources"], history["unknown_attempts"]), (1, 1, 0))

    def test_protected_cli_records_optional_job_provenance_for_independent_readback(self):
        observed = self.run_campaign(execution=True)
        proof = observed["optional_removal_execution"]
        self.assertEqual(proof["status"], "complete")
        self.assertEqual(proof["modes"], ["scheduled"])
        self.assertGreater(proof["verified_attempts"], 0)
        self.assertEqual(proof["source_revision"], self.revision)
        self.assertNotEqual(proof["source_revision"], self.source_revision)

    def run_campaign(self, delayed=False, failed_removal=False, execution=False):
        if delayed:
            self.record["expires_at"] = "2000-01-01T00:00:00Z"
            self.launch["expires_at"] = self.record["expires_at"]
            self.record["campaign"]["launch_sha256"] = hashlib.sha256(json.dumps(self.launch).encode()).hexdigest()
        resource = OptionalResourceTests("runTest")
        resource.setUp()
        resource.add_endpoints()
        resource.scope = self.finalize.get_registered("finalizer", allow_expired=True)[0]
        resource.intent = cleanup.intent_ledger.connectors(
            {"aws_account_id": self.account, "aws_region": "us-east-1", "environment": "dev"},
            self.record["artifacts"]["api"]["repository_uri"] + "@" + self.record["artifacts"]["api"]["digest"])
        resource.role["Arn"] = f"arn:aws:iam::{self.account}:role/{resource.role['RoleName']}"
        resource.state["resources"][-1]["instances"][0]["attributes"]["arn"] = resource.role["Arn"]
        resource.pin()
        deployment = workload_tests.OptionalWorkloadTests("runTest")
        deployment.setUp()
        deployment.intent, deployment.selection = resource.intent, resource.selection
        deployment.deployment["spec"]["template"]["spec"]["containers"][0]["image"] = resource.intent["image"]
        self.record["optional_resources"] = {"connectors": resource.intent}
        sources = {"campaign_id": self.campaign_id, "source_revision": self.source_revision,
                   "windows": {f"window-{window:02}": {"collection": {"source_revision": self.source_revision},
                                                        "profile": {"source_revision": self.source_revision}}
                               for window in range(12)}, "optional_workloads": {"connectors": resource.selection}}
        source_path = Path(self.temporary.name) / "cleanup-source.json"
        source_path.write_text(json.dumps(sources))
        source_path.chmod(0o600)
        original, _ = self.store()
        raw = original._read(self.campaign_id, self.source_revision, "initial")
        store = resource.store
        store.parent = hashlib.sha256(raw).hexdigest()
        store.objects[(self.campaign_id, self.source_revision, "initial")] = raw
        operating_batch_source.publish_inventory(sources, store, self.campaign_id, self.source_revision)
        arguments = ["campaign_cleanup.py", "--config", str(self.config), "--campaign-id", self.campaign_id,
                     "--revision", self.source_revision, "--source-config", str(source_path)]
        moment = [datetime.datetime.now(datetime.timezone.utc)]
        resource.lost_ack = deployment.lost_ack = True
        execution_environment = {
            "ADP_DEVLAKE_RECORD_EXECUTION": "true", "GITHUB_RUN_ID": "101", "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_ACTIONS": "true", "GITHUB_REF": "refs/heads/main", "GITHUB_REPOSITORY": "aws-e/adp",
            "GITHUB_JOB": "probe", "GITHUB_SHA": "c" * 40, "GITHUB_WORKFLOW_SHA": "c" * 40,
            "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/insights-poc-finalize.yml@refs/heads/main",
        } if execution else {}

        def native_read(path):
            base = "repos/aws-e/adp/actions/runs/101/attempts/1"
            if path == base:
                return json.dumps({"id": 101, "run_attempt": 1, "head_sha": "c" * 40, "status": "completed",
                                   "repository": {"full_name": "aws-e/adp"}, "actor": {"login": "scheduler"},
                                   "event": "schedule", "path": ".github/workflows/insights-poc-finalize.yml"}).encode()
            self.assertEqual(path, base + "/jobs?per_page=100")
            return json.dumps({"total_count": 1, "jobs": [{
                "id": 1001, "run_id": 101, "head_sha": "c" * 40, "status": "completed", "name": "probe",
                "conclusion": "success", "runner_name": "controlled-runner",
                "started_at": (moment[0] - datetime.timedelta(seconds=1)).isoformat(),
                "completed_at": moment[0].isoformat()}]}).encode()

        with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "schedule", "GITHUB_ACTOR": "scheduler",
                                          "ADP_DEVLAKE_CAMPAIGN_ID": self.campaign_id,
                                          "ADP_DEVLAKE_CAMPAIGN_REVISION": self.source_revision,
                                          "FEATURE_DEVLAKE_CONNECTORS_ENABLED": "false", **execution_environment}), \
                mock.patch.object(sys, "argv", arguments), \
                mock.patch.object(self.cleanup.checkpoint_store, "Store", return_value=store) as stores, \
                mock.patch.object(cleanup, "datetime", wraps=datetime.datetime) as optional_clock, \
                mock.patch.object(self.finalize, "datetime", wraps=datetime) as finalizer_clock, \
                mock.patch.object(self.artifacts, "now", side_effect=lambda: moment[0]), \
                mock.patch.object(cleanup.optional_workload_cleanup, "kubernetes", side_effect=deployment.provider), \
                mock.patch.object(cleanup.optional_workload_cleanup, "terraform_state", side_effect=resource.read_state), \
                mock.patch.object(cleanup, "kubernetes", side_effect=resource.provider), \
                mock.patch.object(cleanup.finalize, "aws", side_effect=resource.aws):
            optional_clock.now.side_effect = lambda *_: moment[0]
            finalizer_clock.datetime = optional_clock
            if failed_removal:
                resource.denied = True
                with self.assertRaisesRegex(ValueError, "remains present"):
                    self.cleanup.main()
                self.assertNotIn("finalization_complete", self.record)
                self.assertEqual(self.deletions, [])
                resource.denied = False
                moment[0] += datetime.timedelta(seconds=cleanup.workload_cleanup.LEASE_SECONDS)
                fresh = IntentStore()
                fresh.objects, fresh.parent = copy.deepcopy(store.objects), store.parent
                store = fresh
                stores.return_value = store
            if delayed:
                with self.assertRaisesRegex(ValueError, "scheduler missed"):
                    self.cleanup.main()
                with mock.patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_dispatch",
                                                  "GITHUB_ACTOR": self.record["operator"]}), \
                        mock.patch.object(sys, "argv", arguments + ["--mode", "manual"]):
                    self.cleanup.main()
                self.assertIn("operator_acknowledged_at", self.record["finalization_requested"])
            else:
                self.cleanup.main()
            self.assertIn("finalization_complete", self.record)
            self.assertEqual(len(self.record["optional_cleanup"]), 1)
            self.assertEqual(self.record["artifacts"]["api"]["receipt"]["outcome"], "absent")
            count = len(resource.deletions)
            fresh = IntentStore()
            fresh.objects, fresh.parent = copy.deepcopy(store.objects), store.parent
            with mock.patch.object(self.cleanup.checkpoint_store, "Store", return_value=fresh):
                self.cleanup.main()
            self.assertEqual(len(resource.deletions), count)
            import infrastructure_source
            observed = infrastructure_source.finalized_cleanup(
                self.revision, self.finalize.get_registered, self.artifacts.inspect_image,
                {"campaign_store": self.config, "campaign_sources": source_path},
                execution_request=native_read if execution else None)
            self.assertEqual(observed["optional_owned_resources"]["count"], 1)
            self.assertEqual(observed["owned_inventory"]["optional_resources"], self.record["optional_cleanup"])
            self.assertEqual(observed["owned_inventory"]["artifacts"]["api"]["state"], "absent")
            histories = observed["optional_removal_recovery"]["histories"]
            self.assertEqual(len(histories), 1)
            self.assertEqual(next(iter(histories.values())), self.record["optional_cleanup"][0]["removal_history"])
            self.assertNotIn("outcome", observed)
            self.assertNotIn("qualified", observed)
        self.assertEqual(len(deployment.deletes), 1)
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        return observed


if __name__ == "__main__":
    unittest.main()
