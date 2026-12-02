"""JSON-only observations of native SkyPilot AWS placement for one allocation."""

import hashlib
import json
import re

from aws_hybrid_backend import (
    Provider,
    allocation_tags,
    cloud_name_for,
    handle_for,
    owned,
    require,
    scope,
)


def validate_policy(value):
    require(
        isinstance(value, dict)
        and set(value) - {"spot"}
        == {
            "account_id",
            "instance_profile",
            "node_count",
            "disk_size",
            "accelerators",
            "max_gpus_per_node",
        }
    )
    require(type(value.get("spot", True)) is bool)
    require(
        isinstance(value["account_id"], str)
        and re.fullmatch(r"\d{12}", value["account_id"])
    )
    require(
        isinstance(value["instance_profile"], str)
        and re.fullmatch(r"[A-Za-z0-9+=,.@_-]{1,128}", value["instance_profile"])
    )
    for key, low, high in (
        ("node_count", 1, 8),
        ("disk_size", 20, 2048),
        ("max_gpus_per_node", 1, 8),
    ):
        require(type(value[key]) is int and low <= value[key] <= high)
    choices = value["accelerators"]
    require(isinstance(choices, list) and 1 <= len(choices) <= 8)
    require(
        all(
            isinstance(choice, str)
            and re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}:[1-8]", choice)
            and int(choice.rsplit(":", 1)[1]) <= value["max_gpus_per_node"]
            for choice in choices
        )
    )
    require(len(set(choices)) == len(choices))
    return value


def native_labels(value, policy):
    return {
        **allocation_tags(value),
        "superplane-placement": "native-aws-v1",
        "superplane-account": policy["account_id"],
        "superplane-profile": policy["instance_profile"],
        "superplane-node-count": str(policy["node_count"]),
        "superplane-disk-gb": str(policy["disk_size"]),
        "superplane-max-gpus-per-node": str(policy["max_gpus_per_node"]),
        "superplane-spot-only": str(policy.get("spot", True)).lower(),
    }


def require_capability():
    from botocore.client import BaseClient
    from sky.provision.aws import adp_fallback_cleanup

    require(getattr(BaseClient._make_api_call, "_superplane_native_placement", False))
    require(getattr(adp_fallback_cleanup, "NATIVE_SECURITY_GROUPS", False) is True)


def request_for(request_id):
    from sky.server.requests import requests

    require(
        isinstance(request_id, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", request_id)
    )
    # Use SkyPilot's existing trusted state reader, never decode caller-supplied
    # binary or return opaque native objects through this JSON endpoint.
    request = requests.get_request(request_id)
    require(request is not None and request.request_id == request_id)
    return request


def launch_request(value, policy):
    request_id = value.get("launch_request_id")
    if request_id is None:
        return None
    request = request_for(request_id)
    name = value["cluster_name"]
    require(request.name == "sky.launch" and request.cluster_name == name)
    require(request.user_id == hashlib.sha256(name.encode()).hexdigest()[:8])
    body = request.request_body
    require(
        body.cluster_name == name
        and body.dryrun is False
        and body.retry_until_up is False
    )
    task = json.loads(body.task)
    resources = task["resources"]
    require(
        resources.get("cloud", resources.get("infra")) == "aws"
        and resources.get("use_spot") is policy.get("spot", True)
    )
    require(
        task.get("num_nodes", 1) == policy["node_count"]
        and resources.get("disk_size") == policy["disk_size"]
    )
    require(not {"region", "zone", "image_id", "instance_type"} & resources.keys())
    if "any_of" in resources:
        require("accelerators" not in resources)
        choices = resources["any_of"]
    else:
        choices = [{"accelerators": resources.get("accelerators")}]
    require(isinstance(choices, list) and len(choices) == len(policy["accelerators"]))
    labels = native_labels(value, policy)
    for choice in choices:
        require(
            isinstance(choice, dict)
            and "accelerators" in choice
            and set(choice) <= {"accelerators", "labels"}
        )
        actual_labels = {**resources.get("labels", {}), **choice.get("labels", {})}
        require(all(actual_labels.get(key) == item for key, item in labels.items()))
    require(
        sorted(choice["accelerators"] for choice in choices)
        == sorted(policy["accelerators"])
    )
    require(
        body.override_skypilot_config
        == {
            "aws": {
                "remote_identity": policy["instance_profile"],
                "disk_encrypted": True,
            }
        }
    )
    return request


def empty_proof(value, launch):
    if launch is None:
        return None
    status = launch.status.value
    if (
        status == "FAILED"
        and isinstance(launch.error, dict)
        and launch.error.get("type") == "ResourcesUnavailableError"
    ):
        # This is SkyPilot's existing trusted request-state reader. Its stored
        # error envelope intentionally exposes only type/message until read.
        error = launch.get_error()
        require(
            isinstance(error, dict) and error.get("type") == "ResourcesUnavailableError"
        )
        if getattr(error["object"], "no_failover", True) is False:
            return "native-launch-exhausted"
    down_id = value.get("down_request_id")
    if down_id is None or status not in {"SUCCEEDED", "FAILED", "CANCELLED"}:
        return None
    down = request_for(down_id)
    require(down.name == "sky.down" and down.user_id == launch.user_id)
    body = down.request_body
    require(body.cluster_name == value["cluster_name"] and body.purge is False)
    return "native-down-succeeded" if down.status.value == "SUCCEEDED" else None


class NativeProvider(Provider):
    def __init__(self, policy, region):
        import boto3
        from botocore.config import Config

        config = Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 2})
        session = boto3.Session(region_name=region)
        require(
            session.client("sts", config=config).get_caller_identity()["Account"]
            == policy["account_id"]
        )
        self.ec2 = session.client("ec2", config=config)


