"""Wait for an exact ADP allocation's AWS nodes before native region failover."""

import hashlib
import json
import re
import uuid

TAG_KEYS = (
    "superplane-capacity",
    "superplane-org",
    "superplane-workspace",
    "superplane-operation",
    "superplane-allocation",
)
ACTIVE_STATES = {"pending", "running", "stopping", "stopped"}
WAIT_CONFIG = {"Delay": 5, "MaxAttempts": 24}
NATIVE_SECURITY_GROUPS = True


def require(condition):
    if not condition:
        raise RuntimeError("AWS fallback cleanup allocation ownership mismatch")


def terminate_owned_cluster(ec2, cluster_name, cluster_filters):
    """Return False for ordinary Sky clusters; native failover owns all retries.

    A waiter/API failure propagates into SkyPilot's existing StopFailoverError
    boundary. Include shutting-down instances so a retry cannot treat a previous
    accepted termination as absence. Only active states receive TerminateInstances.
    """
    if not re.fullmatch(r"sp-[0-9a-f]{32}(?:-[0-9a-f]{8})?", cluster_name):
        return False
    instances = list(
        ec2.instances.filter(
            Filters=[
                *cluster_filters,
                {
                    "Name": "instance-state-name",
                    "Values": sorted(ACTIVE_STATES | {"shutting-down"}),
                },
            ]
        )
    )
    if not instances:
        return False
    tags = [
        {tag["Key"]: tag["Value"] for tag in (item.tags or [])} for item in instances
    ]
    if not any("superplane-capacity" in item for item in tags):
        return False
    require(len(instances) <= 64)
    for item, item_tags in zip(instances, tags):
        require(len(item_tags) == len(item.tags or []))
        require(
            all(
                isinstance(item_tags.get(key), str) and item_tags[key]
                for key in TAG_KEYS
            )
        )
        require(all(item_tags[key] == tags[0][key] for key in TAG_KEYS))
        for key in (
            "superplane-workspace",
            "superplane-operation",
            "superplane-allocation",
        ):
            require(str(uuid.UUID(item_tags[key])) == item_tags[key])
        expected_name = (
            "sp-"
            + hashlib.sha256(
                json.dumps(
                    [
                        item_tags["superplane-org"],
                        item_tags["superplane-workspace"],
                        item_tags["superplane-allocation"],
                    ]
                ).encode()
            ).hexdigest()[:32]
        )
        require(item_tags["superplane-capacity"] == expected_name)
        require(
            re.fullmatch(re.escape(expected_name) + r"(?:-[0-9a-f]{8})?", cluster_name)
        )
        require(re.fullmatch(r"i-[0-9a-f]{17}", item.id))
        require(item.state["Name"] in ACTIVE_STATES | {"shutting-down"})
    ids = sorted(item.id for item in instances)
    require(len(set(ids)) == len(ids))
    active_ids = sorted(
        item.id for item in instances if item.state["Name"] in ACTIVE_STATES
    )
    client = ec2.meta.client
    if active_ids:
        client.terminate_instances(InstanceIds=active_ids)
    client.get_waiter("instance_terminated").wait(
        InstanceIds=ids, WaiterConfig=WAIT_CONFIG
    )
    return True
