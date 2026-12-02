"""Native placement uses trusted Sky state and returns only exact owned JSON."""

import copy
import hashlib
import importlib.util
import json
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from test_aws_hybrid_backend import (
    plugins as _plugins,
    selection,
    selected,
    Provider,
    MODULE,
)

plugins = _plugins


@pytest.fixture
def native(plugins, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "aws_native_placement", MODULE / "images/skypilot/aws_native_placement.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    policy = {
        key: selected()[key]
        for key in (
            "account_id",
            "node_count",
            "disk_size",
            "accelerators",
            "max_gpus_per_node",
        )
    }
    policy["instance_profile"] = selected()["binding"]["instance_profile"]
    value = {
        **selection(),
        "policy": policy,
        "launch_request_id": "example-native-launch",
    }
    labels = module.native_labels(value, policy)
    task = {
        "num_nodes": policy["node_count"],
        "resources": {
            "cloud": "aws",
            "use_spot": True,
            "disk_size": policy["disk_size"],
            "labels": labels,
            "accelerators": policy["accelerators"][0],
        },
    }
    launch = NS(
        request_id=value["launch_request_id"],
        name="sky.launch",
        user_id=hashlib.sha256(value["cluster_name"].encode()).hexdigest()[:8],
        cluster_name=value["cluster_name"],
        status=NS(value="SUCCEEDED"),
        error=None,
        get_error=lambda: {
            "type": "ResourcesUnavailableError",
            "object": NS(no_failover=False),
        },
        request_body=NS(
            cluster_name=value["cluster_name"],
            dryrun=False,
            retry_until_up=False,
            task=json.dumps(task),
            override_skypilot_config={
                "aws": {
                    "remote_identity": policy["instance_profile"],
                    "disk_encrypted": True,
                }
            },
        ),
    )
    handle = NS(
        cluster_name=value["cluster_name"],
        cluster_name_on_cloud=value["cluster_name"] + "-12345678",
        launched_resources=NS(labels=labels, region="us-east-2", cloud="aws"),
    )
    monkeypatch.setattr(module, "require_capability", lambda: None)
    monkeypatch.setattr(
        module,
        "request_for",
        lambda request_id: launch if request_id == launch.request_id else None,
    )
    monkeypatch.setattr(module, "handle_for", lambda name: handle)
    provider = Provider(plugins[1])
    binding = selected()["binding"]
    provider.ec2 = Mock()
    provider.ec2.describe_vpcs.return_value = {
        "Vpcs": [{"VpcId": binding["vpc_id"], "OwnerId": policy["account_id"]}]
    }
    provider.ec2.describe_security_groups.return_value = {
        "SecurityGroups": [
            {
                "GroupId": binding["security_group_id"],
                "VpcId": binding["vpc_id"],
                "OwnerId": policy["account_id"],
                "GroupName": binding["security_group"],
            }
        ]
    }
    return NS(
        module=module,
        refusal=plugins[1].Refusal,
        value=value,
        launch=launch,
        handle=handle,
        provider=provider,
    )


def test_actual_binding_is_json_safe_and_does_not_pick_a_region(native):
    result = native.module.placement(native.value, provider=native.provider)
    assert result["state"] == "selected"
    assert result["region"] == native.handle.launched_resources.region
    assert result["binding"] == {
        **selected()["binding"],
        "vpc_name": selected()["binding"]["vpc_id"],
    }
    assert json.loads(json.dumps(result)) == result


def test_no_instance_handle_is_pending_not_fabricated_binding(native):
    native.provider.rows["describe_instances"] = []
    result = native.module.placement(native.value, provider=native.provider)
    assert result["state"] == "pending" and result["binding"] is None
    assert result["region"] == "us-east-2"


def test_terminated_metadata_retains_exact_binding_for_cleanup(native):
    native.provider.rows["describe_instances"][0]["Instances"][0]["State"]["Name"] = (
        "terminated"
    )
    result = native.module.placement(native.value, provider=native.provider)
    assert result["state"] == "empty" and result["binding"]["region"] == "us-east-2"
    assert result["proof"] == "terminated-instance-metadata"


@pytest.mark.parametrize(
    "status,error,expected",
    [
        ("FAILED", "ResourcesUnavailableError", "empty"),
        ("FAILED", "StopFailoverError", "missing"),
        ("RUNNING", None, "missing"),
        ("SUCCEEDED", None, "missing"),
        ("CANCELLED", None, "missing"),
    ],
)
def test_missing_handle_only_exhausted_owned_native_launch_proves_empty(
    native, monkeypatch, status, error, expected
):
    monkeypatch.setattr(native.module, "handle_for", lambda name: None)
    native.launch.status.value = status
    native.launch.error = {"type": error} if error else None
    result = native.module.placement(native.value)
    assert result["state"] == expected
    assert result["proof"] == (
        "native-launch-exhausted" if expected == "empty" else None
    )