def placement(value, provider=None):
    require(
        isinstance(value, dict)
        and set(value)
        <= {
            "org_id",
            "workspace_id",
            "allocation_id",
            "operation_id",
            "cluster_name",
            "policy",
            "launch_request_id",
            "down_request_id",
        }
    )
    name = scope(value)
    policy = validate_policy(value["policy"])
    require_capability()
    launch = launch_request(value, policy)
    result = {
        "provider": "aws",
        "account_id": policy["account_id"],
        "operation_id": value["operation_id"],
        "cluster_name": name,
        "cloud_cluster_name": None,
        "region": None,
        "binding": None,
        "proof": None,
    }
    handle = handle_for(name)
    if handle is None:
        proof = empty_proof(value, launch)
        return {**result, "state": "empty" if proof else "missing", "proof": proof}
    require(launch is not None)
    resources = handle.launched_resources
    require(
        all(
            (resources.labels or {}).get(key) == item
            for key, item in native_labels(value, policy).items()
        )
    )
    region = resources.region
    require(
        isinstance(region, str) and re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-\d", region)
    )
    cloud_name = cloud_name_for(name, handle)
    result.update(region=region, cloud_cluster_name=cloud_name)
    provider = provider or NativeProvider(policy, region)
    rows = provider.pages(
        "describe_instances",
        "Reservations",
        Filters=[{"Name": "tag:ray-cluster-name", "Values": [cloud_name]}],
    )
    instances = []
    for reservation in rows:
        require(reservation["OwnerId"] == policy["account_id"])
        for item in reservation["Instances"]:
            owned(item, value)
            require(
                item.get("InstanceLifecycle")
                == ("spot" if policy.get("spot", True) else None)
            )
            require(
                item.get("IamInstanceProfile", {}).get("Arn")
                == f"arn:aws:iam::{policy['account_id']}:instance-profile/{policy['instance_profile']}"
            )
            instances.append(item)
    if not instances:
        # A persisted handle may precede EC2 creation. It is enough to address
        # ordinary Sky down, but cannot invent an observed network or image.
        return {**result, "state": "pending"}
    live = [item for item in instances if item["State"]["Name"] != "terminated"]
    require(len(live) <= policy["node_count"])
    selected = live or [
        max(instances, key=lambda item: str(item.get("LaunchTime", "")))
    ]
    images = {item["ImageId"] for item in selected}
    vpcs = {item["VpcId"] for item in selected}
    groups = {group["GroupId"] for item in selected for group in item["SecurityGroups"]}
    subnets = sorted({item["SubnetId"] for item in selected})
    require(len(images) == len(vpcs) == len(groups) == 1 and len(subnets) <= 8)
    require(all(len(item["SecurityGroups"]) == 1 for item in selected))
    vpc_id, image_id, group_id = (
        next(iter(vpcs)),
        next(iter(images)),
        next(iter(groups)),
    )
    network = provider.ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"]
    security = provider.ec2.describe_security_groups(GroupIds=[group_id])[
        "SecurityGroups"
    ]
    require(len(network) == len(security) == 1)
    require(
        network[0]["VpcId"] == vpc_id and network[0]["OwnerId"] == policy["account_id"]
    )
    require(
        security[0]["GroupId"] == group_id
        and security[0]["OwnerId"] == policy["account_id"]
        and security[0]["VpcId"] == vpc_id
    )
    vpc_tags = {tag["Key"]: tag["Value"] for tag in network[0].get("Tags", [])}
    # Untagged default VPCs use their actual ID as a stable display identifier;
    # this discovered binding is never fed back as a native launch override.
    binding = {
        "region": region,
        "image_id": image_id,
        "vpc_id": vpc_id,
        "vpc_name": vpc_tags.get("Name") or vpc_id,
        "subnet_ids": subnets,
        "security_group_id": group_id,
        "security_group": security[0]["GroupName"],
        "instance_profile": policy["instance_profile"],
    }
    state = (
        "selected"
        if live and all(item["State"]["Name"] == "running" for item in live)
        else "pending"
        if live
        else "empty"
    )
    return {
        **result,
        "state": state,
        "binding": binding,
        "proof": None if live else "terminated-instance-metadata",
    }
