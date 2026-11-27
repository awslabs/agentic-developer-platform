"""Offline qualification of native AWS termination and failover boundaries."""

import copy
from contextlib import ExitStack, nullcontext
import hashlib
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock, patch
from sky.clouds import AWS, Region
from sky.utils import resources_utils
from sky.provision import provisioner, common as provision_common
from sky.provision.aws import instance as aws_instance, adp_fallback_cleanup


class FallbackCleanupQualification(unittest.TestCase):
    def setUp(self):
        self.labels = {
            "superplane-org": "example-org",
            "superplane-workspace": "11111111-1111-4111-8111-111111111111",
            "superplane-operation": "22222222-2222-4222-8222-222222222222",
            "superplane-allocation": "33333333-3333-4333-8333-333333333333",
        }
        self.name = (
            "sp-"
            + hashlib.sha256(
                json.dumps(
                    [
                        self.labels["superplane-org"],
                        self.labels["superplane-workspace"],
                        self.labels["superplane-allocation"],
                    ]
                ).encode()
            ).hexdigest()[:32]
        )
        self.labels["superplane-capacity"] = self.name
        self.node = NS(
            id="i-0123456789abcdef0",
            state={"Name": "running"},
            tags=[{"Key": k, "Value": v} for k, v in self.labels.items()],
        )
        self.ec2 = Mock()
        self.ec2.instances.filter.return_value = [self.node]
        self.config = {
            "region": "us-west-2",
            "security_group": {
                "GroupName": "example-existing-group",
                "ManagedBySkyPilot": False,
            },
        }

    def terminate(self):
        with patch.object(aws_instance, "_default_ec2_resource", return_value=self.ec2):
            aws_instance.terminate_instances(self.name, self.config)

    def test_actual_stored_request_error_preserves_no_failover(self):
        from sky import exceptions
        from sky.server.requests.payloads import LaunchBody
        from sky.server.requests.requests import Request, RequestStatus

        from aws_native_placement import empty_proof

        for no_failover in (False, True):
            request = Request(
                request_id="qualification-launch",
                name="sky.launch",
                entrypoint=lambda: None,
                request_body=LaunchBody(task="{}", cluster_name=self.name, env_vars={}),
                status=RequestStatus.FAILED,
                created_at=0,
                user_id="12345678",
                cluster_name=self.name,
            )
            request.set_error(
                exceptions.ResourcesUnavailableError(
                    "qualification", no_failover=no_failover
                )
            )
            self.assertEqual(set(request.error), {"object", "type", "message"})
            self.assertEqual(
                empty_proof({"cluster_name": self.name}, request),
                None if no_failover else "native-launch-exhausted",
            )
        request.set_error(provision_common.StopFailoverError("cleanup timeout"))
        self.assertIsNone(empty_proof({"cluster_name": self.name}, request))

    def test_actual_aws_teardown_waits_exact_ids_and_retry_only_waits(self):
        events = []
        self.ec2.meta.client.terminate_instances.side_effect = (
            lambda **kw: events.append("terminate")
        )
        self.ec2.meta.client.get_waiter.return_value.wait.side_effect = (
            lambda **kw: events.append("wait")
        )
        self.terminate()
        self.assertEqual(events, ["terminate", "wait"])
        self.ec2.meta.client.terminate_instances.assert_called_once_with(
            InstanceIds=[self.node.id]
        )
        self.ec2.meta.client.get_waiter.return_value.wait.assert_called_once_with(
            InstanceIds=[self.node.id], WaiterConfig={"Delay": 5, "MaxAttempts": 24}
        )
        self.ec2.meta.client.reset_mock()
        self.node.state["Name"] = "shutting-down"
        self.terminate()
        self.ec2.meta.client.terminate_instances.assert_not_called()
        self.ec2.meta.client.get_waiter.return_value.wait.assert_called_once()
        states = self.ec2.instances.filter.call_args.kwargs["Filters"][-1]["Values"]
        self.assertIn("shutting-down", states)

    def test_empty_and_untagged_capacity_skip_wait(self):
        for rows in ([], [NS(tags=[], id=self.node.id, state={"Name": "running"})]):
            self.ec2.instances.filter.return_value = rows
            self.assertFalse(
                adp_fallback_cleanup.terminate_owned_cluster(
                    self.ec2, self.name, aws_instance._cluster_name_filter(self.name)
                )
            )
        self.ec2.meta.client.get_waiter.assert_not_called()
        self.ec2.meta.client.terminate_instances.assert_not_called()

    def test_foreign_allocation_is_never_terminated(self):
        self.node.tags[0]["Value"] = "another-org"
        with self.assertRaises(RuntimeError):
            self.terminate()
        self.ec2.meta.client.terminate_instances.assert_not_called()
        self.ec2.meta.client.get_waiter.assert_not_called()

    def test_native_default_sky_group_waits_before_next_candidate(self):
        self.config["security_group"] = {
            "GroupName": aws_instance.aws_cloud.DEFAULT_SECURITY_GROUP_NAME,
            "ManagedBySkyPilot": True,
        }
        self.terminate()
        self.ec2.meta.client.terminate_instances.assert_called_once_with(
            InstanceIds=[self.node.id]
        )
        self.ec2.meta.client.get_waiter.return_value.wait.assert_called_once_with(
            InstanceIds=[self.node.id], WaiterConfig={"Delay": 5, "MaxAttempts": 24}
        )

    def test_ordinary_worker_and_managed_group_teardown_remain_native(self):
        for worker_only, managed, untagged in (
            (True, False, False),
            (False, True, True),
            (False, False, True),
        ):
            with self.subTest(
                worker_only=worker_only, managed=managed, untagged=untagged
            ):
                self.ec2.reset_mock()
                self.node.tags = (
                    []
                    if untagged
                    else [{"Key": k, "Value": v} for k, v in self.labels.items()]
                )
                config = copy.deepcopy(self.config)
                config["security_group"]["ManagedBySkyPilot"] = managed
                if managed:
                    config["security_group"]["GroupName"] = (
                        aws_instance.aws_cloud.DEFAULT_SECURITY_GROUP_NAME
                    )
                collection = Mock()
                collection.__iter__ = Mock(return_value=iter([self.node]))
                with (
                    patch.object(
                        aws_instance, "_default_ec2_resource", return_value=self.ec2
                    ),
                    patch.object(
                        aws_instance, "_filter_instances", return_value=collection
                    ),
                    patch.object(
                        aws_instance, "_get_vpc_id", return_value="vpc-example"
                    ),
                    patch.object(
                        aws_instance.aws_config,
                        "get_security_group_from_vpc_id",
                        return_value=None,
                    ),
                ):
                    aws_instance.terminate_instances(
                        self.name, config, worker_only=worker_only
                    )
                collection.terminate.assert_called_once()
                self.ec2.meta.client.get_waiter.assert_not_called()
                if not untagged:
                    self.ec2.instances.filter.assert_not_called()

    def test_waiter_timeout_stops_native_region_failover(self):
        from botocore.exceptions import WaiterError

        timeout = WaiterError(
            name="InstanceTerminated", reason="Max attempts exceeded", last_response={}
        )
        self.node.state["Name"] = "shutting-down"
        self.ec2.meta.client.get_waiter.return_value.wait.side_effect = timeout
        config = {
            "provider": self.config,
            "auth": {},
            "head_node_type": "head",
            "available_node_types": {"head": {"node_config": {}}},
        }
        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    provisioner.global_user_state,
                    "get_cluster_yaml_dict",
                    return_value=config,
                )
            )
            stack.enter_context(
                patch.object(
                    provisioner.provision_logging,
                    "setup_provision_logging",
                    return_value=nullcontext(),
                )
            )
            launch = stack.enter_context(
                patch.object(
                    provisioner,
                    "_bulk_provision",
                    side_effect=RuntimeError("example capacity failure"),
                )
            )
            stack.enter_context(patch.object(provisioner.time, "sleep"))
            stack.enter_context(
                patch.object(
                    aws_instance, "_default_ec2_resource", return_value=self.ec2
                )
            )
            stack.enter_context(
                patch.object(
                    provisioner.provision,
                    "terminate_instances",
                    side_effect=lambda cloud,
                    name,
                    config: aws_instance.terminate_instances(name, config),
                )
            )
            with self.assertRaises(provision_common.StopFailoverError):
                provisioner.bulk_provision(
                    AWS(),
                    Region("us-west-2"),
                    None,
                    resources_utils.ClusterName(self.name, self.name),
                    1,
                    "unused",
                    False,
                    "/tmp/unused",
                )
            launch.assert_called_once()
            self.assertEqual(
                self.ec2.meta.client.get_waiter.return_value.wait.call_count, 3
            )
            self.ec2.meta.client.terminate_instances.assert_not_called()


if __name__ == "__main__":
    unittest.main()