@pytest.mark.parametrize(
    "launch_status,down_status,expected",
    [
        ("FAILED", "SUCCEEDED", "empty"),
        ("SUCCEEDED", "SUCCEEDED", "empty"),
        ("RUNNING", "SUCCEEDED", "missing"),
        ("FAILED", "RUNNING", "missing"),
    ],
)
def test_exact_native_down_proof_never_races_active_launch(
    native, monkeypatch, launch_status, down_status, expected
):
    native.launch.status.value = launch_status
    native.value["down_request_id"] = "example-down"
    down = NS(
        name="sky.down",
        user_id=native.launch.user_id,
        status=NS(value=down_status),
        request_body=NS(cluster_name=native.value["cluster_name"], purge=False),
    )
    monkeypatch.setattr(native.module, "handle_for", lambda name: None)
    monkeypatch.setattr(
        native.module,
        "request_for",
        lambda request_id: down if request_id == "example-down" else native.launch,
    )
    result = native.module.placement(native.value)
    assert result["state"] == expected


@pytest.mark.parametrize(
    "fault",
    [
        "request_user",
        "request_name",
        "request_cluster",
        "request_task",
        "request_profile",
        "fixed_region",
        "other_accelerator",
        "handle_labels",
        "instance_tags",
        "instance_profile",
        "foreign_account",
        "node_count",
    ],
)
def test_foreign_or_changed_original_request_and_ec2_are_refused(native, fault):
    if fault == "request_user":
        native.launch.user_id = "foreign"
    elif fault == "request_name":
        native.launch.name = "sky.down"
    elif fault == "request_cluster":
        native.launch.cluster_name = "foreign"
    elif fault == "request_task":
        task = json.loads(native.launch.request_body.task)
        task["resources"]["labels"]["superplane-operation"] = "foreign"
        native.launch.request_body.task = json.dumps(task)
    elif fault == "request_profile":
        native.launch.request_body.override_skypilot_config["aws"][
            "remote_identity"
        ] = "foreign"
    elif fault in {"fixed_region", "other_accelerator"}:
        task = json.loads(native.launch.request_body.task)
        task["resources"]["region" if fault == "fixed_region" else "accelerators"] = (
            "us-west-2" if fault == "fixed_region" else "H100:1"
        )
        native.launch.request_body.task = json.dumps(task)
    elif fault == "handle_labels":
        native.handle.launched_resources.labels = {}
    else:
        rows = native.provider.rows["describe_instances"]
        node = rows[0]["Instances"][0]
        if fault == "instance_tags":
            node["Tags"] = []
        elif fault == "instance_profile":
            node["IamInstanceProfile"]["Arn"] = "foreign"
        elif fault == "foreign_account":
            rows[0]["OwnerId"] = "000000000003"
        elif fault == "node_count":
            rows[0]["Instances"].append(copy.deepcopy(node))
    with pytest.raises(native.refusal):
        native.module.placement(native.value, provider=native.provider)


@pytest.mark.parametrize("child_labels", [True, False])
def test_multiple_native_choices_preserve_full_allocation_labels(native, child_labels):
    task = json.loads(native.launch.request_body.task)
    resources = task["resources"]
    labels = resources.pop("labels") if child_labels else resources["labels"]
    resources.pop("accelerators")
    native.value["policy"]["accelerators"] = ["H100:1", "A100:1"]
    resources["any_of"] = [
        {"accelerators": gpu, **({"labels": labels.copy()} if child_labels else {})}
        for gpu in native.value["policy"]["accelerators"]
    ]
    native.launch.request_body.task = json.dumps(task)
    assert (
        native.module.placement(native.value, provider=native.provider)["state"]
        == "selected"
    )
    resources["any_of"][0]["region"] = "us-east-2"
    native.launch.request_body.task = json.dumps(task)
    with pytest.raises(native.refusal):
        native.module.placement(native.value, provider=native.provider)


def test_no_failover_resource_error_does_not_prove_empty(native, monkeypatch):
    monkeypatch.setattr(native.module, "handle_for", lambda name: None)
    native.launch.status.value = "FAILED"
    native.launch.error = {
        "type": "ResourcesUnavailableError",
        "object": "trusted-stored-envelope",
    }
    native.launch.get_error = lambda: {
        "type": "ResourcesUnavailableError",
        "object": NS(no_failover=True),
    }
    assert (
        native.module.placement(native.value, provider=native.provider)["state"]
        == "missing"
    )


def on_demand(native):
    native.value["policy"]["spot"] = False
    labels = native.module.native_labels(native.value, native.value["policy"])
    task = json.loads(native.launch.request_body.task)
    task["resources"].update(use_spot=False, labels=labels)
    native.launch.request_body.task = json.dumps(task)
    native.handle.launched_resources.labels = labels
    node = native.provider.rows["describe_instances"][0]["Instances"][0]
    node.pop("InstanceLifecycle")
    return node


def test_native_on_demand_actual_lifecycle_and_trusted_request_must_match(native):
    node = on_demand(native)
    assert (
        native.module.placement(native.value, provider=native.provider)["state"]
        == "selected"
    )
    node["InstanceLifecycle"] = "spot"
    with pytest.raises(native.refusal):
        native.module.placement(native.value, provider=native.provider)
    node.pop("InstanceLifecycle")
    task = json.loads(native.launch.request_body.task)
    task["resources"]["use_spot"] = True
    native.launch.request_body.task = json.dumps(task)
    with pytest.raises(native.refusal):
        native.module.placement(native.value, provider=native.provider)


def test_legacy_spot_cannot_observe_on_demand_as_approved(native):
    native.provider.rows["describe_instances"][0]["Instances"][0].pop(
        "InstanceLifecycle"
    )
    with pytest.raises(native.refusal):
        native.module.placement(native.value, provider=native.provider)
